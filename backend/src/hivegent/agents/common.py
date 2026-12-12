"""Shared helpers for the agents package."""

import math
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from functools import cache
from typing import Literal, LiteralString, Self, TypedDict, override

import anyio
import anyio.to_thread
from exar.agents import RunConfig
from exar.helpers import get_name
from exar.memory.mounts import Mount
from exar.pydantic_ai import ToolOptions, definition_action, run_context, toolset
from exar.tools.web import WebSession
from exar.typing import Decision, Effect, JsonEntry, Policy, Tool
from pydantic_ai import FunctionToolset, RunContext
from pydantic_ai.capabilities import AbstractCapability, WrapModelRequestHandler
from pydantic_ai.messages import ModelResponse
from pydantic_ai.models import Model, ModelRequestContext
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets import DynamicToolset

from ..aio import both
from ..audit import ToolSurface, audit
from ..auth import PROBE
from ..config import model_settings, settings
from ..db.conversations import OwnedConversation
from ..llm_config import LlmConfig, turn_llm
from ..prompts import format_document_scope
from ..reach import Reach
from ..shared.l10n import DEFAULT_LANGUAGE, Language
from ..skills import skill_search_paths
from ..store import User, WorkspaceScope
from ..tmp import tmp_dir, tmp_root
from ..tools.base import (
    CommitPolicy,
    SearchPath,
    mounts_of,
    query_hint,
    resolve_accessible_file,
)
from ..types import WRITABLE_MODES, DocumentFilter, Mode
from ..workspace.operations import Root
from .policy import (
    HOST_FLAGS,
    ToolFlags,
    host_policy,
    model_decision,
    root_asks,
    writable,
)

__all__ = [
    "ASK_USER_TOOL",
    "SELF_BOUNDED",
    "WINDOW_MAX_CHARS",
    "AgentTools",
    "CompletionRefused",
    "Completions",
    "Hooked",
    "PrefixRunKwargs",
    "RunPrefix",
    "ToolFactory",
    "UserDeps",
    "probe_context",
    "static_tools",
]

ASK_USER_TOOL = "ask_user"
"""The tool through which the model asks the user, whose answers are the user's own."""

WINDOW_MAX_CHARS = model_settings.llm.tool_output_max_chars * 9 // 10
"""The window ``read_document`` and ``web_fetch`` show of a text, which a call reads on from by offset.

A whole window has to show rather than spill.  It is measured as rendered,
numbered and clipped, so the tenth of the output bound left over only holds
the headers and hints of the reads one call batches.
"""

_PARENT_RESERVE = 1
"""Requests a turn's completions leave for the parent, which owes the model the program's result."""


class CompletionRefused(Exception):
    """A completion the turn cannot afford, which its caller may catch and finish without."""


