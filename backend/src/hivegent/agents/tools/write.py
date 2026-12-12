"""Write-oriented agent tool registrations.

Also the one place the changes a ``run_python`` program makes are wired,
which ``apply_changes`` applies whole once they are staged.
Each call checks its own authorization before applying a change.

Every write resolves against :meth:`~hivegent.agents.common.UserDeps.writable_roots`
and commits as one changeset through the one gateway, all of it or nothing,
whose roots are the ones each search path carries, the conversation's ``/tmp``
a folder written directly, and whose filters are theirs.  Whether to ask is
decided per item by the policy of the root it routes to
(:func:`~hivegent.agents.policy.root_asks`): a :class:`Direct` folder
(``/tmp``) is the run's own working state and asks nothing in any mode, a
:class:`ModeGated` workspace is put in front of the user first in
``interactive`` and lands at once in ``write``, and a :class:`Reviewed` root
always asks.  A mode that may not write leaves the
workspaces out of the writable roots, so they are refused like any path the run
cannot reach.  Before asking, the call plans the
very changeset the tool would commit, its ``/tmp`` half included, so the user
is never asked to approve a batch the gateway would refuse, and the approval
shows the planner's summary of the workspace half.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import compress

from exar.errors import Retry
from exar.memory.mounts import strip
from exar.pydantic_ai import ToolOptions
from exar.typing import Decision, Tool
from pydantic_ai import DeferredToolRequests, RunContext
from pydantic_ai.exceptions import ApprovalRequired
from pydantic_ai.tools import ToolDefinition

from ... import staging, workspace
from ...db.conversations import OwnedConversation
from ...tmp import TMP_PREFIX
from ...tools.base import (
    Direct,
    SearchPath,
)
from ...tools.changes import Changeset, WriteApproval
from ...tools.changeset import (
    AppliedChanges,
    ChangesetOutcome,
    CommitChanges,
    PendingChanges,
    apply_changes,
)
from ...tools.mutations import (
    delete_documents,
    edit_document,
    move_documents,
    mutation_errors,
    write_document,
)
from ...tools.python import is_python_script
from ...workspace.operations import Root
from ..approval import approved_changes, ask
from ..common import AgentTools, Hooked, UserDeps

__all__ = [
    "ProgramWrites",
    "program_writes",
    "retain_awaited_changes",
    "write_tools",
    "write_toolset",
]

APPLY_CHANGES = "apply_changes"
"""The tool that applies a program's staged changes."""

_RERUN = "Run the program again to stage a fresh changeset."


def _search_paths(roots: Sequence[Root]) -> tuple[SearchPath, ...]:
    """What the path tools of *roots* resolve against."""
    return tuple(root.search_path for root in roots)


def _gateway(deps: UserDeps, roots: tuple[Root, ...]) -> workspace.Gateway:
    return workspace.Gateway(
        roots, asks=deps.asks, principal=deps.user.kind, surface=deps.surface
    )


async def _authorize(
    ctx: RunContext[UserDeps], gateway: workspace.Gateway, changeset: Changeset[str]
) -> WriteApproval | None:
    """Return this call's approval or ask the user to review its plan."""

    def review(decision: Decision) -> None:
        ctx.deps.audit(
            "approval",
            decision,
            operation="review",
            effect="write",
            tool_call_id=ctx.tool_call_id,
        )

    if ctx.tool_call_approved:
        if (approval := approved_changes(ctx)) is None:
            review("deny")
            raise Retry("This call needs a fresh review of its changes. Ask again.")

        return approval

    if any(map(gateway.asks, gateway.policies(changeset))):
        summary = await gateway.plan(changeset)
        review("ask")
        ask(summary)

    return None


def _run_python_pointer(target: str) -> str:
    """Point a stored program at the tool that runs it.

    A ``/tmp`` ``.py`` is written in order to be run, and the mutation that
    stored or repaired it is the one moment its canonical path is in hand, so
    the pointer rides the receipt rather than waiting for the instructions to
    be recalled a turn later: what it saves is the run that pastes the program
    straight back in as inline ``code``.
    """
    if strip(TMP_PREFIX, target) is None or not is_python_script(target):
        return ""

    return f"Run it with run_python's `script_path='{target}'`."


def _program_roots(deps: UserDeps) -> tuple[Root, ...]:
    """The roots a ``run_python`` program may change.

    The workspaces only where the operator does not withhold ``apply_changes``:
    that tool is the switch for a program's workspace
    changes, so withholding it must not leave write mode's direct path open as
    a side door.  A run without a conversation has nowhere to stage them.
    """
    staging_allowed = (
        APPLY_CHANGES not in deps.withheld_tools and deps.conversation is not None
    )

    return deps.writable_roots(workspace=staging_allowed)


def _conversation(deps: UserDeps) -> OwnedConversation:
    """The conversation a program's changes are staged in.

    Only a run with one is offered ``apply_changes`` or a writable workspace
    mount, so its absence here is a bug rather than a refusal to explain.
    """
    if deps.conversation is None:
        raise RuntimeError("staging needs the run's conversation")

    return deps.conversation


