"""Embedding + vector search over the global ``chunks`` table.

Hivegent owns the ``chunks`` table schema as a declarative ORM class
in :mod:`hivegent.db.models`, managed by Alembic, and cbrkit reads it via
:class:`~cbrkit.indexable.Pgvector` with ``model=Chunk``.  Writes go through
cbrkit's :meth:`storage.replace_where` with full row mappings
(``id -> {text, document_id, idx, ...}``), cbrkit derives the
``embedding`` from the ``text`` column and Postgres fills ``tsv``, while
hivegent stays in charge of the schema.  cbrkit embeds the batch ahead
(``prepare``), so DELETE and INSERT are all a transaction is ever held for.

Public surface:

- :func:`prepare_chunks` embeds a document's chunks ahead of their write,
  and :func:`index_document` replaces its chunk rows with them in the
  transaction of the caller through cbrkit's ``replace_where``.
- :func:`document_memory` is the `exar.typing.Memory` of the chunks a
  caller may read, an `exar.cbrkit.IndexMemory` over the chunk index scoped
  to them (:func:`chunk_memory`), so the search tool, experience, and
  retrieval metrics search the same scope.
- :func:`build_search_tool` builds a search tool scoped to the
  workspaces the caller can access.
- :func:`reconcile_index_state` fits the index columns to the declared
  model and re-embeds in place when the configured embedding model changes.
"""

import logging
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

import anyio
import anyio.to_thread
import httpx2
import sqlalchemy as sa
from cbrkit.indexable import (
    Hybrid,
    Pgvector,
    PgvectorRetriever,
    Prepared,
    Search,
    Unscoped,
)
from cbrkit.retrieve.rerank import HTTP, Rerank
from cbrkit.sim.embed import PydanticAI
from cbrkit.typing import CbrFunc, EmbeddingFunc, NumpyArray, RerankFunc
from exar.cbrkit import IndexMemory
from exar.memory import Gated
from exar.policy import Effect
from exar.typing import Chunk as ParsedChunk
from exar.typing import Hit, Tool, ToolResult
from pydantic import JsonValue, TypeAdapter
from pydantic_ai.embeddings import Embedder
from pydantic_ai.embeddings.openai import OpenAIEmbeddingModel
from sqlalchemy.ext.asyncio import AsyncSession

from .config import model_settings, reveal
from .config.llm import LlmProviderSettings
from .config.retrieval import (
    LocalEmbeddingSettings,
    LocalRerankSettings,
    RemoteEmbeddingSettings,
    RemoteRerankSettings,
)
from .db import documents as db_documents
from .db.engine import session
from .db.models import Chunk, Document
from .http_client import get_trusted_http_client
from .llm import create_openai_provider
from .local_models import local_embedder, local_reranker, warm_up
from .reach import Reach
from .security import OperatorUrl
from .shared.formats import is_image_suffix
from .store import WritableWorkspace
from .tools.entries import Part
from .tools.retrieval import SEARCHES, RetrievedChunk, SearchType, search

__all__ = [
    "build_search_tool",
    "chunk_memory",
    "document_memory",
    "embedding_func",
    "index_document",
    "prepare_chunks",
    "reconcile_index_state",
    "warm_index",
]

logger = logging.getLogger(__name__)


# ─── Global embedding + storage state ─────────────────────────────────


def _reranker(
    cfg: LocalRerankSettings | RemoteRerankSettings | None,
    providers: Mapping[str, LlmProviderSettings],
    client: Callable[[OperatorUrl], httpx2.AsyncClient] = get_trusted_http_client,
) -> Rerank | None:
    """The reranker *cfg* configures, ``None`` when disabled.

    A remote one borrows the provider of its endpoint from *providers*, and
    reaches it through the *client* of its URL.
    """
    if cfg is None:
        return None

    model: RerankFunc

    if isinstance(cfg, LocalRerankSettings):
        model = local_reranker(cfg)
    else:
        provider = providers[cfg.endpoint]
        model = HTTP(
            model=cfg.model,
            url=provider.url("rerank"),
            client=client(provider.base_url),
            api_key=reveal(provider.api_key),
            instruction=cfg.instruction,
            extra_body=cfg.request,
        )

    return Rerank(model=model, limit=cfg.top_n)


