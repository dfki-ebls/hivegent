"""Indexing the entries of a workspace, and the disk to SQL entry sync.

An entry's row is written with the change that writes the entry, so a move
carries it.  Its chunks are made and embedded without any lock, and land with
their stamp in one transaction under the workspace lock, only while the entry
still holds the content they were made from (:func:`_holds`), else the change
that replaced it indexes it.
"""

import logging
from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from stat import S_ISREG
from types import MappingProxyType
from uuid import UUID

import anyio
import anyio.to_thread
import logfire
from exar.helpers import gather
from exar.ingest.pipeline import Ingested, index_document
from exar.memory import digest
from exar.text import NOT_TEXT_REASON, decode
from sqlalchemy.ext.asyncio import AsyncSession

from .. import retrieval
from ..config import settings
from ..db import documents as db_documents
from ..db import engine as db_engine
from ..jobs import manager
from ..metadata import EntryMetadata
from ..pipelines import (
    AUTO,
    DEFAULT_CHUNKING,
    NO_CHUNKING,
    chunker_fingerprint,
    get_chunker,
)
from ..sources.catalog import chunking_of
from ..store import Workspace, WritableWorkspace
from ..tools.entries import (
    ContentStat,
    EntryPaths,
    Listdir,
    Part,
    list_names,
    resolve_entry_paths,
)
from .locks import locked_transaction
from .metadata import (
    entry_metadata_from_disk,
    refresh_unchanged_entry,
)
from .operations import Root
from .paths import kept_changes

__all__ = [
    "chunk_and_index_document",
    "chunking",
    "description_stat",
    "sync_entries_from_disk",
]

logger = logging.getLogger(__name__)


def chunking(store: Workspace, entry: EntryMetadata) -> str:
    """The chunking pipeline of an entry of *store*, whole for a generated description."""
    if entry.generated_by in ("vision", "stub"):
        return NO_CHUNKING

    pipeline = chunking_of(store)

    return DEFAULT_CHUNKING if pipeline == AUTO else pipeline


def _stat_of(path: Path) -> ContentStat | None:
    """The stat of the file at *path*, ``None`` without one.  Blocking."""
    try:
        st = path.stat()
    except FileNotFoundError, NotADirectoryError:
        return None

    return ContentStat.of(st) if S_ISREG(st.st_mode) else None


async def description_stat(store: Workspace, stem: str) -> ContentStat | None:
    """The stat of the description of the entry at *stem* of *store*, ``None`` without one."""
    return await anyio.to_thread.run_sync(
        _stat_of, store.path / Part(stem, "description").path
    )


async def _holds(
    store: Workspace, document_id: UUID, stat: ContentStat | None, *, s: AsyncSession
) -> bool:
    """Whether the entry *document_id* of *store* still holds the content written at *stat*.

    The row follows a move of its entry, whose rename keeps the stat, while a
    newer write, a delete, or a move to another workspace lets the entry go.
    """
    stem = await db_documents.get_document_stem(store, document_id, s=s)

    return stem is not None and await description_stat(store, stem) == stat


@asynccontextmanager
async def _holding(
    store: WritableWorkspace, document_id: UUID, stat: ContentStat | None
) -> AsyncGenerator[AsyncSession | None]:
    """A transaction under the lock while the entry still holds *stat*, else ``None``."""
    async with locked_transaction(Root.of(store)) as s:
        yield s if await _holds(store, document_id, stat, s=s) else None


@dataclass(frozen=True, slots=True)
class _DocumentTable:
    """The chunk table as an `exar.ingest.pipeline.ChunkStore`, landing while the entry holds *stat*."""

    store: WritableWorkspace
    stat: ContentStat | None

    async def replace(self, document_id: UUID, ingested: Ingested, /) -> bool:
        prepared = await retrieval.prepare_chunks(
            self.store, document_id, ingested.chunks
        )

        async with _holding(self.store, document_id, self.stat) as s:
            if s is None:
                return False

            await retrieval.index_document(self.store, document_id, prepared, s=s)
            await db_documents.set_content_state(
                self.store,
                document_id,
                ingested.digest,
                ingested.chunker,
                self.stat,
                s=s,
            )

            return True


