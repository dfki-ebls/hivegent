"""Document mutation tool callables, which edit, write, move, and delete.

Moves and deletes take a list and edits take a list of replacements, so a
batch is one call, one approval, and one all-or-nothing commit, and a single item
is a list of one.  No argument takes a glob: the caller enumerates the paths,
which is what the approval shows and what lands.
"""

import csv
from collections.abc import Awaitable, Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import Annotated

from exar.errors import Retry
from exar.text import plural
from exar.tools import effect
from exar.tools.batch import batch_field
from exar.tools.common import near_miss_hint
from exar.typing import Tool
from pydantic import Field
from pydantic_ai import RunContext

from ..shared.formats import BINARY_WRITE_REASON, DELIMITERS, writes_as_text
from .base import (
    SearchPath,
    resolve_accessible_file,
    resolve_file_or_retry,
    workspace_root_hint,
)
from .changes import (
    ChangeRefused,
    Changeset,
    Delete,
    Edit,
    Move,
    TextEdit,
    Write,
    WriteMode,
)

__all__ = [
    "Commit",
    "DeletePathsArg",
    "DocumentContentArg",
    "DocumentEditsArg",
    "DocumentMove",
    "DocumentMovesArg",
    "DocumentTargetPathArg",
    "ExpectedHashArg",
    "MutationHint",
    "WriteModeArg",
    "check_delimited_rows",
    "delete_changeset",
    "delete_documents",
    "edit_changeset",
    "edit_document",
    "move_changeset",
    "move_documents",
    "mutation_errors",
    "write_changeset",
    "write_document",
]

_MAX_BATCH = 100
"""Most items one mutation call may carry, which keeps one approval readable."""

DocumentTargetPathArg = Annotated[
    str,
    Field(
        description=(
            "Full workspace path of the document to mutate. A document you "
            "create needs a full path too; missing subdirectories are created."
        ),
    ),
]
DocumentContentArg = Annotated[
    str,
    Field(description="Text content to write to the document."),
]
ExpectedHashArg = Annotated[
    str | None,
    Field(
        description=(
            "Content hash from a prior read of this document. When given, "
            "the mutation is rejected if the document changed since, so you "
            "should re-read it and retry with the new hash. Omit to write "
            "unconditionally."
        ),
    ),
]


DocumentEditsArg = Annotated[
    list[TextEdit],
    batch_field(
        (
            "Replacements applied in order, each to the text the previous one "
            "left, and saved as one write. Put every change to this document "
            "in one call rather than one call per change."
        ),
        max_items=_MAX_BATCH,
    ),
]


@dataclass(slots=True, frozen=True)
class DocumentMove:
    """One document or directory and where it goes."""

    source: Annotated[
        str,
        Field(
            description=(
                "Full workspace path of the document or directory to move, as "
                "it is now, before any move of this call."
            ),
        ),
    ]
    destination: Annotated[
        str,
        Field(
            description=(
                "Full workspace path where it ends up once every move of this "
                "call applied, which renames it when only the last segment "
                "differs and re-homes it in another workspace when the prefix "
                "does. A document's extension follows it and cannot be changed "
                "by moving. A path naming a directory that stays where it is "
                "moves the source into it. It must be free, or be vacated by "
                "another move of this call."
            ),
        ),
    ]


DocumentMovesArg = Annotated[
    list[DocumentMove],
    batch_field(
        (
            "Every move to make, applied at once or not at all: sources are "
            "paths as they are now, destinations where they end up, so chains, "
            "swaps, and moves into or out of a directory another move takes "
            "fit in one call. Each source may appear in one move only."
        ),
        max_items=_MAX_BATCH,
    ),
]
DeletePathsArg = Annotated[
    list[str],
    batch_field(
        (
            "Full workspace paths of the documents to delete, each of which "
            "must exist, listed one by one. They are deleted together or not at all."
        ),
        max_items=_MAX_BATCH,
    ),
]
WriteModeArg = Annotated[
    WriteMode,
    Field(
        description=(
            "Write mode: `replace` overwrites or creates the file, `append` "
            "adds to the end, `prepend` adds to the start, and `create` "
            "refuses to overwrite an existing file."
        ),
    ),
]