def _embedder(
    cfg: LocalEmbeddingSettings | RemoteEmbeddingSettings,
    providers: Mapping[str, LlmProviderSettings],
    client: Callable[[OperatorUrl], httpx2.AsyncClient] = get_trusted_http_client,
) -> EmbeddingFunc[str, NumpyArray]:
    """The embedder of documents *cfg* configures, whose `for_queries` embeds the queries.

    A remote one borrows the provider of its endpoint from *providers*, and
    reaches it through the *client* of its URL.
    """
    if isinstance(cfg, LocalEmbeddingSettings):
        return local_embedder(cfg)

    provider = providers[cfg.endpoint]
    # Rides out a blip of the endpoint, while a longer outage fails the request,
    # at boot too, whose interrupted re-embedding resumes after the restart.
    model = OpenAIEmbeddingModel(
        cfg.model,
        provider=create_openai_provider(
            provider, client(provider.base_url), max_retries=5
        ),
    )

    return PydanticAI(
        Embedder(model),
        batch_size=cfg.batch_size,
        concurrency=cfg.concurrency,
        settings=cfg.request,
        query_prefix=cfg.query_prefix,
        document_prefix=cfg.document_prefix,
    )


@dataclass(slots=True, frozen=True, kw_only=True)
class _Index:
    """The chunk index: its embedding models, its indexer, and the reranker of its searches.

    The indexer reaches every chunk, so only indexing and re-embedding hold
    it, and every read narrows it to a :class:`~hivegent.reach.Reach` first
    (:func:`document_memory`).
    """

    embed: EmbeddingFunc[str, NumpyArray]
    indexer: Pgvector[UUID, Chunk]
    reranker: Rerank | None


def _build_index() -> _Index:
    """Wire up the index.  Its table is Alembic's, so the storage creates nothing."""
    from .db.engine import get_engine

    embed = _embedder(model_settings.embedding, model_settings.llm.providers)

    return _Index(
        embed=embed,
        indexer=Pgvector[UUID, Chunk](
            engine=get_engine(),
            key_type=UUID,
            model=Chunk,
            embedder=embed,
            index=Hybrid(),
            value_column=Chunk.text.key,
            vector_column=Chunk.embedding.key,
            tsvector_column=Chunk.tsv.key,
            tsvector_config=model_settings.embedding.text_search_config,
            scope=Unscoped.TABLE,
        ),
        reranker=_reranker(model_settings.rerank, model_settings.llm.providers),
    )


@dataclass(slots=True, eq=False)
class _Lazy[T]:
    """A value built once on first use in a worker thread, so building it never blocks the event loop.

    A build that raised is not kept, so the next call builds again.
    """

    build: Callable[[], T]
    _lock: anyio.Lock = field(default_factory=anyio.Lock, init=False, repr=False)
    _value: T | None = field(default=None, init=False, repr=False)

    async def get(self) -> T:
        if self._value is not None:
            return self._value

        async with self._lock:
            if self._value is None:
                self._value = await anyio.to_thread.run_sync(self.build)

            return self._value


_INDEX = _Lazy(_build_index)


async def _indexer() -> Pgvector[UUID, Chunk]:
    return (await _INDEX.get()).indexer


async def embedding_func() -> EmbeddingFunc[str, NumpyArray]:
    """The document embedding model of the index, built once off the event loop."""
    return (await _INDEX.get()).embed


