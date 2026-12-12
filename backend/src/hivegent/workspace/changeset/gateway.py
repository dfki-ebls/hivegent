"""The gateway bound to the roots a caller may change."""

from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from typing import Self

from exar.typing import Decision
from sqlalchemy.ext.asyncio import AsyncSession

from ...audit import AuditPrincipal, AuditSurface, audit
from ...db import confirmations
from ...store import AccessDenied
from ...tools.base import CommitPolicy, Reviewed
from ...tools.changes import (
    CaseRevision,
    ChangeRefused,
    Changeset,
    ChangesetSummary,
    WriteApproval,
)
from ..operations import Item, Location, Root, locations, policy_of, route
from .apply import AppliedChangeset, ApprovalRefused, Wipe, apply_changeset
from .resolve import plan_changeset

__all__ = ["Gateway"]


def _reviewed(policy: CommitPolicy) -> bool:
    return isinstance(policy, Reviewed)


async def _consume(approval: WriteApproval, s: AsyncSession) -> None:
    if not await confirmations.spend(
        f"workspace:{approval.nonce}", approval.expires_at, s=s
    ):
        raise ApprovalRefused(409, "This approval has expired or was already used.")


@dataclass(slots=True, frozen=True)
class Gateway:
    """The gateway bound to the roots a caller may change, each with what it may see of it.

    The one place a surface's canonical paths meet the gateway, so the agent,
    the MCP surface, and the host saving a tool result supply only their roots.

    Attributes:
        roots: The roots a canonical path may route to. Only a direct request
            with already granted locations leaves these unset.
        host: Whether the host commits, see :func:`apply_changeset`.
        asks: Whether this run requires a review for a root policy.
        principal: The kind of caller recorded with the decision.
        surface: Where the request originated.
    """

    roots: tuple[Root, ...] | None = None
    host: bool = False
    asks: Callable[[CommitPolicy], bool] = _reviewed
    principal: AuditPrincipal = "person"
    surface: AuditSurface = "rest"

    @classmethod
    def for_host(cls, roots: tuple[Root, ...] | None = None) -> Self:
        """The gateway of a change the host makes on its own."""
        return cls(roots, host=True, principal="host", surface="host")

    def _route(self, changeset: Changeset[str]) -> Changeset[Location]:
        if self.roots is None:
            raise ValueError("Canonical paths need a gateway bound to roots.")

        return route(changeset, self.roots)

    def policies(self, changeset: Changeset[str]) -> tuple[CommitPolicy, ...]:
        """The policy deciding the approval of each item of *changeset*, see :func:`policy_of`.

        Raises:
            ValueError: When a path names none of :attr:`roots`.
        """
        return tuple(map(policy_of, self._route(changeset).operations))

    async def plan(self, changeset: Changeset[str]) -> ChangesetSummary:
        """Route and summarize *changeset*, see :func:`plan_changeset`.

        Raises:
            ValueError: When a path names none of :attr:`roots`.
            ChangeRefused: When the gateway refuses the changeset.
        """
        return await plan_changeset(self._route(changeset), host=self.host)

    def _log(
        self,
        decision: Decision,
        *,
        review: bool = False,
        tool_call_id: str | None = None,
    ) -> None:
        audit(
            "approval" if review else "authorization",
            decision,
            surface=self.surface,
            principal=self.principal,
            operation="commit",
            effect="write",
            tool_call_id=tool_call_id,
        )

    @contextmanager
    def _audited(self, tool_call_id: str | None = None) -> Generator[None]:
        try:
            yield
        except (AccessDenied, ChangeRefused) as exc:
            if (
                isinstance(exc, AccessDenied | ApprovalRefused)
                or exc.status_code == 403
            ):
                self._log(
                    "deny",
                    review=isinstance(exc, ApprovalRefused),
                    tool_call_id=tool_call_id,
                )

            raise

    def _require(
        self,
        roots: Iterable[Root],
        policies: Iterable[CommitPolicy],
        approval: WriteApproval | None = None,
    ) -> None:
        for root in roots:
            if root.store is not None:
                root.store.require_writable()

        if approval is None and any(map(self.asks, policies)):
            raise ApprovalRefused(403, "This change requires approval.")

    async def _commit(
        self,
        items: tuple[Item, ...],
        revision: CaseRevision[Location] | None = None,
        approval: WriteApproval | None = None,
        tool_call_id: str | None = None,
    ) -> AppliedChangeset:
        with self._audited(tool_call_id):
            roots = [location.root for location in locations(items)]

            if revision is not None:
                roots.append(revision.folder.root)

            self._require(roots, map(policy_of, items), approval)

            return await apply_changeset(
                items,
                revision=revision,
                host=self.host,
                record=None if approval is None else partial(_consume, approval),
                fingerprint=None if approval is None else approval.fingerprint,
                on_commit=lambda: self._log(
                    "allow", review=approval is not None, tool_call_id=tool_call_id
                ),
            )

    async def apply(
        self,
        changeset: Changeset[str],
        approval: WriteApproval | None = None,
        *,
        tool_call_id: str | None = None,
    ) -> AppliedChangeset:
        """Route and apply *changeset*, consuming its review in the same commit when it has one.

        Raises:
            AccessDenied: When a workspace is not granted for writing.
            ValueError: When a path names none of :attr:`roots`.
            ChangeRefused: When the change or its approval is invalid.
        """
        routed = self._route(changeset)

        return await self._commit(
            routed.operations, routed.revision, approval, tool_call_id
        )

    async def apply_items(self, items: tuple[Item, ...]) -> AppliedChangeset:
        """Apply the already granted *items* of a direct request, which no review precedes.

        Raises:
            AccessDenied: When a workspace is not granted for writing.
            ChangeRefused: When the change is invalid.
        """
        return await self._commit(items)

    async def wipe(self, wipe: Wipe) -> AppliedChangeset:
        """Clear the roots of *wipe*, see :class:`Wipe`.

        Raises:
            AccessDenied: When a workspace is not granted for writing.
            ChangeRefused: When a root asks for a review.
        """
        with self._audited():
            self._require(wipe.roots, (root.policy for root in wipe.roots))
            applied = await wipe.commit()

        self._log("allow")

        return applied

    async def commit(
        self,
        changeset: Changeset[str],
        approval: WriteApproval | None = None,
        *,
        tool_call_id: str | None = None,
    ) -> str:
        """Apply *changeset* as :meth:`apply` does, its reports joined into one receipt."""
        applied = await self.apply(changeset, approval, tool_call_id=tool_call_id)

        return "\n".join(applied.reports)