MutationHint = Callable[[str], str]
"""Guidance to append to a mutation's receipt, from the canonical path it changed.

Injected by the surface that has something to say rather than baked in, the way
``filter_func`` and ``commit`` are: the agent points a stored program at
``run_python``, which the MCP surface has no tool for.  Empty for the document
it has nothing to say about, which is most of them.
"""

type Commit[D] = Callable[[RunContext[D], Changeset[str]], Awaitable[str]]
"""Apply a changeset spelled in canonical paths, returning what it did.

Injected by the surface, which routes each path back to the root that claimed
it, so a batch may span the personal workspace, a group's, and ``/tmp``, and
commits all of it at once.
"""


@contextmanager
def mutation_errors(
    into: Callable[[str], Exception], suffix: str = ""
) -> Generator[None]:
    """Re-raise a refused mutation as *into* its detail, *suffix* appended as a sentence.

    The gateway refuses with a :class:`ChangeRefused` and a route it cannot find
    with a ``ValueError``, and this is the one place either becomes the surface's own
    correctable error, the way `exar.tools.translate_retry` is for a
    :class:`Retry`.
    """
    try:
        yield
    except (ChangeRefused, ValueError) as exc:
        detail = str(exc)
        raise into(f"{detail.rstrip('.')}. {suffix}" if suffix else detail) from exc


def _hinted(hint: MutationHint | None, report: str, target: str) -> str:
    """Append the surface's pointer for the document *target*, when it has one."""
    extra = hint(target) if hint is not None else ""

    return f"{report} {extra}" if extra else report


def _resolve_target(
    paths: tuple[SearchPath, ...], file_path: str
) -> tuple[SearchPath, str, Path]:
    """Resolve *file_path* for a mutation, which need not exist, or refuse it.

    Returns the root that claimed it, the path local to it (rendered, what the
    commit routes on), and the file on disk.  It may name a directory, which for a move
    destination means moving into it, the ``mv`` semantics the gateway applies.
    What a directory cannot be is the target of a text write, which is where
    :func:`_resolve_text_target` refuses it.
    """
    resolved = resolve_accessible_file(paths, file_path)
    if resolved is None:
        hint = workspace_root_hint(paths, file_path)
        raise Retry(f"'{file_path}' is not accessible.{hint}")

    return resolved


_NOT_A_VALUE = frozenset({"None", "nan", "NaN", "NaT", "null", "undefined"})
"""How a language spells a missing value when a cell was interpolated, not rendered.

Every one of these reaches a delimited file the same way (an f-string handed
the value rather than the text for it) and reads downstream as the four-letter
word it is rather than as the gap it means.  Deliberately not `NA` or `N/A`,
which a lab writes on purpose.
"""


def check_delimited_rows(canonical_path: str, content: str) -> None:
    """Refuse a delimited file whose rows are not all the header's width.

    A table built a row at a time is one f-string away from a row with a field
    too many or too few, and nothing downstream reports it: every value on that
    row lands under the wrong heading, where it reads as a measurement of
    something it is not.  The header decides the width, since it is the one row
    whose shape is a statement about the file, and the suffix decides the
    separator through :data:`~hivegent.shared.formats.DELIMITERS`, the same table
    the query tool's loader reads, so the surface that writes a `.csv` and the
    surface that reads one back can never disagree about what its fields are.

    Read as a stream rather than a list, so the bad row this exists to catch
    stops the scan where it is, and so a newline inside a quoted cell stays
    inside it, which splitting the text into lines first would not.

    Only whole writes are checked, which is where a generated table arrives:
    the write tool and a program's committed output.  An edit replaces a
    string inside a file it did not build and is left alone.  It stays at the
    tool layer rather than in the gateway, unlike ``writes_as_text``: a binary
    write is impossible, while a ragged row is only probably a mistake, and a
    person typing in the document editor is entitled to save one.
    """
    delimiter = DELIMITERS.get(PurePosixPath(canonical_path).suffix.lower())

    if delimiter is None:
        return

    rows = csv.reader(StringIO(content), delimiter=delimiter)
    width = len(next(rows, ()))

    # One column has no width to disagree with, which is also what a file that
    # is not really delimited looks like here, and not ours to judge further.
    if width < 2:
        return

    for number, row in enumerate(rows, start=2):
        if len(row) != width and any(cell.strip() for cell in row):
            raise Retry(
                f"'{canonical_path}' line {number} has {len(row)} "
                f"{plural(len(row), 'field')} where the header has {width}, "
                "so every value on it lands under the wrong column. Build each "
                "row as a list of cells, one per header, and join them once, "
                "rather than writing the separators by hand; a row carrying "
                "only a summary still needs the empty cells around it."
            )

        if placeholder := next((c for c in row if c.strip() in _NOT_A_VALUE), None):
            raise Retry(
                f"'{canonical_path}' line {number} carries the cell "
                f"'{placeholder}', which is a language's name for a missing "
                "value rather than one a reader of this file can use. A missing "
                "cell is the empty string: render each cell yourself instead of "
                "interpolating whatever the value happens to be."
            )


