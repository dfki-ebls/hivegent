"""ZIP collection import.

:func:`validate_collection_archive` enforces every size, count, and safety
limit up front, synchronously in the request path, so a violation is reported
to the caller immediately; :func:`process_collection` then trusts the archive
and feeds each file through :func:`upload`.  The whole import holds a
store claim so a concurrent store-wide delete or directory move cannot
interleave between files and strip entries the collection already committed.
"""

import logging
import os
import stat
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from typing import Self

import anyio.from_thread
import anyio.to_thread
from exar.helpers import gather
from exar.text import NOT_TEXT_REASON, decode

from ..config import model_settings, sanitize_document_path, settings
from ..jobs import manager
from ..shared.l10n import Localized, format_bytes
from ..shared.zips import member_mtime
from ..store import WritableWorkspace
from ..tools.changes import ChangeRefused
from ..tools.entries import (
    CASE_BASE_KINDS,
    Part,
    entry_exists,
    is_description_file,
    is_ignorable_path,
    stem_path_from_reference,
)
from ..types import CollectionCompleteEvent, FailedFile, ProgressReporter
from .uploads import upload
from .wikilinks import preprocess_markdown

__all__ = ["process_collection", "validate_collection_archive"]

logger = logging.getLogger(__name__)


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


_UNIX = (
    3  # The `create_system` of a member made on Unix, whose mode holds its file type.
)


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


def _is_regular(info: zipfile.ZipInfo) -> bool:
    """Whether a non-directory member is explicitly a regular file.

    A Unix member must say so in its mode, so mode 0 is refused too.
    Any other creator, such as DOS or NTFS, records no file type, so a member
    that is not a directory is a regular file.
    """
    if info.create_system == _UNIX:
        return stat.S_ISREG(info.external_attr >> 16)

    return True


