"""The SQL a ``DocumentFilter`` compiles to hides exactly what the filter hides."""

from collections.abc import Iterator
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from hivegent import retrieval
from hivegent.db.documents import accessible_documents
from hivegent.db.models import Document
from hivegent.reach import Reach
from hivegent.shared.formats import DOCUMENT_EXTENSION
from hivegent.store import GlobalScope, User, WorkspaceScope
from hivegent.types import DocumentFilter
from tests.helpers import doc, folder

USER = User("u", read_groups=frozenset({"team"}))
STORES = USER.workspaces()

STEMS = (
    "a",
    "a.assets/fig1",
    "ab",
    "dir",
    "dir/b",
    "dirx/c",
    "100%_done/d",
    "100xxdone/e",
)

FILTERS = (
    DocumentFilter(),
    DocumentFilter(frozenset({folder("")})),
    DocumentFilter(frozenset({folder("dir")})),
    DocumentFilter(frozenset({doc("a.md")})),
    DocumentFilter(frozenset({doc("a.pdf"), doc("dirx/c.md")})),
    DocumentFilter(frozenset({folder("100%_done")})),
)


@pytest.fixture(scope="module")
def engine() -> Iterator[sa.Engine]:
    """Every stem in every store, on an in-memory SQLite database."""
    engine = sa.create_engine("sqlite://")
    Document.metadata.create_all(
        engine, tables=[sa.Table("documents", Document.metadata)]
    )

    with engine.begin() as connection:
        for store in STORES:
            _ = connection.execute(
                sa.insert(Document),
                [
                    {
                        "workspace_key": store.store_key,
                        "stem_path": stem,
                        "entry_kind": "user_markdown",
                        "origin": "upload",
                        "generated_by": "user",
                        "pipeline": "test",
                        "line_count": 1,
                    }
                    for stem in STEMS
                ],
            )

    yield engine
    engine.dispose()


def _expected(
    engine: sa.Engine, filters: dict[WorkspaceScope, DocumentFilter]
) -> set[UUID]:
    """The ids the Python filters admit among the documents of every store."""
    with engine.connect() as connection:
        rows = connection.execute(
            sa.select(Document.id, Document.workspace_key, Document.stem_path)
        ).all()

    by_key = {store.store_key: store.scope for store in STORES}

    return {
        row.id
        for row in rows
        if filters.get(by_key[row.workspace_key], DocumentFilter())(
            row.stem_path + DOCUMENT_EXTENSION
        )
    }


@pytest.mark.parametrize("document_filter", FILTERS)
def test_sql_filter_matches_the_python_filter(
    engine: sa.Engine, document_filter: DocumentFilter
) -> None:
    filters = {STORES[2].scope: document_filter, STORES[1].scope: document_filter}

    with engine.connect() as connection:
        admitted = set(connection.scalars(accessible_documents(Reach(USER, filters))))

    assert admitted == _expected(engine, filters)


async def test_search_enrichment_rechecks_current_visibility(
    engine: sa.Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only indexed hits still in reach get a source, even if all IDs were found."""
    user = User("other")
    reach = Reach(user, {GlobalScope(): DocumentFilter(frozenset({doc("ab.md")}))})

    with engine.connect() as connection:
        _ = connection.execute(
            sa.update(Document)
            .where(Document.stem_path.in_(("a", "ab")))
            .values(content_digest="indexed")
        )
        ids = list(connection.scalars(sa.select(Document.id)))
        session = AsyncMock(spec=AsyncSession)
        session.execute.side_effect = connection.execute
        session.__aenter__.return_value = session
        monkeypatch.setattr(retrieval, "session", lambda: session)
        sources = await retrieval._load_sources(reach, ids)

    assert [(s.store_key, s.stem_path) for s in sources.values()] == [("global", "a")]
