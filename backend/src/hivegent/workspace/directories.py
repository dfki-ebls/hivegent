"""Store-wide wipes.

Creating, moving, and deleting a directory are changeset items
(:mod:`~hivegent.workspace.changeset`), so they commit atomically with whatever
else a change does.  The store-wide wipe takes the lock so it cannot race a
commit, while an entry still indexing finds its row gone and lands nothing.
"""

from collections.abc import Sequence

import anyio
import anyio.to_thread

from ..config import settings
from ..db.workspaces import delete_workspace
from ..files import remove_path
from ..store import Workspace
from ..tools.changes import WorkspaceChanged
from .changeset.apply import RowChange, commit_change
from .operations import Root
from .paths import Journal

__all__ = [
    "delete_all",
    "delete_workspace_root",
]


async def delete_all(
    store: Workspace, *beside: Root, rows: Sequence[RowChange] = ()
) -> None:
    """Wipe every trace of a workspace: its files and its row, with the folders of *beside* and the changes of *rows*.

    Its documents and their chunks cascade-delete with the row, which the next
    document to land materialises again, so no reconcile finds a row without
    its folder.  Everything is one change under the locks of every root, so no
    write to one lands in the middle of it.  The folders are parked in the
    journal of the change, so they return when the rows are not changed, and
    go with the staging area otherwise.
    """
    roots = [Root.of(store), *beside]

    async def wipe(
        journal: Journal, _: None
    ) -> tuple[tuple[None, WorkspaceChanged], list[RowChange]]:
        for root in roots:
            await anyio.to_thread.run_sync(journal.remove, root.path)

        changed = WorkspaceChanged((store.scope.prefix,))

        return (None, changed), [lambda s: delete_workspace(store, s=s), *rows]

    await commit_change(roots, lambda _: None, wipe)


async def delete_workspace_root() -> None:
    """Wipe the entire workspace tree on disk, the sources' mirrors included.

    Removes ``<data_dir>/workspace/`` and ``<data_dir>/sources/`` and
    re-creates the empty workspace root.  Used by the admin "reset workspace
    files" action; the caller is responsible for clearing the matching SQL
    documents (cascade then drops the vector rows) and the sources' sync
    state, since this is a filesystem-only operation.
    """
    workspace_root = Workspace.workspace_root()
    await anyio.to_thread.run_sync(remove_path, workspace_root)
    await anyio.to_thread.run_sync(remove_path, settings.data_dir / "sources")
    workspace_root.mkdir(parents=True, exist_ok=True)