@dataclass(slots=True)
class Completions(AbstractCapability[None]):
    """A turn's ``complete`` calls, shared by its programs and subagents.

    :meth:`slot` counts a call against ``max_calls`` before its first await,
    so ``asyncio.gather`` cannot pass it, and then waits at the ``gate`` on the
    calls in flight.  As a capability of each call's run, it also holds a
    request slot through every model request, retries included: pydantic-ai
    checks the request limit before a request and counts it after, so
    concurrent calls on the turn's usage would each pass the check.  Subagents
    are no such calls, so a subagent that meets the limit still ends the turn.
    """

    max_calls: int = field(
        default_factory=lambda: settings.sandbox.completion_max_calls
    )
    gate: anyio.Semaphore = field(
        default_factory=lambda: anyio.Semaphore(settings.sandbox.completion_concurrency)
    )
    calls: int = 0
    pending: int = 0

    @asynccontextmanager
    async def slot(self) -> AsyncGenerator[None]:
        """Count one call and hold a slot in flight for it.

        Raises:
            CompletionRefused: When the turn has used every call.
        """
        if self.calls >= self.max_calls:
            raise CompletionRefused(
                f"complete, judge, and decide may be called {self.max_calls} times per turn "
                "together and this turn has used them all. Finish without them."
            )

        self.calls += 1

        async with self.gate:
            yield

    @override
    async def wrap_model_request(
        self,
        ctx: RunContext[None],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        """Hold a request slot through one request, refusing one the parent's reserve needs."""
        limit = ctx.usage_limits.request_limit if ctx.usage_limits else None

        if (
            limit is not None
            and ctx.usage.requests + self.pending + 1 + _PARENT_RESERVE > limit
        ):
            raise CompletionRefused(
                "No request is left for another completion once the parent keeps "
                "one for its response. Finish with the results already obtained."
            )

        self.pending += 1

        # Released right before pydantic-ai counts the request, with no await between.
        try:
            return await handler(request_context)
        finally:
            self.pending -= 1


@dataclass(slots=True, frozen=True)
class UserDeps:
    """Dependencies for user-specific agent operations.

    Every store the run reaches is derived from :attr:`user`, never passed in,
    so a run holds exactly the workspaces the token grants and writes only the
    ones it may write.
    """

    user: User
    mode: Mode
    # The conversation the run belongs to, whose folder `/tmp` names, owned by
    # `user`.  A subagent shares its parent's, and a caller without one (MCP,
    # the admin tool console) has no `/tmp`, so no root claims a path into it.
    conversation: OwnedConversation | None = None
    # The run's interface language, which selects the language of its
    # instructions and injected notes, while tool schemas and results stay
    # English.  The default serves runs without a user interface (MCP).
    language: Language = DEFAULT_LANGUAGE
    # What the conversation hides of each scope's workspace, none of the rest.
    document_filters: Mapping[WorkspaceScope, DocumentFilter] = field(
        default_factory=dict
    )
    # Canonical paths the user pointed the conversation at.  Advisory: they are
    # named to the model and restrict no tool, so they never reach a filter.
    relevant_documents: frozenset[str] = frozenset()
    # The user's own instructions, which the run follows at their authority.
    instructions: str = ""
    # The chat model the request named, which subagents reuse.  None where no
    # request named one, as on MCP, which then runs on the default.
    llm: LlmConfig | None = None
    # The turn's `complete` calls, shared with its subagents, which `replace`
    # the deps and keep this object.
    completions: Completions = field(default_factory=Completions)
    # The URLs `web_fetch` may open, seeded from the history by the chat path,
    # and the pages it downloaded this turn, which it reads on from, shared
    # with subagents.
    web: WebSession = field(default_factory=WebSession)
    # The roots of :meth:`search_paths` and the skills of :meth:`program_paths` once
    # :meth:`with_roots` resolved them for the run, which listing the folders
    # would otherwise repeat.
    roots: tuple[SearchPath, ...] | None = field(default=None, compare=False)
    skill_roots: tuple[SearchPath, ...] | None = field(default=None, compare=False)
    # The date this turn reports, shared with subagents.
    today: date = field(default_factory=lambda: datetime.now(UTC).date())
    surface: ToolSurface = "agent"

    def __post_init__(self) -> None:
        if self.conversation is not None and self.conversation.owner != self.user.id:
            raise ValueError("a run's conversation must belong to its user")

        if self.user.is_service and self.mode != "read":
            raise ValueError("a service principal only ever reads")

    @property
    def can_write(self) -> bool:
        """Whether this run may mutate workspace content."""
        return self.mode in WRITABLE_MODES

    @property
    def vision(self) -> bool:
        """Whether the selected model sees images, assumed when none is configured."""
        llm = turn_llm(self.llm)

        return llm is None or llm.vision

    def asks(self, policy: CommitPolicy) -> bool:
        """Whether a change to a root of *policy* waits for the user in this run."""
        return root_asks(policy, self.mode)

    @property
    def tmp(self) -> Root | None:
        """The conversation's ``/tmp``, ``None`` for a caller without one."""
        if self.conversation is None:
            return None

        return tmp_root(tmp_dir(settings.data_dir, self.conversation))

    @property
    def conversation_id(self) -> str | None:
        """pydantic-ai's ``conversation_id`` of a run over these deps, the id of its conversation.

        Passed by every run that starts a turn or compacts it, so its messages,
        its spans' ``gen_ai.conversation.id``, and its subagents' tasks name the
        conversation rather than one pydantic-ai made up or a fork's history carries.
        """
        return None if self.conversation is None else str(self.conversation.id)

    @property
    def withheld_tools(self) -> frozenset[str]:
        """The tools this run may not call, the operator's ``tools.disabled``."""
        return frozenset(settings.tools.disabled)

    @property
    def policy(self) -> Policy:
        """The host policy of this run, which every surface asks what a tool may do.

        The mode's, narrowed by the withheld names and the people-only tools of
        a service principal.
        """
        return host_policy(
            self.mode, withheld=self.withheld_tools, service=self.user.is_service
        )

    def audit(
        self,
        event: Literal["authorization", "approval"],
        decision: Decision,
        *,
        operation: LiteralString,
        effect: Effect | None = None,
        tool_call_id: str | None = None,
    ) -> None:
        """Log a decision of this run with its surface, principal, and mode, see :func:`audit`."""
        audit(
            event,
            decision,
            surface=self.surface,
            principal=self.user.kind,
            operation=operation,
            effect=effect,
            mode=self.mode,
            tool_call_id=tool_call_id,
        )

    def lists_any(self, tools: Iterable[ToolDefinition]) -> bool:
        """Whether the model can use any tool of a feature or subagent."""
        policy = self.policy
        vision = self.vision

        return any(
            model_decision(policy, definition_action(tool), vision=vision) != "deny"
            for tool in tools
        )

    @property
    def run_config(self) -> RunConfig:
        """The config of the exar runs over these deps, whose policy is :attr:`policy`."""
        return RunConfig(policy=self.policy)

    async def with_roots(self) -> Self:
        """These deps with the roots of :meth:`search_paths` and :meth:`program_paths` resolved, off the event loop since it lists directories."""
        roots, skill_roots = await both(
            anyio.to_thread.run_sync(self._resolve_roots),
            anyio.to_thread.run_sync(skill_search_paths, self.user),
        )

        return replace(self, roots=roots, skill_roots=skill_roots)

    def search_paths(self) -> tuple[SearchPath, ...]:
        """Every root a document tool reads, filters applied: the workspaces and ``/tmp``, never a skill."""
        return self.roots if self.roots is not None else self._resolve_roots()

    def program_paths(self) -> tuple[SearchPath, ...]:
        """What a ``run_python`` program mounts: :meth:`search_paths` and every skill root, so a skill's script reads the files beside it."""
        skills = (
            self.skill_roots
            if self.skill_roots is not None
            else skill_search_paths(self.user)
        )

        return (*self.search_paths(), *skills)

    def _resolve_roots(self) -> tuple[SearchPath, ...]:
        roots = self.reach.search_paths()
        tmp = self.tmp

        return roots if tmp is None else (*roots, tmp.search_path)

    def mounts(self) -> tuple[Mount, ...]:
        """The mounts of :meth:`search_paths`, which the read tools of exar address, search, and read when called."""
        return mounts_of(self.search_paths())

    def writable_roots(self, *, workspace: bool = True) -> tuple[Root, ...]:
        """Every root a mutation may change, each committing by its own policy.

        The writable workspaces in a mode that may write them, unless
        *workspace* leaves them out, and ``/tmp``, which every mode may write
        since it is the conversation's own.  No skill is ever among them.
        """
        stores = [
            store
            for store in self.user.workspaces(writable=True)
            if workspace and writable(store.policy, self.mode)
        ]
        roots = [Root.of(store, self.reach.filter(store)) for store in stores]

        if (tmp := self.tmp) is not None:
            roots.append(tmp)

        return tuple(roots)

    @property
    def reach(self) -> Reach:
        """What this run reads, the user's workspaces with the conversation's filters."""
        return Reach(self.user, self.document_filters)

    def describe_document_scope(self) -> str:
        """Render the active document scope as prompt text (``''`` if none).

        Rendered in the run's :attr:`language`, since it is the instruction
        the run reads (``agents.context.DOCUMENT_SCOPE``).

        The hidden half is rendered back from the very :class:`DocumentFilter`
        objects the document tools enforce, so what the model is told cannot
        drift from what its tools return.  The relevant half enforces nothing
        and already arrives canonical, so it carries only what the selection
        cannot say for itself: a selected spreadsheet is named by the markdown
        it was projected to, so the block is the first and cheapest place the
        run can learn that the original is there to be queried instead.
        """
        hidden = frozenset(
            store.scope.render_filter_entry(entry.path, directory=entry.directory)
            for store in self.user.workspaces()
            if (document_filter := self.reach.filter(store)) is not None
            for entry in document_filter.excluded
        )
        paths = self.search_paths() if self.relevant_documents else ()
        resolved = (
            (file_path, resolve_accessible_file(paths, file_path))
            for file_path in self.relevant_documents
        )
        relevant = {
            file_path: query_hint(entry[0].mount, entry[1]) if entry else ""
            for file_path, entry in resolved
        }

        return format_document_scope(relevant, hidden, self.language)


class PrefixRunKwargs(TypedDict):
    """The ``Agent.run`` arguments that :meth:`RunPrefix.run_kwargs` composes."""

    deps: UserDeps
    conversation_id: str | None
    model: Model
    instructions: str | None


@dataclass(slots=True, frozen=True)
class RunPrefix:
    """The inputs that compose a run's prompt prefix.

    Kept together because compaction has to reproduce a chat turn's prefix
    exactly, down to the document scope ``deps`` renders into the
    instructions and the resolved ``llm`` it is sent under, or
    the provider's cached prefix is thrown away.
    Named for what it is rather than ``AgentRun``, which is a different thing
    in pydantic-ai.
    """

    deps: UserDeps
    capabilities: Sequence[AbstractCapability[UserDeps]]
    # ``None`` where the run states none of its own, as a subagent does: its
    # whole prompt comes from the capability it is composed from.
    instructions: str | None
    # Carried rather than left to the caller because the prefix and the model
    # go together: a different model has a different cache entirely.  The
    # resolved `model` rides along because building one reaches for the
    # lifespan's shared HTTP client, so it is composed once where that is live
    # rather than wherever a prefix happens to be used.
    llm: LlmConfig
    model: Model

    def run_kwargs(self) -> PrefixRunKwargs:
        """The arguments every run over this prefix passes to ``Agent.run``, so they cannot drift apart."""
        return {
            "deps": self.deps,
            "conversation_id": self.deps.conversation_id,
            "model": self.model,
            "instructions": self.instructions,
        }


SELF_BOUNDED = math.inf
"""The timeout of a tool that bounds itself, which ``None`` would leave to its toolset's."""


@dataclass(frozen=True, slots=True)
class Hooked:
    """A plain tool with pydantic-ai's per-call hooks, which :class:`AgentTools` installs.

    Args:
        func: The tool.
        options: Its hooks, such as an argument validator,
            which refuses what the tool would refuse or asks per call
            before the call is put in front of the user.
            :class:`AgentTools` adds the host's metadata.
    """

    func: Tool
    options: ToolOptions[UserDeps] = field(default_factory=ToolOptions[UserDeps])


type ToolFactory = Callable[[RunContext[UserDeps]], Sequence[Tool | Hooked]]
"""Builds the tools of a feature for one run, closing over the run's deps."""


def probe_context() -> RunContext[UserDeps]:
    """A run of a principal holding no grant in ``write`` mode, which every factory builds its whole list for.

    What a feature offers is read off the tools it builds for this run, since
    their names, schemas, and effects do not depend on whose run it is.
    """
    return run_context(UserDeps(user=PROBE, mode="write"))


@dataclass(frozen=True, slots=True, kw_only=True)
class AgentTools:
    """The tools of a feature, plain functions built per run and served with their effects as metadata.

    Args:
        factory: Builds the tools of one run.
        gateway: Whether every write of the tools lands through the changeset gateway.
        people_only: Whether the tools act on one person's own data, which a
            service principal is never offered.
        seeing: The names of the tools whose result is only of use to a model that sees images.
        timeout: The bound of each call, which pydantic-ai applies only to the
            tools an agent registers itself unless a toolset states it.  A tool
            that bounds itself declares :data:`SELF_BOUNDED`.
    """

    factory: ToolFactory
    gateway: bool = False
    people_only: bool = False
    seeing: frozenset[str] = frozenset()
    timeout: float | None = field(
        default_factory=lambda: model_settings.llm.tool_timeout_seconds
    )

    def build(self, ctx: RunContext[UserDeps], /) -> FunctionToolset[UserDeps]:
        """The toolset of the tools of the run *ctx*, which every caller builds them by.

        Built by `exar.pydantic_ai.toolset`, with the effect of each tool as
        its metadata, which ``guards.HOST_GATE`` decides on.  The hooks of
        :class:`Hooked` and the :class:`~hivegent.agents.policy.ToolFlags` of
        each tool are its options, and a `exar.errors.Retry` of a validator
        becomes a ``ModelRetry`` like one of its tool.
        """
        items = [
            item if isinstance(item, Hooked) else Hooked(func=item)
            for item in self.factory(ctx)
        ]
        options = {
            get_name(item.func): replace(
                item.options,
                metadata={
                    **item.options.metadata,
                    **self.metadata(get_name(item.func)),
                },
            )
            for item in items
        }

        return toolset(
            (item.func for item in items), options=options, timeout=self.timeout
        )

    def metadata(self, name: str) -> dict[str, JsonEntry]:
        """The host's metadata of the tool *name*, its :class:`~hivegent.agents.policy.ToolFlags`, which a policy decides on."""
        flags = ToolFlags(
            gateway=self.gateway,
            people_only=self.people_only,
            seeing=name in self.seeing,
        )

        return {HOST_FLAGS: asdict(flags)}

    def toolset(self) -> DynamicToolset[UserDeps]:
        """The toolset an agent composes, built once per run."""
        return DynamicToolset(self.build, per_run_step=False)


@cache
def static_tools(tools: AgentTools) -> tuple[ToolDefinition, ...]:
    """The definition of every tool of *tools*, as the probe run in ``write`` mode is offered them, for listing.

    Definitions only, so nothing built for the probe can ever be called.
    """
    built = tools.build(probe_context())

    return tuple(tool.tool_def for tool in built.tools.values())
