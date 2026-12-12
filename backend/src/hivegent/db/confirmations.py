"""Single-use confirmations for MCP requests and workspace approvals."""

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .engine import session
from .models import McpConfirmation

__all__ = ["PostgresNonces", "spend"]


async def spend(nonce: str, expiry: int, *, s: AsyncSession) -> bool:
    """Spend an unexpired nonce in the caller's transaction."""
    expires_at = datetime.fromtimestamp(expiry, UTC)

    if expires_at <= datetime.now(UTC):
        return False

    await s.execute(
        sa.delete(McpConfirmation).where(McpConfirmation.expires_at <= sa.func.now())
    )
    spent = await s.execute(
        pg_insert(McpConfirmation)
        .values(nonce=nonce, expires_at=expires_at)
        .on_conflict_do_nothing()
        .returning(McpConfirmation.nonce)
    )

    return spent.scalar_one_or_none() is not None


class PostgresNonces:
    """Spends each confirmation's nonce once in PostgreSQL, across restarts."""

    async def spend(self, nonce: str, expiry: int, /) -> bool:
        """Mark *nonce* spent until *expiry*, whether it was unspent, sweeping the expired ones.

        ``INSERT ... ON CONFLICT DO NOTHING`` makes the spend atomic, so of two
        concurrent retries with the same answer exactly one runs its call.
        """
        async with session() as s:
            return await spend(nonce, expiry, s=s)
