"""Per-user memory, one markdown page per person, as an `exar.cbrkit.StorageMemory` wrapped in an `exar.memory.Gated` whose hook materializes the user.

The page is the ``content`` of the person's row in ``memory``, read and
written by a storage of that single case.  The :class:`User` row is
materialized lazily before a write so OIDC identities don't need
pre-registration.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass

import sqlalchemy as sa
from cbrkit.errors import Refused
from cbrkit.indexable import SnapshotIndex, plan_patch
from cbrkit.retrieve import Retriever
from cbrkit.sim.strings import WordCoverage
from cbrkit.typing import Casebase, Patch, Storage
from exar.cbrkit import StorageMemory
from exar.memory import Gated
from exar.typing import Edit, Update

from ..store import User
from .engine import session
from .models import Memory
from .users import ensure_user

__all__ = ["clear_memory", "load_memory", "memory_fits", "save_memory", "user_memory"]


def memory_fits(content: str, previous: str, max_chars: int) -> bool:
    """Whether *content* may replace *previous*, which an oversized page may while it shrinks."""
    return len(content) <= max_chars or len(content) < len(previous)


_ONE_PAGE = "A memory page is one case, keyed by the id of its user"


def _no_new_keys(_taken: Collection[str], _count: int) -> list[str]:
    raise Refused(_ONE_PAGE)


@dataclass(slots=True, frozen=True)
class _Page(SnapshotIndex[str, str], Storage[str, str]):
    """The page of one person as a storage of a single case, the `content` of the row of the user id in `memory`.

    A write serializes with the writers of the same page through an advisory lock of the transaction,
    which also covers the first write, before any row exists to lock.
    """

    user_id: str

    @property
    def key_type(self) -> type[str]:
        return str

    async def get_index(self) -> Casebase[str, str]:
        async with session() as s:
            content = await s.scalar(
                sa.select(Memory.content).where(Memory.user_id == self.user_id)
            )

        return {} if content is None else {self.user_id: content}

    async def patch_index(self, patch: Patch[str, str], /) -> Sequence[str]:
        if patch.empty:
            return []

        async with session() as s:
            await s.execute(
                sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(self.user_id)))
            )
            row = await s.get(Memory, self.user_id)
            stored = {} if row is None else {self.user_id: row.content}
            writes = plan_patch(stored, patch, _no_new_keys)

            if writes.written.keys() | writes.deleted != {self.user_id}:
                raise Refused(_ONE_PAGE)

            if self.user_id in writes.deleted:
                if row is not None:
                    await s.delete(row)
            elif row is None:
                s.add(
                    Memory(user_id=self.user_id, content=writes.written[self.user_id])
                )
            else:
                row.content = writes.written[self.user_id]

        return writes.keys


def user_memory(user: User) -> Gated[str, str]:
    """The memory of a person, one page under the person's user id, searched by the words it shares with a query.

    Raises:
        AccessDenied: For a service principal, which answers many people and
            so remembers nobody.
    """
    user.require_person()

    async def materialize(_changes: Sequence[Edit[str, str]]) -> None:
        async with session() as s:
            await ensure_user(s, user.id)

    return Gated(
        memory=StorageMemory(
            storage=_Page(user.id),
            retriever=lambda limit: [
                Retriever(measure=WordCoverage(case_sensitive=False), limit=limit)
            ],
            conversion=str,
        ),
        before=materialize,
    )


async def clear_memory(user: User) -> bool:
    """Delete the user's memory.  Returns ``True`` if a row was removed."""
    user.require_person()

    async with session() as s:
        return (
            await s.scalar(
                sa.delete(Memory)
                .where(Memory.user_id == user.id)
                .returning(Memory.user_id)
            )
            is not None
        )


async def save_memory(user: User, content: str) -> None:
    """Replace the user's memory page with *content*, an empty one clearing it."""
    if not content.strip():
        _ = await clear_memory(user)
        return

    change = Update(key=user.id, value=content, reason="The user edited their memory")
    _ = await user_memory(user).write([change])


async def load_memory(user: User) -> str | None:
    """The user's memory page, ``None`` while they keep none."""
    return (await _Page(user.id).get_index()).get(user.id)