def _resolve_text_target(paths: tuple[SearchPath, ...], file_path: str) -> str:
    """Resolve *file_path* for a mutation that writes text at it, to its canonical path.

    This adds the two questions every text write shares and a move or a delete
    does not, so the surfaces that write text (the write tool and the edit
    tool) refuse a directory and a binary target in
    the same words the gateway would, before an approval is asked for or a
    program is run.

    The format question is asked of a *new* document only, which is the
    gateway's own condition (``current is None and not writes_as_text``): a
    file that already exists is answered from its bytes by the decoder, the
    same question the read tools ask, and a name table has no business
    overruling it.
    """
    sp, local, absolute = _resolve_target(paths, file_path)
    canonical = sp.mount.render(local)

    if absolute.is_dir():
        raise Retry(f"'{canonical}' is a directory.")

    if not absolute.is_file() and not writes_as_text(canonical):
        raise Retry(f"'{canonical}' {BINARY_WRITE_REASON}.")

    return canonical


def write_changeset(
    paths: tuple[SearchPath, ...],
    file_path: str,
    content: str,
    mode: WriteModeArg = "replace",
    expected_hash: str | None = None,
) -> Changeset[str]:
    """The changeset :func:`write_document` commits, refused as it would be."""
    target = _resolve_text_target(paths, file_path)
    check_delimited_rows(target, content)

    return Changeset((Write(target, content, mode, expected_hash),))


def edit_changeset(
    paths: tuple[SearchPath, ...],
    file_path: str,
    edits: Sequence[TextEdit],
    expected_hash: str | None = None,
) -> Changeset[str]:
    """The changeset :func:`edit_document` commits, refused as it would be."""
    target = _resolve_text_target(paths, file_path)

    return Changeset((Edit(target, tuple(edits), expected_hash),))


def move_changeset(
    paths: tuple[SearchPath, ...], moves: Sequence[DocumentMove]
) -> Changeset[str]:
    """The changeset :func:`move_documents` commits, or a refusal of the batch.

    A source must exist, as a document or a directory, but a destination need not,
    since naming a missing one is how a document is renamed.  Whether the moves
    fit together is the gateway's question, asked of the whole batch at once.
    """
    operations: list[Move[str]] = []

    for move in moves:
        source, local, _absolute = _resolve_target(paths, move.source)

        if source.mount.stat(local) is None:
            raise Retry(
                f"'{move.source}' not found.{near_miss_hint(source.mount, local)}"
            )

        target, path, _absolute = _resolve_target(paths, move.destination)
        operations.append(Move(source.mount.render(local), target.mount.render(path)))

    return Changeset(tuple(operations))


def delete_changeset(
    paths: tuple[SearchPath, ...], file_paths: Sequence[str]
) -> Changeset[str]:
    """The changeset :func:`delete_documents` commits, or a refusal of the batch.

    A directory is refused like any reader refuses one: deleting its documents
    means naming them, so what the user approves is exactly what goes.
    """
    operations: list[Delete[str]] = []

    for file_path in file_paths:
        sp, local, _absolute = resolve_file_or_retry(paths, file_path)
        operations.append(Delete(sp.mount.render(local)))

    return Changeset(tuple(operations))