async def chunk_and_index_document(
    store: WritableWorkspace,
    document_id: UUID,
    content: str,
    *,
    stat: ContentStat | None,
    entry: EntryMetadata,
) -> bool:
    """Chunk and embed *content* of the row *document_id*, read or written at *stat*, and land it, see the module.

    Returns whether it landed.
    """
    # Checked first, so content a newer change replaced is neither chunked nor embedded.
    async with db_engine.session() as s:
        if not await _holds(store, document_id, stat, s=s):
            return False

    pipeline = chunking(store, entry)

    with logfire.span(
        "chunk_and_index_document",
        store_key=store.store_key,
        document_id=str(document_id),
        content_length=len(content),
        pipeline=pipeline,
    ) as span:
        # A slot of the jobs bounds the chunking and embedding across every change and reconcile.
        async with manager.document():
            ingested = await index_document(
                document_id,
                content,
                get_chunker(pipeline),
                _DocumentTable(store, stat),
                fingerprint=chunker_fingerprint(pipeline),
            )
        span.set_attribute("landed", ingested is not None)

    return ingested is not None


@dataclass(frozen=True, slots=True)
class Pending:
    """A projection whose row exists, to index outside the lock."""

    document_id: UUID
    content: str
    stat: ContentStat | None
    state: db_documents.EntryState


async def upsert_pending(
    store: WritableWorkspace,
    entry: EntryMetadata,
    content: str,
    stat: ContentStat | None,
    *,
    s: AsyncSession,
) -> Pending:
    """Upsert the row of *entry*, whose description holds *content* at *stat*, to index it."""
    document_id, state = await db_documents.upsert_document(
        store,
        entry,
        chunking(store, entry),
        len(content.splitlines()),
        digest(content),
        s=s,
    )

    return Pending(document_id, content, stat, state)


type _Probe = tuple[EntryPaths, ContentStat | None]


def _probe(workspace_dir: Path, reference: str, listdir: Listdir) -> _Probe:
    """Resolve an entry and stat its description.

    Blocking.  The stat is ``None`` once the description is gone or no file.

    Raises:
        OSError: When the description cannot be stated for any other reason,
            such as a stale or unreadable share, so its row is not taken for gone.
    """
    resolved = resolve_entry_paths(workspace_dir, reference, listdir)

    return resolved, _stat_of(workspace_dir / resolved.description_path)


def _probe_all(store: Workspace, references: Sequence[str]) -> dict[str, _Probe]:
    """:func:`_probe` every reference in one pass, listing each folder once.

    Blocking.  A reference that fails to probe is logged and left out.
    """
    workspace_dir = store.path
    listdir = cache(list_names)
    probes: dict[str, _Probe] = {}

    for reference in references:
        try:
            probes[reference] = _probe(workspace_dir, reference, listdir)
        except Exception:
            logger.warning(
                "Failed to reconcile %s/%s from disk",
                store.store_key,
                reference,
                exc_info=True,
            )

    return probes


def _chunked_currently(
    store: Workspace, state: db_documents.EntryState, entry: EntryMetadata
) -> bool:
    """Whether the row *state* was indexed, by the chunker the entry is chunked with now.

    A chunker that cannot be built, such as of a missing extra, never matches,
    so the entry's sync reports why.  An unindexed row, without a digest, never
    does either, such as one a failed conversion unindexed, which keeps its chunker.
    """
    if state.content_digest is None:
        return False

    try:
        return state.chunker == chunker_fingerprint(chunking(store, entry))
    except ValueError:
        return False


def _is_current(
    store: Workspace,
    resolved: EntryPaths,
    stat: ContentStat | None,
    state: db_documents.EntryState | None,
) -> bool:
    """Whether the row *state* already matches the entry's files and chunker, so nothing is to be done."""
    if stat is None or state is None or state.content_stat != stat:
        return False

    entry = entry_metadata_from_disk(resolved, state.metadata)

    return state.metadata == entry and _chunked_currently(store, state, entry)


async def index_projection(store: WritableWorkspace, pending: Pending) -> bool:
    """Index *pending* if its text or chunker changed, else stamp its stat, returning whether SQL changed.

    Its row already holds the entry's metadata, written with it.
    """
    state, entry = pending.state, pending.state.metadata

    if state.content_digest != digest(pending.content) or not _chunked_currently(
        store, state, entry
    ):
        return await chunk_and_index_document(
            store, pending.document_id, pending.content, stat=pending.stat, entry=entry
        )

    if state.content_stat == pending.stat:
        return False

    async with _holding(store, pending.document_id, pending.stat) as s:
        if s is None:
            return False

        await db_documents.set_content_stat(
            store, pending.document_id, pending.stat, s=s
        )

        return True