async def warm_index() -> None:
    """Load the local embedding and rerank models ahead of the first upload and search.

    Their weights load on the first call and cost seconds, which the very first
    upload or search after boot would otherwise pay mid-run.  Called from the
    lifespan so the models are resident before any request lands.  A remote
    model is not called, so an unreachable endpoint does not fail the boot.
    """
    index = await _INDEX.get()
    await warm_up(
        index.embed
        if isinstance(model_settings.embedding, LocalEmbeddingSettings)
        else None,
        index.reranker.model
        if index.reranker is not None
        and isinstance(model_settings.rerank, LocalRerankSettings)
        else None,
    )


async def _document_index(
    store: WritableWorkspace, document_id: UUID
) -> Pgvector[UUID, Chunk]:
    scope = db_documents.writable_chunks(store, document_id)

    return (await _indexer()).narrow(scope)


async def prepare_chunks(
    store: WritableWorkspace, document_id: UUID, chunks: Sequence[ParsedChunk]
) -> Prepared:
    """The rows of *document_id*'s *chunks*, embedded ahead of :func:`index_document`, outside any lock or transaction.

    Each chunk is a :class:`Chunk` row keyed by a generated id, while its
    identity is the UNIQUE ``(document_id, idx)`` pair, and Postgres
    generates ``tsv``.  A chunk whose text the document still holds keeps its
    embedding, so an edit embeds only what it changed.
    """
    rows = [
        Chunk(
            text=c.text,
            document_id=document_id,
            idx=i,
            token_count=c.tokens,
            start_index=c.start,
            end_index=c.end,
            start_line=c.start_line,
            end_line=c.end_line,
        )
        for i, c in enumerate(chunks)
    ]

    index = await _document_index(store, document_id)

    return await index.prepare({row.id: row for row in rows}, reuse=sa.true())


async def index_document(
    store: WritableWorkspace, document_id: UUID, prepared: Prepared, *, s: AsyncSession
) -> None:
    """Replace *document_id*'s chunk rows with *prepared* in the transaction of *s*, none for empty rows."""
    index = await _document_index(store, document_id)
    _ = await index.replace_where(sa.true(), prepared, conn=await s.connection())


async def reconcile_index_state() -> None:
    """Fit the index to the configured embedding model and full-text search before serving.

    cbrkit's ``Pgvector.reconcile`` swaps an embedding column of another
    dimension, recreates a ``tsv`` column of other configurations, and re-embeds
    every row in place once the fingerprint of the stored vectors changed.
    The fingerprint names what defines them, a remote model's request options
    included, not where the model is served, its headers, nor the query
    prefix, which no stored vector holds, compared by value so its formatting does
    not matter.  The rebuild commits page by page, which is acceptable only
    because the lifespan awaits this before the server serves, and an
    interrupted one resumes with the chunks it left without a vector.
    """
    cfg = model_settings.embedding

    if isinstance(cfg, RemoteEmbeddingSettings):
        request = {
            key: value for key, value in cfg.request.items() if key != "extra_headers"
        }
        # A page fills every request the endpoint may hold, so none waits on a short page.
        batch_size = cfg.batch_size * cfg.concurrency
    else:
        request = {}
        batch_size = 1000

    fingerprint = TypeAdapter(JsonValue).validate_python(
        {
            "provider": cfg.provider,
            "model": cfg.model,
            "document_prefix": cfg.document_prefix,
            "request": request,
        }
    )

    if await (await _indexer()).reconcile(fingerprint, batch_size=batch_size):
        logger.warning("Re-embedded every chunk for %s", fingerprint)


# ─── Search ───────────────────────────────────────────────────────────


