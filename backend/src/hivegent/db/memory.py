"""One Markdown page per person, keyed by their user id."""

from types import EllipsisType

import sqlalchemy as sa
from exar.errors import Conflict

from ..store import User
from .engine import session
from .models import Memory
from .users import ensure_user

__all__ = ["clear_memory", "load_memory", "memory_fits", "save_memory", "update_memory"]


def memory_fits(content: str, previous: str, max_chars: int) -> bool:
    """Whether *content* may replace *previous*, which an oversized page may while it shrinks."""
    return len(content) <= max_chars or len(content) < len(previous)


async def load_memory(user: User) -> str | None:
    """Return the person's page, or None if they have none."""
    user.require_person()

    async with session() as s:
        return await s.scalar(
            sa.select(Memory.content).where(Memory.user_id == user.id)
        )


async def _write_page(
    user: User,
    content: str,
    *,
    expected: str | None | EllipsisType = ...,
    max_chars: int | None = None,
) -> bool:
    user.require_person()

    async with session() as s:
        # Serialize first writes too, when there is no page to lock yet.
        await s.execute(
            sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(user.id)))
        )
        row = await s.get(Memory, user.id, with_for_update=True)
        previous = None if row is None else row.content

        if expected is not ... and expected != previous:
            raise Conflict("The memory page changed since it was read")

        if max_chars is not None and not memory_fits(
            content, previous or "", max_chars
        ):
            return False

        if row is None:
            await ensure_user(s, user.id)
            s.add(Memory(user_id=user.id, content=content))
        else:
            row.content = content

    return True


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


async def save_memory(user: User, content: str, max_chars: int) -> bool:
    """Replace or clear the page, returning False if it exceeds the limit without shrinking."""
    if not content.strip():
        _ = await clear_memory(user)
        return True

    return await _write_page(user, content, max_chars=max_chars)


async def update_memory(user: User, content: str, expected: str | None) -> None:
    """Write the page if it still matches the one read, using None for a missing page.

    Raises:
        exar.errors.Conflict: If the page changed.
    """
    _ = await _write_page(user, content, expected=expected)
