"""Async engine and session factory.

One PostgreSQL database per deployment, addressed by
``settings.db.url``.  The engines are opened by :func:`engine_lifespan`
and reached through :func:`get_engine` and :func:`session` inside it, so
modules that import this one do not need a configured URL until a lifespan
opens, which keeps tests, doc builds, and tooling imports cheap.
"""

import fcntl
import logging
import os
import signal
import stat
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import anyio
from exar.helpers import task_group
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from ..config import settings
from ..lifespan import LifespanResource

__all__ = [
    "ServerRunning",
    "engine_lifespan",
    "exclusive_storage",
    "get_engine",
    "resolve_database_url",
    "session",
    "transaction",
]

logger = logging.getLogger(__name__)

_ambient: ContextVar[AsyncSession | None] = ContextVar("ambient", default=None)


def resolve_database_url() -> str:
    """Return the configured SQLAlchemy URL.

    The URL is required at the point of first connect, there is no
    fallback dialect because PostgreSQL with ``pgvector`` is the only
    supported backend.
    """
    if settings.db.url is None:
        raise RuntimeError(
            "settings.db.url is unset.  Set HIVEGENT_DB__URL to a "
            "PostgreSQL async URL (e.g. postgresql+psycopg://...)."
        )

    return settings.db.url.get_secret_value()


@dataclass(slots=True, frozen=True)
class _Database:
    """The engines of an open :func:`engine_lifespan` and the sessions of the pooled one.

    ``pool_pre_ping`` costs one round trip per checkout and earns it: the
    ``services-flake`` PostgreSQL is restarted freely underneath a running dev
    server, and without it the pool hands out connections the server has
    already closed, which surface as sporadic 500s rather than a reconnect.

    The lock engine is unpooled, so a lock held for the life of the process never
    takes a slot of the pool of ``engine``, and a released one closes its connection.
    """

    engine: AsyncEngine
    locks: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]


@asynccontextmanager
async def _open_database() -> AsyncGenerator[_Database]:
    """Build the engines, which connect on first use, and dispose them on exit."""
    url = resolve_database_url()
    engine = create_async_engine(
        url,
        echo=settings.db.echo,
        pool_pre_ping=True,
        pool_size=settings.db.pool_size,
        max_overflow=settings.db.max_overflow,
        pool_timeout=settings.db.pool_timeout_seconds,
    )
    locks = create_async_engine(url, echo=settings.db.echo, poolclass=NullPool)

    try:
        yield _Database(
            engine, locks, async_sessionmaker(engine, expire_on_commit=False)
        )
    finally:
        await engine.dispose()
        await locks.dispose()


_shared = LifespanResource("Database engine", _open_database)

# Owned by the FastAPI lifespan and by every command that reaches the database.
engine_lifespan = _shared.lifespan


def get_engine() -> AsyncEngine:
    """Return the pooled async PostgreSQL engine of the open lifespan."""
    return _shared.get().engine


@asynccontextmanager
async def session() -> AsyncGenerator[AsyncSession]:
    """Yield an :class:`AsyncSession` whose transaction commits on success and rolls back on error.

    Writes that land together take the caller's session as ``s``.  Only code
    behind an interface that passes no session, such as a pydantic-ai
    ``ConversationStore``, joins one through :func:`transaction`.
    """
    if (joined := _ambient.get()) is not None:
        yield joined

        return

    async with _shared.get().sessions() as s:
        try:
            yield s
            await s.commit()
        except Exception:
            await s.rollback()
            raise


@asynccontextmanager
async def transaction() -> AsyncGenerator[None]:
    """Run every :func:`session` opened inside in one transaction, committed on success."""
    async with session() as s:
        token = _ambient.set(s)

        try:
            yield
        finally:
            _ambient.reset(token)


_SERVER = func.hashtextextended("hivegent.server", 0)
"""The advisory lock the one running server or a host operation holds exclusively."""

_WATCH_INTERVAL = 5.0
"""Seconds between the checks that the connection holding the server's lock is alive."""

_WATCH_TIMEOUT = 30.0
"""Seconds a check waits for its answer, long enough that a busy database is no lost connection."""


class ServerRunning(RuntimeError):
    """A server or host operation found the database or data volume in use."""


@contextmanager
def _lock_volume() -> Generator[None]:
    """Hold the local data volume through recovery, operation, and shutdown."""
    root = settings.data_dir
    root.mkdir(parents=True, exist_ok=True)
    fd = os.open(root / ".hivegent.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)

    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("The data volume lock must be a regular file.")

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ServerRunning(
                "Another server or host operation is using this data volume."
            ) from exc

        yield
    finally:
        os.close(fd)


@asynccontextmanager
async def _lock_connection() -> AsyncGenerator[AsyncConnection]:
    """A connection of its own that holds a session-level lock and no transaction."""
    async with _shared.get().locks.connect() as conn:
        yield await conn.execution_options(isolation_level="AUTOCOMMIT")


@asynccontextmanager
async def exclusive_storage() -> AsyncGenerator[None]:
    """Hold the data volume and database exclusively until the operation ends.

    Raises:
        ServerRunning: When a server or a host operation holds it.
    """
    with _lock_volume():
        async with _lock_connection() as conn, task_group() as group:
            result = await conn.execute(
                select(func.pg_try_advisory_lock(_SERVER), func.pg_backend_pid())
            )
            locked, pid = result.one()

            if not locked:
                raise ServerRunning(
                    "Another server or host operation is using this database."
                )

            _ = group.start_soon(_watch, conn, pid)

            try:
                yield
            finally:
                group.cancel()


async def _watch(conn: AsyncConnection, pid: int) -> None:
    """End the process if its lock session disappears or stops responding."""
    while True:
        await anyio.sleep(_WATCH_INTERVAL)

        try:
            with anyio.fail_after(_WATCH_TIMEOUT):
                if await conn.scalar(select(func.pg_backend_pid())) != pid:
                    raise RuntimeError("The PostgreSQL lock session was replaced.")
        except Exception:
            logger.critical(
                "Lost the PostgreSQL lock session, ending the process",
                exc_info=True,
            )
            signal.raise_signal(signal.SIGKILL)