def chunk_memory(
    storage: Pgvector[UUID, Chunk],
    *,
    search: Search,
    reranker: CbrFunc[UUID, str, float] | None = None,
    candidate_multiplier: int = 1,
    retriever: Callable[..., CbrFunc[UUID, str, float]] = PgvectorRetriever,
) -> Gated[UUID, Chunk]:
    """The chunks of *storage*, its scope included, as an `exar.typing.Memory` of chunk rows by chunk id.

    Chunks are written by indexing their documents (:func:`index_document`),
    so the memory refuses writes.

    Args:
        storage: The chunk index, whose scope admits the chunks, which the
            database evaluates per search and read, so it sees fresh data
            (e.g. a document moved out of reach) and the scan never visits a
            row outside the scope.
        search: Dense, sparse, or hybrid search, whose queries the
            `cbrkit.sim.embed.for_queries` of the embedder of *storage* embeds.
        reranker: Rescores the candidates of a search, none if None.
        candidate_multiplier: How many times the limit of a search the
            reranker rescores.
        retriever: Builds the retrieval of a search over *storage*.
    """
    return Gated(
        memory=IndexMemory.of(
            storage,
            lambda limit: retriever(storage=storage, search=search, limit=limit),
            reranker=reranker,
            candidates=candidate_multiplier,
        ),
        policy=Effect(write="deny"),
        name="chunks",
    )


async def document_memory(
    reach: Reach, *, search_type: SearchType = "hybrid"
) -> Gated[UUID, Chunk]:
    """The :func:`chunk_memory` of the documents *reach* admits.

    Scoping is enforced entirely as a pre-filter at the SQL level: one
    subquery on ``documents`` (:func:`db_documents.accessible_chunks`)
    narrows the indexer, so the HNSW/FTS scan never visits a row the caller
    cannot see, neither one owned by another store nor one the
    conversation's document scope excludes.
    """
    index = await _INDEX.get()

    return chunk_memory(
        index.indexer.narrow(db_documents.accessible_chunks(reach)),
        search=SEARCHES[search_type],
        reranker=index.reranker,
        candidate_multiplier=(
            1
            if model_settings.rerank is None
            else model_settings.rerank.candidate_multiplier
        ),
    )


@dataclass(slots=True, frozen=True)
class _Source:
    """The document a chunk belongs to, as a search result shows it."""

    stem_path: str
    original_suffix: str | None
    store_key: str


async def _load_sources(
    reach: Reach, documents: Collection[UUID]
) -> dict[UUID, _Source]:
    """The documents still visible and indexed when a search loads their names."""
    async with session() as s:
        rows = await s.execute(
            db_documents.indexed_documents(reach)
            .with_only_columns(
                Document.id,
                Document.stem_path,
                Document.original_suffix,
                Document.workspace_key,
            )
            .where(Document.id.in_(list(documents)))
        )

    return {
        key: _Source(stem_path, original_suffix, store_key)
        for key, stem_path, original_suffix, store_key in rows
    }


def build_search_tool(reach: Reach) -> Tool[ToolResult[list[RetrievedChunk]]]:
    """Build a search tool over the :func:`document_memory` of *reach*."""
    store_index = {s.store_key: s for s in reach.stores}

    async def memory(search_type: SearchType) -> Gated[UUID, Chunk]:
        return await document_memory(reach, search_type=search_type)

    async def enrich(hits: Sequence[Hit[UUID, Chunk]]) -> list[RetrievedChunk]:
        if not hits:
            return []

        sources = await _load_sources(reach, {hit.value.document_id for hit in hits})
        results: list[RetrievedChunk] = []

        for hit in hits:
            chunk = hit.value
            source = sources.get(chunk.document_id)
            store = None if source is None else store_index.get(source.store_key)

            if source is None or store is None:
                continue

            results.append(
                RetrievedChunk(
                    store_key=source.store_key,
                    filename=store.scope.render(
                        Part(source.stem_path, "description").path
                    ),
                    chunk_index=chunk.idx,
                    text=chunk.text,
                    token_count=chunk.token_count,
                    start_line=chunk.start_line,
                    end_line=chunk.end_line,
                    start_index=chunk.start_index,
                    end_index=chunk.end_index,
                    image_path=(
                        Part(source.stem_path, "original", source.original_suffix).path
                        if source.original_suffix is not None
                        and is_image_suffix(source.original_suffix)
                        else None
                    ),
                )
            )

        return results

    return search(memory=memory, result_mapper=enrich)