def edit_document[D](
    paths: tuple[SearchPath, ...],
    *,
    commit: Commit[D],
    hint: MutationHint | None = None,
) -> Tool[str]:
    """The tool that edits a document below *paths* by replacing exact strings with new strings.

    Resolves and access-checks the path, then hands the edit to *commit*,
    which owns the string-replacement semantics and re-indexing.
    """

    @effect("write")
    async def edit_document(
        ctx: RunContext[D],
        file_path: DocumentTargetPathArg,
        edits: DocumentEditsArg,
        expected_hash: ExpectedHashArg = None,
    ) -> str:
        """Replace exact strings in a document, one or many in a single write.

        The edits apply in order, each to the text the previous one left, and
        either all land or none do.  By default an ``old_string`` must match
        exactly once.  Set ``replace_all`` on an edit to substitute every
        occurrence instead.  Pass ``expected_hash`` from a prior read to reject
        the edit if the document changed since.

        Anything ``read_document`` can read, this can edit: a markdown
        document, and equally an original such as a config, data
        (``.csv``), markup, or source file, whose searchable markdown is
        regenerated from the new content automatically.  A binary (PDF,
        Office document, spreadsheet, image, video) cannot be edited.
        Replace it by uploading a new version instead.
        """
        changeset = edit_changeset(paths, file_path, edits, expected_hash)

        with mutation_errors(Retry):
            data = await commit(ctx, changeset)

        return _hinted(hint, data, changeset.locations[0])

    return edit_document


def write_document[D](
    paths: tuple[SearchPath, ...],
    *,
    commit: Commit[D],
    hint: MutationHint | None = None,
) -> Tool[str]:
    """The tool that writes content to a document below *paths* using the requested write mode.

    Resolves and access-checks the path, then hands the write to *commit*,
    which owns the write-mode semantics and re-indexing.
    """

    @effect("write")
    async def write_document(
        ctx: RunContext[D],
        file_path: DocumentTargetPathArg,
        content: DocumentContentArg,
        mode: WriteModeArg = "replace",
        expected_hash: ExpectedHashArg = None,
    ) -> str:
        """Write content to a document.

        Pass ``expected_hash`` from a prior read to reject the write if the
        document changed since.

        Anything ``read_document`` can read, this can rewrite, and any
        text format can be created: a markdown document, and equally an
        original such as a config, data (``.csv``), markup, or source
        file, whose searchable markdown is regenerated from the new
        content automatically.  A binary (PDF, Office document,
        spreadsheet, image, video) cannot be written.  Replace it by
        uploading a new version instead.
        """
        changeset = write_changeset(paths, file_path, content, mode, expected_hash)

        with mutation_errors(Retry):
            data = await commit(ctx, changeset)

        return _hinted(hint, data, changeset.locations[0])

    return write_document


def move_documents[D](paths: tuple[SearchPath, ...], *, commit: Commit[D]) -> Tool[str]:
    """The tool that moves or renames documents and directories below *paths*, all together or not at all.

    Both ends of every move are resolved against the writable span, so a
    cross-workspace move is allowed exactly when the run may write the source
    and the destination, and *commit* routes each end back to its own root.
    """

    @effect("write")
    async def move_documents(ctx: RunContext[D], moves: DocumentMovesArg) -> str:
        """Move documents or directories, renaming them when the name differs.

        This is how documents are renamed or re-filed: an entry keeps its
        content, its extension, its original, and its extracted assets, and
        nothing is re-converted or re-indexed, so it costs far less than
        writing the content out at a new path and deleting the old one.  A
        directory moves with everything in it, and a destination in another
        workspace re-homes the source there.  Put every move of one task in a
        single call: the moves apply at once, so renaming a to b and b to c,
        or swapping two names, is one call, and the batch is checked as a
        whole before anything moves and lands completely or not at all.
        """
        changeset = move_changeset(paths, moves)

        with mutation_errors(Retry):
            return await commit(ctx, changeset)

    return move_documents


def delete_documents[D](
    roots: tuple[SearchPath, ...], *, commit: Commit[D]
) -> Tool[str]:
    """The tool that deletes documents below *roots* with everything derived from them, all or none."""

    @effect("write")
    async def delete_documents(ctx: RunContext[D], paths: DeletePathsArg) -> str:
        """Delete documents and everything belonging to them.

        The searchable markdown, the original it was projected from, its
        extracted assets, and its index entries all go with each document, so
        it stops being reachable by search, read, or path.  List every document
        to delete in one call, and they are removed together or not at all.  This
        cannot be undone: ask the user before deleting anything they did not
        name.
        """
        changeset = delete_changeset(roots, paths)

        with mutation_errors(Retry):
            return await commit(ctx, changeset)

    return delete_documents
