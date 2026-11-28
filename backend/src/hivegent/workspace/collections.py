"""ZIP collection import.

:func:`validate_collection_archive` enforces every size, count, and safety
limit up front, synchronously in the request path, so a violation is reported
to the caller immediately; :func:`process_collection` then trusts the archive
and feeds each file through :func:`upload`.  The whole import holds a
store claim so a concurrent store-wide delete or directory move cannot
interleave between files and strip entries the collection already committed.
"""

import asyncio
import logging
import os
import stat
import tempfile
import zipfile
import zlib
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from typing import Protocol, Self

from exar.helpers import bounded_as_completed
from exar.text import NOT_TEXT_REASON, decode

from ..config import model_settings, sanitize_document_path, settings
from ..jobs import manager
from ..metadata import EntryOrigin
from ..shared.l10n import Localized, format_bytes
from ..shared.zips import member_mtime
from ..store import Workspace
from ..tools.changes import ChangeRefused
from ..tools.entries import (
    CASE_BASE_KINDS,
    Part,
    entry_exists,
    is_description_file,
    is_ignorable_path,
    stem_path_from_reference,
)
from ..types import (
    CollectionCompleteEvent,
    CollectionProgressEvent,
    FailedFile,
)
from .uploads import upload
from .wikilinks import preprocess_markdown

__all__ = [
    "Uploader",
    "process_collection",
    "validate_collection_archive",
]

logger = logging.getLogger(__name__)


class Uploader(Protocol):
    """What lands one file of a collection, as :func:`~hivegent.workspace.uploads.upload` does."""

    async def __call__(
        self,
        store: Workspace,
        filepath: str,
        content: bytes,
        *,
        modified_at: datetime,
        origin: EntryOrigin,
        companion: tuple[str, bytes] | None,
    ) -> None: ...


# One short, user-facing reason per failure class, shown in the job tray and
# grouped there by reason.  Per-file exception detail is logged, not surfaced.
_REASON_EXISTS = Localized(
    en="already in the workspace, delete to re-import",
    de="bereits im Arbeitsbereich, zum erneuten Importieren löschen",
)
_REASON_UNREADABLE_MD = Localized(
    en="markdown could not be read", de="Markdown konnte nicht gelesen werden"
)
_REASON_NAME_CONFLICT = Localized(
    en="another file in this collection uses the same name",
    de="eine andere Datei in dieser Sammlung hat denselben Namen",
)
_REASON_OWNER_FAILED = Localized(
    en="the document it belongs to failed to import",
    de="das zugehörige Dokument konnte nicht importiert werden",
)
_REASON_CONVERSION = Localized(
    en="conversion failed", de="Konvertierung fehlgeschlagen"
)


def _too_many_files(count: int, limit: int) -> Localized[str]:
    return Localized(
        en=f"Collection has too many files ({count}). Maximum: {limit}",
        de=f"Die Sammlung enthält zu viele Dateien ({count}). Maximum: {limit}",
    )


def _not_regular(name: str) -> Localized[str]:
    return Localized(
        en=f"ZIP entry {name!r} is not a regular file",
        de=f"Der ZIP-Eintrag „{name}“ ist keine reguläre Datei",
    )


def _unsafe_path(name: str, reason: str) -> Localized[str]:
    return Localized(
        en=f"ZIP contains unsafe path {name!r}: {reason}",
        de=f"Die ZIP-Datei enthält den unsicheren Pfad „{name}“: {reason}",
    )


def _member_too_large(name: str, size: int, limit: int) -> Localized[str]:
    return Localized(
        en=(
            f"File '{name}' in ZIP is too large "
            f"({format_bytes(size)} decompressed). "
            f"Maximum: {format_bytes(limit)}"
        ),
        de=(
            f"Die Datei „{name}“ in der ZIP-Datei ist zu groß "
            f"({format_bytes(size)} entpackt). "
            f"Maximum: {format_bytes(limit)}"
        ),
    )


def _collection_too_large(limit: int) -> Localized[str]:
    return Localized(
        en=f"Collection decompresses to more than {format_bytes(limit)}",
        de=f"Die Sammlung ist entpackt größer als {format_bytes(limit)}",
    )


_INVALID_ZIP = Localized(en="Invalid ZIP file", de="Ungültige ZIP-Datei")


def _extract_failed(reason: str) -> Localized[str]:
    return Localized(
        en=f"Failed to extract ZIP: {reason}",
        de=f"ZIP-Datei konnte nicht entpackt werden: {reason}",
    )