async def _derive_entry(
    store: WritableWorkspace,
    resolved: EntryPaths,
    stat: ContentStat | None,
    *,
    s: AsyncSession,
) -> Pending | bool:
    """Re-derive one logical entry's row from its on-disk markdown, returning what to index or whether SQL changed.

    Drops the row of a description gone from disk, unless a change is kept
    whose parked files may hold it or the row is pending beside its original, skips an untouched description via a
    cheap stat fast-path, re-stamps metadata and stat when only companion
    files or the stat moved, and otherwise reads the description and upserts
    its row to index.  The row is read here, so it is the one of the files
    probed.  An entry with no prior row is stamped ``origin="imported"``,
    since its provenance cannot be recovered from disk, an existing entry
    keeps its stored provenance.  A description that changed since *stat* was
    probed is left to the change that wrote it.  *s* is a transaction under
    the workspace lock.
    """
    workspace_dir = store.path
    description = resolved.description_path

    if await anyio.to_thread.run_sync(_stat_of, workspace_dir / description) != stat:
        return False

    state = await db_documents.get_entry_state(store, description, s=s)

    if stat is None:
        if await anyio.to_thread.run_sync(kept_changes):
            return False

        # A pending row beside its original awaits the conversion a failed one
        # dropped the description of, which a sync or an upload retries.
        if (
            state is not None
            and state.content_digest is None
            and resolved.original_path is not None
        ):
            return False

        # Entry gone on disk: drop the row if one exists (chunks cascade).
        return await db_documents.delete_document(store, description, s=s)

    entry = entry_metadata_from_disk(resolved, state.metadata if state else None)

    # A stored stat equal to the file's means the digest cannot have changed,
    # unless the chunks were made with another chunker.
    if (
        state is not None
        and state.content_stat == stat
        and _chunked_currently(store, state, entry)
    ):
        return await refresh_unchanged_entry(store, state, entry, stat, s=s)

    decoded = await anyio.to_thread.run_sync(
        lambda: decode((workspace_dir / description).read_bytes())
    )

    if decoded is None:
        # A description that is not text at all cannot be chunked; leave any
        # existing row untouched rather than replacing it with garbage.
        logger.warning("Skipping %s: content %s", description, NOT_TEXT_REASON)
        return False

    return await upsert_pending(store, entry, decoded.text, stat, s=s)


async def sync_entries_from_disk(
    store: WritableWorkspace,
    references: Iterable[str],
    states: Mapping[str, db_documents.EntryState] = MappingProxyType({}),
) -> int:
    """Fold a batch of on-disk entry changes into SQL, taking the lock per entry only to read it and write its rows.

    The fold-back primitive a future read-write shell tool calls once a
    session ends: pass every touched description path and SQL is re-derived
    from the current bytes in one idempotent pass.  Reused by the
    startup reconciler, which passes every entry on disk and every SQL row, so
    a row whose description is gone is dropped here too, and the state of every
    row it read in one query as *states*, by description path, which only skips
    the entries already current.  Every other entry's row is read again under
    the lock, so a change meanwhile is never mistaken for the snapshot.
    Returns the number of entries whose index changed.

    Each entry is isolated: one file that fails to index (a chunker or embedder
    error, unreadable bytes) is logged and skipped so the rest of the batch
    still reconciles.  Each write commits on its own, so skipping a failure
    cannot corrupt the ones that follow.
    """
    probes = await anyio.to_thread.run_sync(
        _probe_all, store, tuple(references), abandon_on_cancel=True
    )
    stale = [
        reference
        for reference, (resolved, stat) in probes.items()
        if not _is_current(store, resolved, stat, states.get(resolved.description_path))
    ]

    async def sync(reference: str) -> bool:
        resolved, stat = probes[reference]

        try:
            async with locked_transaction(Root.of(store)) as s:
                derived = await _derive_entry(store, resolved, stat, s=s)

            if isinstance(derived, bool):
                return derived

            return await index_projection(store, derived)
        except Exception:
            logger.warning(
                "Failed to reconcile %s/%s from disk",
                store.store_key,
                reference,
                exc_info=True,
            )

            return False

    changed = await gather(sync, stale, limit=settings.jobs.max_concurrency)

    return sum(changed)
