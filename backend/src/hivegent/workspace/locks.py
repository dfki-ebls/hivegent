"""Serialisation of workspace changes.

Every change holds the lock of each root it changes, with one transaction
inside them, and does its slow work before.  The locks live in memory, since
one server writes a data directory (:func:`hivegent.db.engine.exclusive_storage`), and
are held while the file journal settles a commit, which a transaction-scoped
database lock would already release.
"""

from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from weakref import WeakValueDictionary

import anyio
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import engine as db_engine
from .operations import Root

__all__ = ["locked", "locked_transaction"]


# Every root's lock, by its `store_key`, held only while a change holds or
# awaits it, so a conversation's folder leaves no lock behind.  Only the event
# loop reaches it, and an unheld lock has no state worth keeping.
_locks: WeakValueDictionary[str, anyio.Lock] = WeakValueDictionary()


def _root_lock(root: Root) -> anyio.Lock:
    """The lock guarding changes to *root*, whichever kind it is.

    Every change takes it, so this is where a workspace granted short of
    writing is refused, whichever surface the change came from, a source's
    mirror always among them for a principal.

    Raises:
        AccessDenied: When *root* is a workspace not granted for writing.
    """
    if root.store is not None:
        root.store.require_writable()

    lock = _locks.get(root.store_key)

    if lock is None:
        lock = _locks[root.store_key] = anyio.Lock()

    return lock


@asynccontextmanager
async def locked(*roots: Root) -> AsyncGenerator[None]:
    """Hold the locks of every root in *roots* for the block.

    Taken in a stable ``store_key`` order, so two changes spanning the same
    roots in opposite directions (a move from the personal workspace into
    a group and one back) can never deadlock.

    Raises:
        AccessDenied: When a root is a workspace not granted for writing.
    """
    unique = {root.store_key: root for root in roots}

    async with AsyncExitStack() as stack:
        for key in sorted(unique):
            await stack.enter_async_context(_root_lock(unique[key]))

        yield


@asynccontextmanager
async def locked_transaction(*roots: Root) -> AsyncGenerator[AsyncSession]:
    """Hold the locks of *roots* with one transaction inside them, see :func:`locked`."""
    async with locked(*roots), db_engine.session() as s:
        yield s