def _uploaded(markdown: int, converted: int, failed: int) -> Localized[str]:
    return Localized(
        en=(
            f"Collection uploaded: {markdown} markdown, "
            f"{converted} processed attachments"
            + (f", {failed} failed" if failed else "")
        ),
        de=(
            f"Sammlung hochgeladen: {markdown} Markdown, "
            f"{converted} verarbeitete Anhänge"
            + (f", {failed} fehlgeschlagen" if failed else "")
        ),
    )


def _record_failure(
    path: str, reason: Localized[str], *, exc: BaseException | None = None
) -> FailedFile:
    """Log a skipped or failed member and return its record for the tray."""
    logger.warning("Skipping %s: %s", path, reason.en, exc_info=exc)

    return FailedFile(path=path, reason=reason.current)


def _validate_zip_entries(archive: zipfile.ZipFile) -> None:
    """Reject unsafe ZIP entries and limit violations.

    Catches symlinks, special files, traversal paths, too many files, and zip
    bombs (per-entry and cumulative uncompressed size).
    """
    file_count = 0
    total_uncompressed = 0
    for info in archive.infolist():
        if info.is_dir():
            continue
        file_count += 1
        if file_count > model_settings.limits.max_collection_files:
            raise ChangeRefused(
                status_code=413,
                detail=_too_many_files(
                    file_count, model_settings.limits.max_collection_files
                ).current,
            )

        mode = (info.external_attr >> 16) & 0xFFFF
        if mode and not stat.S_ISREG(mode):
            raise ChangeRefused(
                status_code=400,
                detail=_not_regular(info.filename).current,
            )

        try:
            sanitize_document_path(info.filename)
        except ValueError as exc:
            raise ChangeRefused(
                status_code=400,
                detail=_unsafe_path(info.filename, str(exc)).current,
            ) from exc

        if info.file_size > model_settings.limits.max_file_size_bytes:
            raise ChangeRefused(
                status_code=413,
                detail=_member_too_large(
                    info.filename,
                    info.file_size,
                    model_settings.limits.max_file_size_bytes,
                ).current,
            )
        total_uncompressed += info.file_size
        if total_uncompressed > model_settings.limits.max_collection_size_bytes:
            raise ChangeRefused(
                status_code=413,
                detail=_collection_too_large(
                    model_settings.limits.max_collection_size_bytes
                ).current,
            )


def validate_collection_archive(archive_path: Path) -> None:
    """Reject a collection archive that is unreadable or violates a limit.

    The single place collection limits are enforced.  Called synchronously from
    the request path before the background job is submitted, so a too-large,
    too-many-files, or unsafe archive fails the request immediately with a clear
    reason instead of failing the job much later.
    """
    try:
        with zipfile.ZipFile(archive_path) as archive:
            _validate_zip_entries(archive)
    except zipfile.BadZipFile as exc:
        raise ChangeRefused(status_code=400, detail=_INVALID_ZIP.current) from exc


@dataclass(slots=True, frozen=True)
class _PlannedFile:
    """One archive member with its workspace identity, all resolved once."""

    relative_path: str
    safe: str
    stem: str
    is_markdown: bool

    @classmethod
    def from_relative(cls, relative_path: str, dest_dir: str = "") -> Self:
        """Resolve the safe destination path, logical stem, and kind of a member.

        ``relative_path`` stays the member's path within the archive (the read
        coordinate, shared with the wikilink resolver); ``dest_dir`` shifts only
        where it lands in the workspace, so a collection can drop into a subdir
        without disturbing its internal link resolution.
        """
        safe = sanitize_document_path(
            f"{dest_dir}/{relative_path}" if dest_dir else relative_path
        )
        return cls(
            relative_path=relative_path,
            safe=safe,
            stem=stem_path_from_reference(safe),
            is_markdown=is_description_file(safe),
        )


def _content_relative_paths(root: Path) -> list[str]:
    """Return every content file under *root* as a workspace-relative path.

    OS-generated metadata (``.DS_Store``, ``__MACOSX``, AppleDouble forks) rides
    along with directory uploads but is never user content, so it is dropped
    here rather than reaching the converter and failing as an unsupported binary.
    """
    paths: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()

        # Junk is never collection content, since it is not a document.
        if not is_ignorable_path(rel):
            paths.append(rel)
    return paths