def _validate_zip_entries(archive: zipfile.ZipFile) -> None:
    """Reject unsafe ZIP entries and limit violations.

    Catches symlinks, special files, traversal paths, too many files, and zip
    bombs (per-entry and cumulative uncompressed size).
    """
    file_count = 0
    total_uncompressed = 0
    limits = model_settings.limits

    for info in archive.infolist():
        if info.is_dir():
            continue

        file_count += 1

        if file_count > limits.max_collection_files:
            raise ChangeRefused(
                status_code=413,
                detail=_too_many_files(file_count, limits.max_collection_files).current,
            )

        if not _is_regular(info):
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

        if info.file_size > limits.max_file_size_bytes:
            raise ChangeRefused(
                status_code=413,
                detail=_member_too_large(
                    info.filename,
                    info.file_size,
                    limits.max_file_size_bytes,
                ).current,
            )

        total_uncompressed += info.file_size

        if total_uncompressed > limits.max_collection_size_bytes:
            raise ChangeRefused(
                status_code=413,
                detail=_collection_too_large(limits.max_collection_size_bytes).current,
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


def _content_relative_paths(root: Path) -> frozenset[str]:
    """Return every content file under *root* as a workspace-relative path.

    OS-generated metadata (``.DS_Store``, ``__MACOSX``, AppleDouble forks) rides
    along with directory uploads but is never user content, so it is dropped
    here rather than reaching the converter and failing as an unsupported binary.
    """
    files = (
        path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()
    )

    return frozenset(
        path
        for path in files
        if not is_ignorable_path(path) and Part.of(path).kind not in CASE_BASE_KINDS
    )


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

    def read(self, root: Path) -> tuple[bytes, tuple[str, bytes] | None, datetime]:
        """Read the entry, its optional original and their latest modification time."""
        path = root / self.entry.relative_path
        content = path.read_bytes() if self.content is None else self.content
        newest = path.stat().st_mtime
        companion = None

        if self.original is not None:
            original = root / self.original.relative_path
            companion = self.original.safe, original.read_bytes()
            newest = max(newest, original.stat().st_mtime)

        return content, companion, datetime.fromtimestamp(newest, UTC)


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
    total: int


def _plan_collection(
    workspace_dir: Path, extract_root: Path, dest_dir: str
) -> _CollectionPlan:
    """Resolve every archive member's workspace identity and its role.

    A stem's markdown owns the logical entry and one sibling non-markdown folds
    in as its companion original; a lone non-markdown becomes a standalone
    attachment.  Members are sorted markdown-first within each stem, so the roles
    never depend on the archive's own file order (a ``.docx`` original sorts
    before its ``.md`` description, but must not claim the entry).
    """
    relative_paths = _content_relative_paths(extract_root)
    planned = sorted(
        (_PlannedFile.from_relative(rp, dest_dir) for rp in relative_paths),
        key=lambda p: (p.stem, not p.is_markdown, p.relative_path),
    )

    uploads: list[_PlannedUpload] = []
    dropped: list[FailedFile] = []

    def drop(planned_file: _PlannedFile, reason: Localized[str]) -> None:
        dropped.append(_record_failure(planned_file.relative_path, reason))

    for _, grouped in groupby(planned, key=lambda p: p.stem):
        anyio.from_thread.check_cancelled()
        members = list(grouped)

        if entry_exists(workspace_dir, members[0].safe):
            for member in members:
                drop(member, _REASON_EXISTS)

            continue

        markdown: _PlannedFile | None = None
        original: _PlannedFile | None = None
        content: bytes | None = None

        for member in members:
            if member.is_markdown and markdown is None:
                content = _read_markdown(extract_root, member, relative_paths)

                if content is None:
                    drop(member, _REASON_UNREADABLE_MD)
                else:
                    markdown = member
            elif not member.is_markdown and original is None:
                original = member
            else:
                drop(member, _REASON_NAME_CONFLICT)

        if markdown is not None:
            uploads.append(_PlannedUpload(markdown, content, original))
        elif original is not None:
            uploads.append(_PlannedUpload(original))

    return _CollectionPlan(tuple(uploads), tuple(dropped), len(relative_paths))


def _extract(archive_path: Path, root: Path) -> None:
    """Extract the archive at *archive_path* into *root*, keeping each member's date.

    A member without a date, see :func:`member_mtime`, keeps the extraction time.
    """
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            path = archive.extract(info, root)

            if (timestamp := member_mtime(info)) is not None:
                os.utime(path, (timestamp, timestamp))


@dataclass(slots=True)
class _Tally:
    """What a collection import landed and refused so far."""

    failed: list[FailedFile]
    markdown: int = 0
    converted: int = 0

    @property
    def completed(self) -> int:
        """Every member is either a description, an attachment or a failure."""
        return self.markdown + self.converted + len(self.failed)


async def process_collection(
    store: WritableWorkspace,
    archive_path: Path,
    ctx: ProgressReporter,
    dest_dir: str = "",
) -> CollectionCompleteEvent:
    """Process a ZIP collection, reporting per-file progress to *ctx*, and return its summary.

    Re-validates the archive against the limits before extracting (the same
    cheap central-directory scan the request path runs up front), so extraction
    is never reached for an unsafe archive, even when called directly.  Each
    file then flows through :func:`~hivegent.workspace.uploads.upload`, which converts it without the
    workspace lock and holds it only to commit, so the rest of the workspace
    stays responsive while a large collection processes, and a cancel mid-run
    drops only the file being converted while earlier files survive.

    :func:`_plan_collection` fixes every member's role up front.  A markdown and
    its companion original flow through one upload, so neither can land without
    the other.  The cbrkit companions of a case base, its sidecar included, are
    never imported.
    """
    await anyio.to_thread.run_sync(validate_collection_archive, archive_path)

    with tempfile.TemporaryDirectory() as tmp_dir:
        extract_root = Path(tmp_dir)

        # Planning reads the workspace, which a job does only in a document slot.
        async with manager.document():
            try:
                await anyio.to_thread.run_sync(_extract, archive_path, extract_root)
            except (zipfile.BadZipFile, zlib.error) as exc:
                raise ChangeRefused(
                    status_code=400, detail=_extract_failed(str(exc)).current
                ) from exc

            plan = await anyio.to_thread.run_sync(
                _plan_collection, store.path, extract_root, dest_dir
            )

        tally = _Tally(list(plan.dropped))

        async def _run_upload(planned: _PlannedUpload) -> None:
            # Failures are recorded, not raised, so one bad file never aborts the
            # batch, while a cancel still propagates and drops the upload.
            p, original = planned.entry, planned.original

            try:
                async with manager.document():
                    content, companion, modified_at = await anyio.to_thread.run_sync(
                        planned.read, extract_root
                    )
                    await upload(
                        store,
                        p.safe,
                        content,
                        origin="collection",
                        companion=companion,
                        modified_at=modified_at,
                    )
            except Exception as exc:  # noqa: BLE001
                tally.failed.append(
                    _record_failure(p.relative_path, _REASON_CONVERSION, exc=exc)
                )

                if original is not None:
                    tally.failed.append(
                        _record_failure(original.relative_path, _REASON_OWNER_FAILED)
                    )
            else:
                if p.is_markdown:
                    tally.markdown += 1
                else:
                    tally.converted += 1

                if original is not None:
                    tally.converted += 1

            ctx.set_progress(tally.completed, plan.total)

        # Seed the counter (drops already included) before the first conversion
        # so the tray shows a live counter from the start; a slow first file
        # (docling can take minutes) would otherwise leave the job on a bare
        # "Processing" spinner with nothing telling the user work is underway.
        ctx.set_progress(tally.completed, plan.total)
        # Logical entries run concurrently up to the collection cap.  Markdown
        # companions are already folded into their owner's upload.
        _ = await gather(_run_upload, plan.uploads, limit=settings.jobs.max_concurrency)

    return CollectionCompleteEvent(
        markdown_files=tally.markdown,
        converted_attachments=tally.converted,
        failed_files=tally.failed,
        message=_uploaded(tally.markdown, tally.converted, len(tally.failed)).current,
    )
