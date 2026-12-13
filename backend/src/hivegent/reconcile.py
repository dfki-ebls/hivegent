"""Startup reconciliation between workspace files and SQL.

The filesystem is the source of truth for content.  On boot this module
folds every on-disk markdown description into SQL (new entries are
ingested, drifted entries are re-indexed, unchanged entries are skipped)
and drops SQL rows whose description file is missing on disk.  Chunks
live in the same Postgres database as documents and cascade-delete with
them, so no separate index sweep is needed.

Every path enters through a boundary that canonicalizes it, so a file
dropped into a workspace by hand without a description stays inert content
until it is uploaded.

Reconciliation never deletes or renames workspace files: they are the
authoritative content.  One kind of file
is no content and goes: a file in a source's mirror that none of the source's
items names, since the mirror is derived from the source and its sync would
never delete it, so it is downloaded again if the source still has it.  The
partial files of interrupted writes are swept for the whole data directory
by :func:`hivegent.workspace.sweep_partials`.

Both passes run through :func:`hivegent.workspace.sync_entries_from_disk`,
the same idempotent fold-back primitive a future read-write shell tool will
call after a session: it ingests every entry on disk and drops every SQL row
whose description is gone.
"""

import logging
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path, PurePosixPath

import anyio
import anyio.to_thread
from exar.helpers import gather
from exar.tools.common import DEFAULT_EXCLUDE_DIRS

from .db import documents as db_documents
from .db import sources as db_sources
from .db.workspaces import list_workspace_keys
from .files import remove_path
from .shared.l10n import Localized
from .store import HostGrant, SourceScope, Workspace, WritableWorkspace, parse_scope
from .tools.changes import ChangeRefused
from .tools.entries import (
    Part,
    is_assets_dir,
    is_description_file,
    stem_path_from_reference,
)
from .workspace import Root, kept_changes, sync_entries_from_disk
from .workspace.locks import locked
from .workspace_events import announce_workspace_changed

__all__ = [
    "reconcile_all",
    "reconcile_store",
    "reindex",
]

logger = logging.getLogger(__name__)

_KEPT = Localized(
    en="Reconciliation is refused while a workspace change whose rollback could not "
    "finish is kept, since its parked files would read as deleted. Restart the "
    "server once the paths its log names are free, so the boot finishes it.",
    de="Der Abgleich ist gesperrt, solange eine Änderung im Arbeitsbereich "
    "aufbewahrt wird, deren Rücknahme nicht abgeschlossen werden konnte, da ihre "
    "zurückgestellten Dateien als gelöscht gälten. Starten Sie den Server neu, "
    "sobald die im Protokoll genannten Pfade frei sind, damit er sie abschließt.",
)


async def _refuse_while_kept() -> None:
    """Refuse a reconciliation while a change is kept, see :func:`hivegent.workspace.kept_changes`.

    Raises:
        ChangeRefused: With a 409 while any change is kept.
    """
    if kept := await anyio.to_thread.run_sync(kept_changes):
        logger.error("Refusing reconciliation, interrupted changes kept: %s", kept)
        raise ChangeRefused(status_code=409, detail=_KEPT.current)


def _raise(error: OSError) -> None:
    raise error


