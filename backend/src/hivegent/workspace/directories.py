"""Store-wide wipes.

Creating, moving, and deleting a directory are changeset items
(:mod:`~hivegent.workspace.changeset`), so they commit atomically with whatever
else a change does.  The store-wide wipe takes the lock so it cannot race a
commit, while an entry still indexing finds its row gone and lands nothing.
"""

import asyncio

from ..config import settings
from ..db.workspaces import delete_workspace
from ..files import remove_path
from ..store import Workspace
from ..tools.changes import WorkspaceChanged
from .changeset.apply import RowChange, commit_change
from .operations import Root
from .paths import _Journal

__all__ = [
    "delete_all",
    "delete_workspace_root",
]


async def delete_all(store: Workspace) -> None:
    """Wipe every trace of a workspace: its files and its row.

    Its documents and their chunks cascade-delete with the row, which the next
    document to land materialises again, so no reconcile finds a row without
    its folder.  The folder is parked in the journal of the change, so it
    returns when the row is not deleted, and goes with the staging area otherwise.
    """

    async def wipe(
        journal: _Journal, _: None
    ) -> tuple[tuple[None, WorkspaceChanged], list[RowChange]]:
        await asyncio.to_thread(journal.remove, store.path)
        changed = WorkspaceChanged((store.scope.prefix,))

        return (None, changed), [lambda s: delete_workspace(store, s=s)]

    await commit_change([Root.of(store)], lambda _: None, wipe)


async def delete_workspace_root() -> None:
    """Wipe the entire workspace tree on disk, the sources' mirrors included.

    Removes ``<data_dir>/workspace/`` and ``<data_dir>/sources/`` and
    re-creates the empty workspace root.  Used by the admin "reset workspace
    files" action; the caller is responsible for clearing the matching SQL
    documents (cascade then drops the vector rows) and the sources' sync
    state, since this is a filesystem-only operation.
    """
    workspace_root = Workspace.workspace_root()
    await asyncio.to_thread(remove_path, workspace_root)
    await asyncio.to_thread(remove_path, settings.data_dir / "sources")
    workspace_root.mkdir(parents=True, exist_ok=True)
