"""The gateway bound to the roots a caller may change."""

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from ...db import confirmations
from ...tools.base import CommitPolicy
from ...tools.changes import ChangeRefused, Changeset, ChangesetSummary, WriteApproval
from ..operations import Root, policy_of, route
from .apply import AppliedChangeset, RowChange, apply_changeset
from .resolve import plan_changeset

__all__ = [
    "Gateway",
]


@dataclass(slots=True, frozen=True)
class Gateway:
    """The gateway bound to the roots a caller may change, each with what it may see of it.

    The one place a surface's canonical paths meet the gateway, so the agent,
    the MCP surface, and the host saving a tool result supply only their roots.

    Attributes:
        roots: The roots a canonical path may route to.
        host: Whether the host commits, see :func:`apply_changeset`.
    """

    roots: tuple[Root, ...]
    host: bool = False

    def policies(self, changeset: Changeset[str]) -> tuple[CommitPolicy, ...]:
        """The policy deciding the approval of each item of *changeset*, see :func:`policy_of`.

        Raises:
            ValueError: When a path names none of :attr:`roots`.
        """
        return tuple(map(policy_of, route(changeset, self.roots).operations))

    async def plan(self, changeset: Changeset[str]) -> ChangesetSummary:
        """Route and summarize *changeset*, see :func:`plan_changeset`.

        Raises:
            ValueError: When a path names none of :attr:`roots`.
            ChangeRefused: When the gateway refuses the changeset.
        """
        return await plan_changeset(route(changeset, self.roots), host=self.host)

    async def apply(
        self, changeset: Changeset[str], approval: WriteApproval | None = None
    ) -> AppliedChangeset:
        """Apply *changeset*, consuming its review in the same commit when it has one.

        Raises:
            ValueError: When a path names none of :attr:`roots`.
            ChangeRefused: When the gateway refuses the changeset.
        """
        routed = route(changeset, self.roots)
        record: RowChange | None = None

        if approval is not None:

            async def consume(s: AsyncSession) -> None:
                if not await confirmations.spend(
                    f"workspace:{approval.nonce}", approval.expires_at, s=s
                ):
                    raise ChangeRefused(
                        409, "This approval has expired or was already used."
                    )

            record = consume

        return await apply_changeset(
            routed.operations,
            revision=routed.revision,
            host=self.host,
            record=record,
            fingerprint=None if approval is None else approval.fingerprint,
        )

    async def commit(
        self, changeset: Changeset[str], approval: WriteApproval | None = None
    ) -> str:
        """Apply *changeset* as :meth:`apply` does, its reports joined into one receipt."""
        return "\n".join((await self.apply(changeset, approval)).reports)