def _program_commit(deps: UserDeps, gateway: workspace.Gateway) -> CommitChanges:
    """Build what lands a ``run_python`` program's changes through *gateway*.

    Each item asks or not by the policy of the root it routes to.  Where none
    asks every item is applied at once, and the reports beyond ``/tmp`` are returned.
    Otherwise the whole changeset, its ``/tmp`` half included, is planned, so a
    program whose changes the gateway would refuse is told so at once, and
    stored for ``apply_changes`` to put in front of the user and commit after approval.
    """

    async def commit(changeset: Changeset[str]) -> ChangesetOutcome | None:
        with mutation_errors(Retry):
            policies = gateway.policies(changeset)
            persistent = tuple(not isinstance(policy, Direct) for policy in policies)

            if any(map(gateway.asks, policies)):
                summary = await gateway.plan(changeset)
                changeset_id = await staging.stage(_conversation(deps), changeset)

                return PendingChanges(changeset_id, summary, persistent.count(False))

            applied = await gateway.apply(changeset)

        return (
            AppliedChanges(tuple(compress(applied.reports, persistent)))
            if any(persistent)
            else None
        )

    return commit


@dataclass(frozen=True, slots=True)
class ProgramWrites:
    """What a ``run_python`` program may change, and what lands its changes."""

    paths: tuple[SearchPath, ...]
    commit: CommitChanges


def program_writes(deps: UserDeps) -> ProgramWrites:
    """The roots a ``run_python`` program of *deps* may change, and their commit."""
    roots = _program_roots(deps)

    return ProgramWrites(
        _search_paths(roots), _program_commit(deps, _gateway(deps, roots))
    )


async def _load_staged(deps: UserDeps, changeset_id: str) -> Changeset[str]:
    staged = await staging.load_staged(_conversation(deps), changeset_id)

    if staged is None:
        raise Retry(
            f"No staged changeset '{changeset_id}': it was applied already, "
            f"expired, or never existed. {_RERUN}"
        )

    return staged


def _apply_changes(gateway: workspace.Gateway) -> Tool:
    async def apply(ctx: RunContext[UserDeps], changeset_id: str) -> tuple[str, ...]:
        staged = await _load_staged(ctx.deps, changeset_id)
        waiting = False

        try:
            with mutation_errors(Retry, _RERUN):
                approval = await _authorize(ctx, gateway, staged)
                applied = await gateway.apply(
                    staged, approval, tool_call_id=ctx.tool_call_id
                )
        except ApprovalRequired:
            waiting = True
            raise
        finally:
            if not waiting:
                await staging.discard_staged(_conversation(ctx.deps), changeset_id)

        return applied.reports

    return apply_changes(apply=apply)


async def retain_awaited_changes(
    conversation: OwnedConversation,
    deferred: DeferredToolRequests | None,
    since: float,
) -> None:
    """Keep only the changesets *conversation* staged since *since* or that a pending ``apply_changes`` call names.

    *since* is the epoch time the saved turn started at and *deferred* are
    the calls its history awaits, so an older changeset none of them names
    was applied, denied, or abandoned, and can never apply.
    """
    approvals = () if deferred is None else deferred.approvals
    await staging.retain_staged(
        conversation,
        {
            changeset_id
            for part in approvals
            if part.tool_name == APPLY_CHANGES
            and isinstance(changeset_id := part.args_as_dict().get("changeset_id"), str)
        },
        since,
    )


def _offer_apply_changes(
    ctx: RunContext[UserDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    # Only a mode that may write the workspaces stages a program's changes
    # there, and only in a conversation, whose changes they are.
    return (
        tool_def if ctx.deps.can_write and ctx.deps.conversation is not None else None
    )


def write_tools(ctx: RunContext[UserDeps]) -> list[Tool | Hooked]:
    """The tools that change files through the gateway, for one run.

    Each one authorizes the changeset it will commit, and ``apply_changes`` is offered only where a program's
    changes can be staged.
    """
    deps = ctx.deps
    roots = deps.writable_roots()
    paths = _search_paths(roots)
    gateway = _gateway(deps, roots)

    async def commit(call: RunContext[UserDeps], changeset: Changeset[str]) -> str:
        approval = await _authorize(call, gateway, changeset)

        return await gateway.commit(changeset, approval, tool_call_id=call.tool_call_id)

    return [
        edit_document(paths, hint=_run_python_pointer, commit=commit),
        write_document(paths, hint=_run_python_pointer, commit=commit),
        move_documents(paths, commit=commit),
        delete_documents(paths, commit=commit),
        Hooked(_apply_changes(gateway), ToolOptions(prepare=_offer_apply_changes)),
    ]


write_toolset = AgentTools(factory=write_tools, gateway=True)
"""The write tools, every write landing through the changeset gateway."""