def _read_markdown(
    extract_root: Path, planned: _PlannedFile, collection_set: frozenset[str]
) -> bytes | None:
    """Read and wikilink-preprocess a markdown member, or ``None`` if unreadable."""
    try:
        decoded = decode((extract_root / planned.relative_path).read_bytes())
    except OSError as exc:
        logger.warning(
            "Failed to read %s: %s", planned.relative_path, exc, exc_info=True
        )
        return None

    if decoded is None:
        logger.warning(
            "Skipping %s: content %s", planned.relative_path, NOT_TEXT_REASON
        )
        return None

    # Resolve wikilinks in the archive's own coordinates (``relative_path``,
    # matching ``collection_set``), not the workspace destination, so a subdir
    # drop never shifts a link out from under its target.
    return preprocess_markdown(
        decoded.text, planned.relative_path, collection_set
    ).content.encode("utf-8")


@dataclass(slots=True, frozen=True)
class _PlannedUpload:
    """One logical entry and any bytes already prepared during planning."""

    entry: _PlannedFile
    content: bytes | None = None
    original: _PlannedFile | None = None

    @property
    def members(self) -> tuple[_PlannedFile, ...]:
        """The archive members this upload accounts for."""
        return (self.entry,) if self.original is None else (self.entry, self.original)

    def modified_at(self, extract_root: Path) -> datetime:
        """When the newest of its members, extracted under *extract_root*, changed."""
        newest = max(
            (extract_root / member.relative_path).stat().st_mtime
            for member in self.members
        )

        return datetime.fromtimestamp(newest, UTC)


@dataclass(slots=True, frozen=True)
class _CollectionPlan:
    """Every archive member sorted into uploads or recorded failures.

    Uploads own independent stems and can commit concurrently.  A markdown and
    its companion original share one upload so they land and index as one
    logical entry.  Each markdown upload carries its preprocessed bytes so
    commit never re-reads it.
    """

    uploads: tuple[_PlannedUpload, ...]
    dropped: tuple[FailedFile, ...]

    @property
    def total(self) -> int:
        """The number of archive members the plan accounts for."""
        return sum(len(upload.members) for upload in self.uploads) + len(self.dropped)


async def _plan_collection(
    workspace_dir: Path,
    extract_root: Path,
    relative_paths: Sequence[str],
    dest_dir: str,
) -> _CollectionPlan:
    """Resolve every archive member's workspace identity and its role.

    A stem's markdown owns the logical entry and one sibling non-markdown folds
    in as its companion original; a lone non-markdown becomes a standalone
    attachment.  Members are sorted markdown-first within each stem, so the roles
    never depend on the archive's own file order (a ``.docx`` original sorts
    before its ``.md`` description, but must not claim the entry).
    """
    collection_set = frozenset(relative_paths)
    planned = sorted(
        (_PlannedFile.from_relative(rp, dest_dir) for rp in relative_paths),
        key=lambda p: (p.stem, not p.is_markdown, p.relative_path),
    )

    uploads: list[_PlannedUpload] = []
    dropped: list[FailedFile] = []

    def drop(planned_file: _PlannedFile, reason: Localized[str]) -> None:
        dropped.append(_record_failure(planned_file.relative_path, reason))

    for _, grouped in groupby(planned, key=lambda p: p.stem):
        members = list(grouped)
        if entry_exists(workspace_dir, members[0].safe):
            for member in members:
                drop(member, _REASON_EXISTS)
            continue

        markdown: tuple[_PlannedFile, bytes] | None = None
        originals: list[_PlannedFile] = []
        for member in members:
            if not member.is_markdown:
                originals.append(member)
                continue
            if markdown is not None:
                drop(member, _REASON_NAME_CONFLICT)
                continue
            content = await asyncio.to_thread(
                _read_markdown, extract_root, member, collection_set
            )
            if content is None:
                drop(member, _REASON_UNREADABLE_MD)
                continue
            markdown = member, content

        if markdown is not None:
            markdown_file, content = markdown
            uploads.append(
                _PlannedUpload(
                    entry=markdown_file,
                    content=content,
                    original=originals[0] if originals else None,
                )
            )
            extras = originals[1:]
        elif originals:
            uploads.append(_PlannedUpload(entry=originals[0]))
            extras = originals[1:]
        else:
            extras = []

        for extra in extras:
            drop(extra, _REASON_NAME_CONFLICT)

    return _CollectionPlan(uploads=tuple(uploads), dropped=tuple(dropped))


def _extract(archive_path: Path, root: Path) -> None:
    """Extract the archive at *archive_path* into *root*, keeping each member's date.

    A member without a date, see :func:`member_mtime`, keeps the extraction time.
    """
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            path = archive.extract(info, root)

            if (timestamp := member_mtime(info)) is not None:
                os.utime(path, (timestamp, timestamp))


