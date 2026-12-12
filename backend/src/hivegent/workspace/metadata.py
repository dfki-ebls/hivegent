"""Entry metadata derivation and digest-skip reconciliation.

The canonical :class:`~hivegent.metadata.EntryMetadata` for a logical
entry, derived from its on-disk paths while preserving SQL-only provenance,
plus the helper that re-stamps a digest-unchanged entry without touching its
chunks.
"""

from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType

import anyio
import anyio.to_thread
from sqlalchemy.ext.asyncio import AsyncSession

from ..aio import both
from ..db import documents as db_documents
from ..db import engine as db_engine
from ..metadata import EntryGeneratedBy, EntryKind, EntryMetadata, EntryOrigin
from ..shared.formats import EntryProjection, projection_for
from ..shared.l10n import Localized
from ..store import Workspace
from ..tools.changes import ChangeRefused
from ..tools.entries import (
    CASE_BASE_KINDS,
    ContentStat,
    EntryPaths,
    FileKind,
    entry_exists,
    resolve_entry_paths,
)
from .paths import document_not_found, no_original

__all__ = [
    "current_entry_metadata",
    "find_described_source",
    "find_original",
    "find_source",
    "resolve_entry",
]


def merge_entry_paths(
    resolved: EntryPaths, metadata: EntryMetadata | None
) -> EntryPaths:
    """Overlay an entry's recorded SQL paths onto the ones discovered on disk.

    The SQL row wins for every companion file it names, since it knows which
    original and assets directory belong to the entry; disk resolution fills in
    whatever the row leaves unset, so a stray original beside an indexed
    description is still treated as part of the entry, exactly as the inventory
    reads already group it.
    """
    if metadata is None:
        return resolved

    recorded = EntryPaths.entry(resolved.stem_path, metadata.original_path)
    kinds: set[FileKind] = {*resolved.kinds, *recorded.kinds}

    if metadata.assets_dir is not None:
        kinds.add("assets")

    # The cbrkit companions found on disk belong to the disk's original only.
    if metadata.original_path is not None and recorded.suffix != resolved.suffix:
        kinds -= CASE_BASE_KINDS

    return EntryPaths(
        resolved.stem_path,
        frozenset(kinds),
        recorded.suffix if metadata.original_path is not None else resolved.suffix,
    )


def entry_paths(
    store: Workspace, safe: str, metadata: EntryMetadata | None
) -> EntryPaths:
    """Resolve the files of an entry a removal or a move takes with it, given its row.

    Works for entries without a SQL row or description file too (e.g. a
    stray original that was never ingested), so any on-disk entry can
    always be removed through the API.  Blocking: it lists the entry's
    directory.
    """
    workspace = store.path

    if not metadata and not entry_exists(workspace, safe):
        raise ChangeRefused(
            status_code=404, detail=document_not_found(store.scope.render(safe)).current
        )

    return merge_entry_paths(resolve_entry_paths(workspace, safe), metadata)


async def resolve_entry(store: Workspace, reference: str) -> EntryPaths:
    """Resolve a logical entry's paths from disk, overlaid with its SQL row."""

    async def row() -> EntryMetadata | None:
        async with db_engine.session() as s:
            return await db_documents.get_entry_metadata(store, reference, s=s)

    resolved, metadata = await both(
        anyio.to_thread.run_sync(
            lambda: resolve_entry_paths(store.workspace_dir(), reference)
        ),
        row(),
    )

    return merge_entry_paths(resolved, metadata)


async def _find_file(
    store: Workspace,
    reference: str,
    local: str | None,
    missing: Callable[[str], Localized[str]],
) -> Path:
    def locate() -> Path | None:
        full_path = store.locate(local) if local else None

        return full_path if full_path is not None and full_path.is_file() else None

    full_path = await anyio.to_thread.run_sync(locate)

    if full_path is None:
        raise ChangeRefused(
            status_code=404, detail=missing(store.scope.render(reference)).current
        )

    return full_path


async def find_original(store: Workspace, reference: str) -> Path:
    """The absolute path of the original behind *reference*'s entry.

    Raises:
        ChangeRefused: When the entry has no original on disk.
    """
    entry = await resolve_entry(store, reference)

    return await _find_file(store, reference, entry.original_path, no_original)


