"""Serve the agent's own tools over MCP, run the way the agent runs them.

`exar.mcp.server` serves the tools `agent_tools` builds for each request,
bound to the caller's :class:`UserDeps` in ``interactive`` mode with no
conversation, so there is no ``/tmp`` and a workspace write asks the user first.
That question is the write gate's :class:`ApprovalRequired`, asked over exar's
SEP-2322 round trip (`exar.mcp.Confirmations`) with the changeset it would make,
and the confirmed retry runs the call approved and bound to the digest of that
changeset, so the gate refuses it once the changes are different ones.
Plugin tools are served alike, so one whose effect is not ``read`` asks before
every call, as it does in a chat.

`exar.pydantic_ai.serve.mcp_tools` serves the tools, and each request lists and
calls what the caller's deps offer: the tools of the features built for them
that their ``prepare`` hooks and ``guards.HOST_GATE`` leave,
so a tool a hook withholds, such as ``apply_changes`` without a conversation,
is never served.
The output bound and the leaving out of the structured data are the server's
(``mcp/app.py``).
"""

from collections.abc import Awaitable, Callable, Mapping
from copy import replace
from typing import override

from exar.mcp import Confirmations, ToolFactory, describe_call
from exar.pydantic_ai.serve import mcp_tools
from exar.pydantic_ai.tools import run_context
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from mcp.types import InputRequiredResult
from pydantic import TypeAdapter
from pydantic_ai import RunContext
from pydantic_ai.toolsets import CombinedToolset

from ..agents import UserDeps
from ..agents.app import turn_usage_limits
from ..agents.approval import approval_metadata
from ..agents.capabilities import FEATURES, PLUGIN_FEATURE_IDS, Feature
from ..agents.guards import DIRECT_CALL
from ..audit import audit, audited
from ..auth import user_from_claims
from ..store import User
from ..tools.changes import ChangesetSummary

__all__ = [
    "SERVED_FEATURES",
    "Caller",
    "ToolConfirmations",
    "agent_tools",
    "token_user",
]

_FEATURES = frozenset({"explore", "write"})
"""The built-in features served, the ones that need neither a conversation nor a sandbox.

Every plugin feature is served beside them, since a plugin tool needs neither.
"""

SERVED_FEATURES: tuple[Feature, ...] = tuple(
    feature
    for feature in FEATURES
    if feature.id in _FEATURES or feature.id in PLUGIN_FEATURE_IDS
)
"""The features whose tools are served, the built-in ones of :data:`_FEATURES` and the plugins'."""

_MODE = "interactive"
"""The mode of every served call, in which a workspace write asks the user first."""

_SUMMARY = TypeAdapter(ChangesetSummary | None)

type Caller = Callable[[AccessToken | None], Awaitable[User]]
"""Who calls the served tools, resolved anew for every request from its access token."""


async def token_user(token: AccessToken | None) -> User:
    """Build the caller's :class:`User` from the MCP access token.

    The same construction the HTTP API uses, so an MCP client is granted
    exactly the groups and permissions its token grants there.
    """
    if token is None:
        raise RuntimeError("No authenticated user in MCP context")

    user = user_from_claims(token.claims)

    with audited("mcp", user.kind, "person"):
        user.require_person()

    return user


async def _context(caller: Caller, token: AccessToken | None) -> RunContext[UserDeps]:
    deps = await UserDeps(
        user=await caller(token), mode=_MODE, surface="mcp"
    ).with_roots()

    return run_context(deps, usage_limits=turn_usage_limits)


async def _question(
    name: str, arguments: Mapping[str, object], metadata: Mapping[str, object] | None, /
) -> str:
    summary = _SUMMARY.validate_python(metadata)

    if summary is None:
        return await describe_call(name, arguments, metadata)

    diffs = (f"{c.path}\n{c.diff}" for c in (*summary.creates, *summary.updates))

    # The confirmation is bound to this text, so to the fingerprint of the approval the retry carries.
    return "\n\n".join(
        (
            "Allow these changes?",
            "\n".join(summary.lines()),
            f"Fingerprint: {summary.fingerprint}",
            *diffs,
        )
    )


class ToolConfirmations(Confirmations):
    """Record the client's answer once exar has checked and consumed it."""

    @override
    async def __call__(
        self, name: str, arguments: Mapping[str, object], description: str, /
    ) -> InputRequiredResult | None:
        """Ask the person at the client and audit only a settled response."""
        try:
            question = await super().__call__(name, arguments, description)
        except ToolError:
            audit(
                "approval", "deny", surface="mcp", principal="person", operation="tool"
            )
            raise

        if question is None:
            audit(
                "approval", "allow", surface="mcp", principal="person", operation="tool"
            )

        return question


def agent_tools(caller: Caller, confirm: ToolConfirmations) -> ToolFactory:
    """The tools of :data:`SERVED_FEATURES` served to each request, every one called as the *caller* its access token names.

    A write the gate asks about asks the user through *confirm*, which describes it by its changes
    and binds the confirmed retry to them.
    """

    def toolset(ctx: RunContext[UserDeps]) -> CombinedToolset[UserDeps]:
        return CombinedToolset(
            [feature.tools.build(ctx) for feature in SERVED_FEATURES]
        )

    return mcp_tools(
        toolset,
        # Resolved once per request off the event loop, as a turn's are, rather than by every read tool.
        lambda token: _context(caller, token),
        confirmations=replace(confirm, describe=_question, carry=approval_metadata),
        config=lambda deps: deps.run_config,
        capability=DIRECT_CALL,
    )