async def process_collection(
    store: Workspace,
    archive_path: Path,
    dest_dir: str = "",
    *,
    upload: Uploader = upload,
) -> AsyncGenerator[CollectionProgressEvent | CollectionCompleteEvent]:
    """Process a ZIP collection, yielding per-file progress events.

    Re-validates the archive against the limits before extracting (the same
    cheap central-directory scan the request path runs up front), so extraction
    is never reached for an unsafe archive, even when called directly.  Each
    file then flows through *upload*, by default :func:`~hivegent.workspace.uploads.upload`, which converts it without the
    workspace lock and holds it only to commit, so the rest of the workspace
    stays responsive while a large collection processes, and a cancel mid-run
    drops only the file being converted while earlier files survive.

    :func:`_plan_collection` fixes every member's role up front.  A markdown and
    its companion original flow through one upload, so neither can land without
    the other.  The cbrkit companions of a case base, its sidecar included, are
    never imported.
    """
    validate_collection_archive(archive_path)

    markdown_count = 0
    converted_count = 0
    failed: list[FailedFile] = []

    with tempfile.TemporaryDirectory() as tmp_dir:
        extract_root = Path(tmp_dir)

        # Planning reads the workspace, which a job does only in a document slot.
        async with manager.document():
            try:
                await asyncio.to_thread(_extract, archive_path, extract_root)
            except (zipfile.BadZipFile, zlib.error) as exc:
                raise ChangeRefused(
                    status_code=400, detail=_extract_failed(str(exc)).current
                ) from exc

            plan = await _plan_collection(
                store.workspace_dir(),
                extract_root,
                [
                    path
                    for path in _content_relative_paths(extract_root)
                    if Part.of(path).kind not in CASE_BASE_KINDS
                ],
                dest_dir,
            )

        failed.extend(plan.dropped)
        total = plan.total

        def _progress(current: int) -> CollectionProgressEvent:
            return CollectionProgressEvent(current=current, total=total)

        completed = len(failed)

        async def _run_upload(
            planned: _PlannedUpload,
        ) -> tuple[_PlannedUpload, BaseException | None]:
            # Failures are returned, not raised, so one bad file never aborts the
            # batch, while a cancel still propagates and drops the upload.
            p, original = planned.entry, planned.original

            try:
                async with manager.document():
                    content_bytes = planned.content

                    if content_bytes is None:
                        content_bytes = await asyncio.to_thread(
                            (extract_root / p.relative_path).read_bytes
                        )

                    companion = (
                        None
                        if original is None
                        else (
                            original.safe,
                            await asyncio.to_thread(
                                (extract_root / original.relative_path).read_bytes
                            ),
                        )
                    )
                    await upload(
                        store,
                        p.safe,
                        content_bytes,
                        origin="collection",
                        companion=companion,
                        modified_at=planned.modified_at(extract_root),
                    )
            except Exception as exc:  # noqa: BLE001
                return planned, exc

            return planned, None

        # Seed the counter (drops already included) before the first conversion
        # so the tray shows a live counter from the start; a slow first file
        # (docling can take minutes) would otherwise leave the job on a bare
        # "Processing" spinner with nothing telling the user work is underway.
        yield _progress(completed)

        # Logical entries run concurrently up to the collection cap.  Markdown
        # companions are already folded into their owner's upload.  Leaving the
        # block, also when the consumer closes this generator, cancels and
        # awaits the uploads still in flight.
        limit = settings.jobs.max_concurrency
        async with bounded_as_completed(
            plan.uploads, _run_upload, limit=limit
        ) as results:
            async for planned, error in results:
                p = planned.entry
                if error is None:
                    if p.is_markdown:
                        markdown_count += 1
                    else:
                        converted_count += 1
                    if planned.original is not None:
                        converted_count += 1
                else:
                    failed.append(
                        _record_failure(p.relative_path, _REASON_CONVERSION, exc=error)
                    )
                    if planned.original is not None:
                        failed.append(
                            _record_failure(
                                planned.original.relative_path, _REASON_OWNER_FAILED
                            )
                        )
                completed += len(planned.members)
                yield _progress(completed)

    yield CollectionCompleteEvent(
        markdown_files=markdown_count,
        converted_attachments=converted_count,
        failed_files=failed,
        message=_uploaded(markdown_count, converted_count, len(failed)).current,
    )