def _walk(workspace: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    """Walk *workspace* top-down, pruning the build and vendor directories.

    The same names a listing hides by default (``DEFAULT_EXCLUDE_DIRS``), so
    neither a ``.git`` nor a ``node_modules`` dropped into a workspace is
    indexed behind the tools' backs.

    Raises:
        OSError: When *workspace* or a directory below it cannot be listed,
            since a missing, unreadable, or stale root (an unmounted share)
            would otherwise read as empty and drop every row of its store.
    """
    for dir_path, dir_names, file_names in workspace.walk(on_error=_raise):
        dir_names[:] = [name for name in dir_names if name not in DEFAULT_EXCLUDE_DIRS]
        yield dir_path, dir_names, file_names


def _subject_stem(rel: str) -> str:
    """The stem of the subject a file of a workspace belongs to, an asset's being its entry's.

    >>> _subject_stem("docs/a.assets/img/b.png"), _subject_stem("docs/a.csv.cbrkit.json")
    ('docs/a', 'docs/a')
    """
    path = PurePosixPath(rel)
    assets = next(
        (
            folder
            for folder in reversed(path.parents)
            if is_assets_dir(folder.as_posix())
        ),
        None,
    )

    return Part.of((assets or path).as_posix()).stem_path


def _sweep(mirror: Path, mirrored: Collection[str]) -> int:
    """Remove every file of a subject no item of *mirrored* names from the source's *mirror*.

    Returns:
        The number of files removed.
    """
    stems = {Part.of(path).stem_path for path in mirrored}
    removed = 0

    for dir_path, _dir_names, file_names in _walk(mirror):
        for name in file_names:
            path = dir_path / name

            if _subject_stem(path.relative_to(mirror).as_posix()) not in stems:
                logger.warning("Removing %s, which no entry owns", path)
                remove_path(path)
                removed += 1

    return removed


def _references(workspace: Path, mirrored: Collection[str] | None = None) -> set[str]:
    """Sweep a source's *mirror* of what no item names, then return the description of every entry under *workspace*.

    Blocking.
    """
    if mirrored is not None:
        _ = _sweep(workspace, mirrored)

    return {
        Part(stem_path_from_reference(rel), "description").path
        for dir_path, _dir_names, file_names in _walk(workspace)
        for name in file_names
        if is_description_file(
            rel := (dir_path / name).relative_to(workspace).as_posix()
        )
    }


async def reconcile_store(store: WritableWorkspace) -> int:
    """Bring *store*'s SQL index back into agreement with its disk content.

    The filesystem is the source of truth: in a source's mirror, the files
    no item names are removed, under the lock every commit
    of the sync holds, so the items read are those of the files on disk.  Then
    every entry on disk or in SQL is synced, which ingests the former and drops a row whose description
    vanished.  One query reads every row's state, which the sync compares each
    entry against.  Chunks cascade with documents and need no separate sweep.

    Returns:
        The number of entries whose index changed.

    Raises:
        OSError: When the store's root is missing or a directory of it cannot
            be listed, so no row is dropped for content that is only out of reach.
        ChangeRefused: While a change is kept, see :func:`_refuse_while_kept`.
    """
    await _refuse_while_kept()
    workspace = store.path

    async with locked(Root.of(store)):
        mirrored = (
            [item.path for item in await db_sources.load_items(store.scope.id)]
            if isinstance(store.scope, SourceScope)
            else None
        )
        references = await anyio.to_thread.run_sync(_references, workspace, mirrored)

    states = await db_documents.get_entry_states(store)
    synced = await sync_entries_from_disk(
        store, sorted(references | states.keys()), states
    )

    if synced:
        announce_workspace_changed((store,))

    return synced


def _disk_store_keys() -> set[str]:
    """Return the store keys of every existing workspace directory."""
    root = Workspace.workspace_root()

    if not root.is_dir():
        return set()

    return {child.name for child in root.iterdir() if child.is_dir()}


async def _known_stores(
    host: HostGrant, workspace_key: str | None = None
) -> list[WritableWorkspace]:
    """Every workspace known to SQL or present on disk, or the one of *workspace_key*, granted for writing by the *host*.

    Raises:
        ValueError: For a *workspace_key* known to neither.
    """
    stores: list[WritableWorkspace] = []

    for key in sorted(await list_workspace_keys() | _disk_store_keys()):
        if workspace_key not in (None, key):
            continue

        try:
            stores.append(host.workspace(parse_scope(key)))
        except ValueError:
            logger.warning("Ignoring unrecognised workspace directory: %s", key)

    if workspace_key is not None and not stores:
        raise ValueError(f"Unknown workspace: {workspace_key!r}")

    return stores


async def _reconcile_stores(stores: Collection[WritableWorkspace]) -> Mapping[str, int]:
    """Reconcile *stores* concurrently, each holding its own lock, see :func:`reconcile_all`."""

    async def _reconcile_safe(store: WritableWorkspace) -> int | None:
        try:
            return await reconcile_store(store)
        except Exception:
            logger.exception("Reconciliation failed for %s", store.store_key)
            return None

    reports = await gather(_reconcile_safe, stores)
    return {
        store.store_key: report
        for store, report in zip(stores, reports, strict=True)
        if report is not None
    }


async def reconcile_all(host: HostGrant) -> Mapping[str, int]:
    """Reconcile every workspace known to SQL or present on disk, as the *host*.

    A store may exist on only one side: rows survive a workspace that was
    removed, and a hand-created directory has no rows yet, so the sweep has to
    consider both.  Each store holds its own lock, so they run concurrently,
    and a store that raises is logged and dropped from the result rather than
    aborting the rest: one unreadable workspace must not stop the others from
    being repaired, and its rows stay until it can be read again.

    Raises:
        ChangeRefused: While a change is kept, see :func:`_refuse_while_kept`.
    """
    await _refuse_while_kept()

    return await _reconcile_stores(await _known_stores(host))


async def reindex(host: HostGrant, workspace_key: str | None = None) -> int:
    """Drop the index of every workspace, or of the one of *workspace_key*, and chunk and embed it afresh, as the *host*.

    A reconciliation then indexes every document again, reusing no vector.
    It runs only while no server does, whose searches would miss the documents meanwhile.

    Returns:
        The number of documents left unindexed, whose failure is logged.

    Raises:
        ChangeRefused: While a change is kept, see :func:`_refuse_while_kept`.
        ValueError: For an unknown *workspace_key*.
    """
    from .retrieval import reconcile_index_state

    await _refuse_while_kept()
    stores = await _known_stores(host, workspace_key)
    await db_documents.clear_index(workspace_key)
    # Only now fits the index to the embedding model, so a changed one
    # re-embeds none of the chunks just dropped.
    await reconcile_index_state()
    _ = await _reconcile_stores(stores)

    return await db_documents.count_pending(workspace_key)
