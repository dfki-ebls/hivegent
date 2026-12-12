"""Small helpers shared across repositories.

Strictly cross-cutting utilities only. Anything that touches a single
identity table lives in that table's own module (:mod:`.users`,
:mod:`.groups`, …).
"""

from typing import Any

from sqlalchemy import ColumnElement, CursorResult, Result
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Base, Document

__all__ = [
    "affected_rows",
    "ensure_row",
    "stem_subtree_filter",
]


def affected_rows(result: Result[Any]) -> int:
    """The number of rows a DML statement matched, ``0`` for a result that is no cursor's."""
    return result.rowcount if isinstance(result, CursorResult) else 0


async def ensure_row(s: AsyncSession, model: type[Base], /, **values: Any) -> None:
    """Idempotently insert an identity row, ignoring an existing primary key.

    Concurrency-safe ``INSERT ... ON CONFLICT DO NOTHING`` for rows that
    are materialised lazily on first reference: two requests racing to
    create the same row in separate transactions cannot trip the primary
    key and roll back the surrounding insert that triggered it.
    """
    await s.execute(pg_insert(model).values(**values).on_conflict_do_nothing())


def stem_subtree_filter(prefix: str) -> ColumnElement[bool]:
    """WHERE matching stems strictly below *prefix* (``prefix/...``).

    Deliberately excludes ``stem_path == prefix`` itself: a stem equal to a
    directory path is the same-named *sibling document* (``notes.md`` next to
    ``notes/``), which must not be swept along when the directory moves or is
    deleted.  LIKE wildcards in the prefix are escaped so a stem containing
    ``%`` or ``_`` cannot widen the match.
    """
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return Document.stem_path.like(escaped + "/%", escape="\\")
