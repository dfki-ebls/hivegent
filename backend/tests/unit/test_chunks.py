"""Unit tests for indexing an entry outside the workspace lock."""

import anyio
import pytest
from exar.memory import digest
from exar.typing import Chunk

from hivegent import workspace
from hivegent.store import WritableWorkspace
from hivegent.tools.changes import Move
from hivegent.workspace import Location, Root, indexing
from tests.helpers import FakeIndex, entry

ENTRY = entry("doc")


async def _index(store: WritableWorkspace, index: FakeIndex) -> bool:
    async with index.session() as s:
        document_id, _ = await index.upsert_document(
            store, ENTRY, "markdown", 1, digest("body"), s=s
        )

    return await indexing.chunk_and_index_document(
        store, document_id, "body", stat=None, entry=ENTRY
    )


async def test_chunks_land_with_their_stamp(
    user_store: WritableWorkspace, index: FakeIndex
) -> None:
    assert await _index(user_store, index)

    state = index.rows[user_store.store_key, "doc"].state
    assert state.content_digest is not None
    assert [e.stem_path for e in index.indexed] == ["doc"]


async def test_a_failed_write_leaves_the_stamp(
    user_store: WritableWorkspace, index: FakeIndex
) -> None:
    index.failing = {"doc"}

    with pytest.raises(RuntimeError, match="chunks failed to write"):
        await _index(user_store, index)

    assert index.rows[user_store.store_key, "doc"].state.content_digest is None


async def test_chunks_of_content_the_entry_let_go_do_not_land(
    user_store: WritableWorkspace, index: FakeIndex
) -> None:
    """A newer write changed the description since it was read, so its own indexing lands instead."""
    user_store.path.joinpath("doc.md").write_text("newer")

    assert not await _index(user_store, index)
    assert index.indexed == []


async def test_indexing_lets_other_changes_in_and_follows_a_move(
    user_store: WritableWorkspace, index: FakeIndex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chunks made while the workspace changed land on the entry, which a move carried."""
    entered, release = anyio.Event(), anyio.Event()

    async def chunk(text: str) -> list[Chunk]:
        if text == "slow":
            entered.set()
            _ = await release.wait()

        return []

    monkeypatch.setattr(indexing, "get_chunker", lambda _pipeline: chunk)
    async with anyio.create_task_group() as group:
        _ = group.start_soon(workspace.upload, user_store, "a.md", b"slow")
        await entered.wait()
        await workspace.upload(user_store, "b.md", b"fast")
        root = Root.of(user_store)
        _ = await workspace.Gateway().apply_items(
            (Move(Location(root, "a.md"), Location(root, "c.md")),)
        )
        release.set()

    assert index.rows[user_store.store_key, "c"].state.content_digest == digest("slow")
    assert index.rows[user_store.store_key, "b"].state.content_digest == digest("fast")