async def find_described_source(store: Workspace, reference: str) -> tuple[Path, Path]:
    """The absolute paths of *reference*'s source, as `find_source` finds it, and of its description.

    Raises:
        ChangeRefused: When the entry lacks either on disk.
    """
    entry = await resolve_entry(store, reference)

    return await both(
        _find_file(store, reference, entry.source_path, document_not_found),
        _find_file(store, reference, entry.description_path, document_not_found),
    )


async def find_source(store: Workspace, reference: str) -> Path:
    """The absolute path of *reference*'s original, else its description.

    Raises:
        ChangeRefused: When the entry has neither on disk.
    """
    entry = await resolve_entry(store, reference)

    return await _find_file(store, reference, entry.source_path, document_not_found)


async def current_entry_metadata(
    store: Workspace, reference: str, *, s: AsyncSession
) -> EntryMetadata:
    """The metadata *reference*'s entry is indexed with: its row, else what its files say.

    An entry without a row takes the provenance of an upload.
    """
    row = await db_documents.get_entry_metadata(store, reference, s=s)

    if row is not None:
        return row

    return await _infer_entry_metadata(store, reference)


async def _infer_entry_metadata(store: Workspace, reference: str) -> EntryMetadata:
    """Infer an uploaded entry's metadata from disk when it has no row."""
    resolved = await anyio.to_thread.run_sync(
        resolve_entry_paths, store.path, reference
    )

    return entry_metadata_from_disk(resolved, None, origin="upload")


def build_entry_metadata(
    *,
    stem_path: str,
    description_path: str,
    original_path: str | None,
    assets_dir: str | None,
    entry_kind: EntryKind,
    origin: EntryOrigin,
    generated_by: EntryGeneratedBy,
    converter: str | None = None,
) -> EntryMetadata:
    """Build the canonical metadata for a logical entry."""
    return EntryMetadata(
        entry_kind=entry_kind,
        stem_path=stem_path,
        description_path=description_path,
        original_path=original_path,
        assets_dir=assets_dir,
        origin=origin,
        generated_by=generated_by,
        converter=converter,
    )


_REDISCOVERED_KINDS: Mapping[EntryProjection, tuple[EntryKind, EntryGeneratedBy]] = (
    MappingProxyType(
        {
            EntryProjection.MARKDOWN: ("user_markdown", "user"),
            EntryProjection.IMAGE: ("image", "vision"),
            EntryProjection.VIDEO: ("video", "vision"),
            EntryProjection.CONVERTIBLE: ("convertible", "converter"),
        }
    )
)
"""What a rediscovered entry's original says its description was produced by.

The same routing :func:`~hivegent.workspace.prepare.prepare_upload` dispatches
on, so a row rebuilt from disk describes the entry the way the uploader would
have.  Getting this wrong is not cosmetic: retrieval attaches an entry's
original only when it reads back as ``image``.
"""


def entry_metadata_from_disk(
    resolved: EntryPaths,
    existing: EntryMetadata | None,
    *,
    origin: EntryOrigin = "imported",
) -> EntryMetadata:
    """Build current disk metadata, preserving SQL-only provenance when present.

    Without a prior row the provenance is inferred from the files alone: a lone
    description is user markdown, and one sitting beside an original is that
    original's projection.  A markdown upload that carried a companion original
    is the one shape this infers wrongly, and only after its row was lost.
    Such an entry takes *origin*, ``imported`` for one rediscovered on disk.
    """
    kind, generated_by = (
        _REDISCOVERED_KINDS[projection_for(resolved.original_path)]
        if resolved.original_path is not None
        else _REDISCOVERED_KINDS[EntryProjection.MARKDOWN]
    )
    return build_entry_metadata(
        stem_path=resolved.stem_path,
        description_path=resolved.description_path,
        original_path=resolved.original_path,
        assets_dir=resolved.assets_dir,
        entry_kind=existing.entry_kind if existing else kind,
        origin=existing.origin if existing else origin,
        generated_by=existing.generated_by if existing else generated_by,
        converter=existing.converter if existing else None,
    )


async def refresh_unchanged_entry(
    store: Workspace,
    state: db_documents.EntryState,
    current: EntryMetadata,
    stat: ContentStat | None,
    *,
    s: AsyncSession,
) -> bool:
    """Sync a digest-unchanged entry's metadata + stat key, skipping no-op writes.

    Chunks are never touched here: write only when the companion-file metadata
    or the stat key drifted, so a steady-state boot does no SQL work at all.
    Returns whether SQL changed.
    """
    if state.metadata == current and state.content_stat == stat:
        return False
    return await db_documents.update_entry(store, current, stat, s=s)
