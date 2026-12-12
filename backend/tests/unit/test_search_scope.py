"""The vector search scope and the chunk writes, compiled but never run."""

from collections.abc import Collection, Mapping
from uuid import UUID

import pytest
import sqlalchemy as sa
from cbrkit.indexable import Pgvector, Prepared, Sparse, Unscoped
from exar.typing import Chunk as ParsedChunk
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from hivegent import retrieval
from hivegent.db.documents import _chunks_of, accessible_chunks
from hivegent.db.models import Chunk
from hivegent.reach import Reach
from hivegent.store import GlobalScope, GroupScope, User, UserScope
from hivegent.types import DocumentFilter
from tests.helpers import doc, folder

_USER = User("u", read_groups=frozenset({"team"}))
_DOCUMENT = UUID(int=1)


def _compiled(clause: sa.ColumnElement[bool]) -> tuple[str, Mapping[str, object]]:
    """*clause* as PostgreSQL renders it, with its bound parameters."""
    compiled = clause.compile(dialect=postgresql.dialect())

    return str(compiled), compiled.params or {}


def test_scope_is_one_subquery_binding_per_store_and_entry() -> None:
    """Owners and hidden entries reach SQL, never one parameter per document."""
    hidden = DocumentFilter(frozenset({folder("drafts"), doc("a/re_port.md")}))
    reach = Reach(_USER, {UserScope("u"): hidden})
    sql, params = _compiled(accessible_chunks(reach))

    assert sql.startswith("chunks.document_id IN (SELECT documents.id")
    assert "NOT (" in sql
    assert params["stem_path_2"] == ["a/re_port", "a/re_port.assets"]
    # LIKE wildcards in a name are escaped, so `_` matches only itself.
    assert params["stem_path_3"] == "a//re/_port.assets//"
    assert len(params) == 9


def test_scope_hiding_every_store_matches_nothing() -> None:
    everything = DocumentFilter(frozenset({folder("")}))
    scopes = (GlobalScope(), GroupScope("team"), UserScope("u"))
    reach = Reach(_USER, dict.fromkeys(scopes, everything))
    sql, _ = _compiled(accessible_chunks(reach))

    assert "WHERE (false OR false OR false) AND" in sql


def test_no_read_path_serves_the_chunks_of_a_pending_document() -> None:
    """They hold text its files no longer do, such as redacted text."""
    reach = Reach(_USER, {UserScope("u"): DocumentFilter(frozenset())})

    for query in (accessible_chunks(reach), _chunks_of(_USER.home, _DOCUMENT)):
        sql = str(query.compile(dialect=postgresql.dialect()))

        assert "documents.content_digest IS NOT NULL" in sql
        assert "documents.workspace_key" in sql


async def test_index_document_replaces_the_document_s_chunks_by_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[sa.ColumnElement[bool], Prepared, AsyncConnection | None]] = []

    class Storage(Pgvector[UUID, Chunk]):
        async def replace_where(
            self,
            where: sa.ColumnElement[bool],
            data: Mapping[UUID, Chunk] | Prepared,
            /,
            *,
            conn: AsyncConnection | None = None,
        ) -> Collection[UUID]:
            assert isinstance(data, Prepared)
            calls.append((self.scoped(where), data, conn))

            return []

    storage = Storage(
        engine=create_async_engine("postgresql+psycopg://"),
        key_type=UUID,
        model=Chunk,
        index=Sparse(),
        value_column=Chunk.text.key,
        tsvector_column=Chunk.tsv.key,
        scope=Unscoped.TABLE,
    )

    async def indexer() -> Pgvector[UUID, Chunk]:
        return storage

    monkeypatch.setattr(retrieval, "_indexer", indexer)
    prepared = await retrieval.prepare_chunks(
        _USER.home, _DOCUMENT, [ParsedChunk(text="t", start=0, end=1, tokens=1)]
    )

    joined = storage.engine.connect()

    async def connection(_self: AsyncSession) -> AsyncConnection:
        return joined

    monkeypatch.setattr(AsyncSession, "connection", connection)
    await retrieval.index_document(_USER.home, _DOCUMENT, prepared, s=AsyncSession())

    ((where, data, conn),) = calls

    sql, params = _compiled(where)
    assert "chunks.document_id IN (SELECT documents.id" in sql
    assert params == {"workspace_key_1": _USER.home.store_key, "id_1": _DOCUMENT}
    assert conn is joined
    assert all(isinstance(row["id"], UUID) for row in data.rows)
