"""The tool surface a sandboxed program is given.

The stub is the contract: it is what the model reads and what the type checker
enforces, so what it declares has to be the shape a program actually receives,
which is the serialised ``data`` channel and not the Python objects behind it.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Annotated

import anyio
import pytest
from exar.errors import Retry
from exar.helpers import gather
from exar.tools import effect, tool_action
from exar.typing import Tool, ToolResult
from pydantic import BaseModel, Field, JsonValue
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import UsageLimits
from pydantic_monty import AsyncMonty

from hivegent import llm
from hivegent.agents.capabilities import check_tool_settings
from hivegent.agents.common import Completions, UserDeps, static_tools
from hivegent.agents.policy import model_decision
from hivegent.agents.tools.explore import explore_toolset
from hivegent.agents.tools.python import (
    INJECTABLE_TOOL_NAMES,
    SANDBOX_FUNCTION_NAMES,
    sandbox_instructions,
    sandbox_surface,
)
from hivegent.store import User
from hivegent.tools.base import CallBudget
from hivegent.tools.monty import (
    HostCalls,
    MontySurface,
    monty_surface,
)
from hivegent.tools.python import PythonResult, run_python
from hivegent.tools.workspace_os import MOUNT_STUB
from tests.conftest import Configure
from tests.helpers import LIMITS, catalog, run_context

QueryArg = Annotated[str, Field(description="What to look for.")]
LimitArg = Annotated[int, Field(ge=1)]


class Hit(BaseModel):
    """A result record that reaches the sandbox as a plain dict."""

    filename: str
    score: float


@dataclass(slots=True, frozen=True)
class Nested:
    """A record another record holds, so declaration order is exercised."""

    label: str


@dataclass(slots=True, frozen=True)
class Wrapped:
    """A result whose fields are tuples, which serialise as lists."""

    rows: tuple[tuple[str, ...], ...]
    nested: tuple[Nested, ...]
    missing: str | None = None


@effect("read")
async def search(query: QueryArg, limit: LimitArg = 5) -> ToolResult[list[Hit]]:
    """Find matching records.

    A second paragraph the stub keeps for a tool the model may not call.
    """
    if not query:
        raise Retry("give me a query")

    hits = [Hit(filename="a.md", score=0.5)][:limit]

    return ToolResult(data=hits, text=f"{len(hits)} hits")


@effect("read")
async def wrap() -> ToolResult[Wrapped]:
    """Return a nested record."""
    return ToolResult(
        data=Wrapped(rows=(("a", "b"),), nested=(Nested("x"),)), text="wrapped"
    )


def _surface(*funcs: Tool) -> MontySurface:
    """The surface of *funcs*, none of which the model holds."""
    return monty_surface(funcs, frozenset())


@pytest.fixture()
def deps(data_dir: Path) -> UserDeps:
    """A run with one personal workspace and nothing withheld."""
    _ = data_dir

    return UserDeps(user=User("u"), mode="interactive")


type PythonFactory = Callable[..., Tool[ToolResult[PythonResult]]]
"""`run_python` with the pool and limits of the test bound."""


@pytest.fixture()
async def python() -> AsyncIterator[PythonFactory]:
    async with AsyncMonty(min_processes=1) as pool:
        yield partial(
            run_python,
            pool=lambda: pool,
            changeset_limits=LIMITS,
            folder_max_chars=LIMITS.max_chars,
        )


@dataclass(slots=True)
class LoopClock:
    """How far a test pushed the event loop's clock past the real one."""

    offset: float = 0.0


@pytest.fixture()
async def loop_clock(monkeypatch: pytest.MonkeyPatch) -> LoopClock:
    """The running loop's clock, which only the test advances, and so any deadline with it."""
    loop = asyncio.get_running_loop()
    clock = LoopClock()
    real = loop.time
    monkeypatch.setattr(loop, "time", lambda: real() + clock.offset)

    return clock


class TestStub:
    def test_declares_the_serialised_shape_and_the_whole_description(self) -> None:
        """A `sandbox_only` tool's guidance exists in the stub and nowhere else."""
        stubs = _surface(search, wrap).stubs

        # The model is a dict once it has crossed and arguments are keyword-only.
        assert "class Hit(TypedDict):" in stubs
        assert "    filename: str" in stubs
        assert "async def search(*, query: str, limit: int = 5) -> list[Hit]:" in stubs
        assert "Find matching records." in stubs
        assert "second paragraph" in stubs
        # A tuple is a list and a defaulted field is not required.
        assert "    rows: list[list[str]]" in stubs
        assert "    missing: NotRequired[str | None]" in stubs
        assert stubs.index("class Nested") < stubs.index("class Wrapped")

    def test_points_at_a_listed_tool_instead_of_repeating_it(self) -> None:
        """The model read a listed tool's documentation, so only its records stay."""
        declared = monty_surface([search], frozenset({"search"})).declarations

        assert (
            "async def search(*, query: str, limit: int = 5) -> list[Hit]:" in declared
        )
        assert "Your search tool" in declared
        assert "Find matching records." not in declared
        assert "What to look for." not in declared
        assert "class Hit(TypedDict):" in declared


def _bound(name: str) -> Callable[..., Awaitable[JsonValue]]:
    """The function *name* of the search surface, as one program is handed it."""
    return HostCalls(CallBudget(10)).bind(_surface(search))[name]


class TestHostFunction:
    async def test_returns_the_structured_data_rather_than_the_text(self) -> None:
        call = _bound("search")

        # Keyword-only, as the declaration promises, and plain dicts back.
        assert await call(query="invoices", limit=1) == [
            {"filename": "a.md", "score": 0.5}
        ]

    @pytest.mark.parametrize(
        ("arguments", "message"),
        [
            ({"query": ""}, "give me a query"),
            ({"query": "invoices", "limit": 0}, "greater than or equal to 1"),
        ],
        ids=["retry", "constraint"],
    )
    async def test_a_correctable_failure_crosses_as_an_ordinary_exception(
        self, arguments: dict[str, JsonValue], message: str
    ) -> None:
        with pytest.raises(ValueError, match=message):
            await _bound("search")(**arguments)


class TestInsideTheSandbox:
    """The surface as a program actually meets it."""

    async def test_a_program_awaits_the_call_and_works_on_the_whole_result(
        self, python: PythonFactory
    ) -> None:
        """The composition the surface exists for: call and work are one program.

        A tool call would have shown the model the budgeted rendering, which it
        would then have had to read back before it could compute anything.
        """
        result = await python(surface=_surface(search))(
            "hits = await search(query='inv')\n[h['filename'] for h in hits]",
        )

        assert result.data.result == "['a.md']"

    async def test_host_calls_are_capped_and_recorded(
        self, python: PythonFactory
    ) -> None:
        program = """
await search(query='a')
await search(query='b')
try:
    await search(query='c')
except RuntimeError as exc:
    refused = str(exc)
refused
"""
        result = await python(surface=_surface(search), max_host_calls=2)(
            program
        )

        assert "limit of 2 host function calls" in str(result.data.result)
        assert [call.arguments for call in result.data.calls] == [
            "query='a'",
            "query='b'",
        ]
        assert result.data.calls[0].result == "[{'filename': 'a.md', 'score': 0.5}]"

    async def test_a_call_past_the_time_limit_is_cut_off_for_the_program_to_finish(
        self, python: PythonFactory, loop_clock: LoopClock
    ) -> None:
        limit = 60.0

        @effect("read")
        async def hang() -> ToolResult[str]:
            """Never return, as a call that outlasts the program's time does."""
            loop_clock.offset = 2 * limit
            await anyio.sleep_forever()

            raise AssertionError("the deadline cuts this call off")

        program = """
results = []
try:
    await hang()
except TimeoutError as exc:
    results.append(str(exc))
try:
    await search(query='a')
except TimeoutError as exc:
    results.append(str(exc))
results
"""
        result = await python(surface=_surface(hang, search), max_wall_seconds=limit)(
            program
        )

        assert str(result.data.result).count("reached its time limit") == 2
        assert [call.arguments for call in result.data.calls] == [""]

    async def test_a_failure_lists_the_calls_that_finished(
        self, python: PythonFactory
    ) -> None:
        with pytest.raises(
            Retry, match=r"1 host call finished(.|\n)*search\(query='a'\) -> \["
        ):
            await python(surface=_surface(search))(
                "await search(query='a')\n1 / 0"
            )

    async def test_type_checking_rejects_a_misread_field_before_the_run(
        self, python: PythonFactory
    ) -> None:
        checked = python(surface=_surface(search), type_check=True)

        with pytest.raises(Retry, match="filenam"):
            await checked(
                "hits = await search(query='inv')\nhits[0]['filenam']"
            )


def test_the_injectable_set_is_taken_from_the_tools_the_model_holds() -> None:
    """A program is handed the explore tools it needs, built from the list that registers them."""
    assert INJECTABLE_TOOL_NAMES <= {td.name for td in static_tools(explore_toolset)}
    # Only a program is handed `complete`, `judge`, and `decide`, so `sandbox_only` cannot name them.
    assert SANDBOX_FUNCTION_NAMES - INJECTABLE_TOOL_NAMES == {
        "complete",
        "judge",
        "decide",
    }
    # The mount already is the read tools, so they are not handed over again.
    assert not INJECTABLE_TOOL_NAMES & {"grep", "read_document", "list_documents"}
    # A program looping over fetched links would carry data out by its URLs.
    assert not INJECTABLE_TOOL_NAMES & {"web_fetch", "web_search"}


class TestPlacement:
    """`sandbox_only` is the third answer to where a tool lives."""

    def test_a_sandbox_only_tool_keeps_its_function_and_loses_its_schema(
        self, deps: UserDeps, configure: Configure
    ) -> None:
        configure(tools={"sandbox_only": ["query_table"]})

        action = tool_action("query_table", "read")

        assert deps.policy(action) == "allow"
        assert model_decision(deps.policy, action, vision=deps.vision) == "deny"
        assert "query_table" in sandbox_surface(run_context(deps)).functions

    def test_a_disabled_tool_reaches_neither_surface(
        self, deps: UserDeps, configure: Configure
    ) -> None:
        """The operator's half holds on a deps that never carried it."""
        configure(tools={"disabled": ["query_table"]})
        withheld = sandbox_surface(run_context(deps))

        assert deps.policy(tool_action("query_table", "read")) == "deny"
        assert "query_table" not in withheld.functions
        assert "query_table" not in withheld.stubs
        assert "search" in withheld.functions

    def test_an_injected_tool_keeps_its_flags(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A program is handed a people-only tool only where the tool list would show it."""
        from hivegent.agents.tools import python

        monkeypatch.setattr(
            python, "explore_toolset", replace(explore_toolset, people_only=True)
        )
        person = UserDeps(User("u"), "read")
        service = UserDeps(User("u", kind="service"), "read")

        assert "search" in sandbox_surface(run_context(person)).functions
        assert "search" not in sandbox_surface(run_context(service)).functions

    def test_a_tool_the_sandbox_cannot_take_fails_the_boot(
        self, configure: Configure
    ) -> None:
        configure(tools={"sandbox_only": ["write_document"]})

        with pytest.raises(ValueError, match="the model and run_python share"):
            check_tool_settings()


def test_the_mount_declares_its_own_open_and_the_model_never_sees_it() -> None:
    """`open` is a checker problem, and it belongs to the mount that provides it.

    Without the declaration every program that reads a document is rejected
    before it runs, and in the prompt it would spend context telling the model
    what `open` is.
    """
    surface = _surface(search)

    assert "def open(" not in surface.stubs
    assert "def open(" not in surface.declarations
    assert "async def search(*, query: str" in surface.declarations
    assert "def open(" in MOUNT_STUB


def test_a_run_given_no_tool_opens_no_api_block(
    deps: UserDeps, configure: Configure
) -> None:
    """The prompt says nothing rather than declaring an empty surface."""
    assert _surface(search)

    configure(tools={"disabled": sorted(SANDBOX_FUNCTION_NAMES)})
    context = run_context(deps)

    assert not _surface()
    assert not sandbox_surface(context)
    assert sandbox_instructions(context) == ""


class Other:
    """A namespace for a record sharing its name with :class:`Wrapped`."""

    @dataclass(frozen=True, slots=True)
    class Wrapped:
        beta: int


def test_two_records_sharing_a_name_are_disambiguated() -> None:
    """A renderer keyed on the bare class name declares the second tool with the first one's fields."""

    @effect("read")
    async def clash() -> ToolResult[Other.Wrapped]:
        """Return the other record."""
        return ToolResult(data=Other.Wrapped(1), text="other")

    stubs = _surface(wrap, clash).stubs

    assert "class wrap_Wrapped(TypedDict):" in stubs
    assert "class clash_Wrapped(TypedDict):" in stubs
    assert "-> clash_Wrapped:" in stubs


@dataclass(slots=True)
class Chosen:
    """The model the next ``complete`` call is served by."""

    model: Model = field(default_factory=TestModel)


class TestDecisions:
    """The questions a program asks the decision model, offered only once one is set."""

    async def test_is_offered_with_the_decision_model_alone(
        self,
        deps: UserDeps,
        python: PythonFactory,
        configure: Configure,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        configure(llm=catalog())

        assert not {"judge", "decide"} & set(
            sandbox_surface(run_context(deps)).functions
        )

        configure(llm=catalog().model_copy(update={"decision": "big"}))
        monkeypatch.setattr(
            llm, "model_from_config", lambda _config: TestModel(custom_output_args=0.75)
        )
        context = run_context(deps)
        result = await python(surface=sandbox_surface(context))(
            "await judge(question='Is it sunny?', text='The sun is out.')",
        )

        assert "Use `judge` to answer" in sandbox_instructions(context)
        assert result.data.result == "0.75"
        assert deps.completions.calls == 1

    async def test_decide_picks_one_of_the_options(
        self,
        deps: UserDeps,
        python: PythonFactory,
        configure: Configure,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        configure(llm=catalog().model_copy(update={"decision": "big"}))
        monkeypatch.setattr(
            llm,
            "model_from_config",
            lambda _config: TestModel(custom_output_args="bug"),
        )
        context = run_context(deps)
        program = """
picked = await decide(question='Which label fits?', text='Checkout fails.', options=['billing', 'bug'])
try:
    await decide(question='Which?', text='x', options=['a', 'a'])
except ValueError as exc:
    refused = str(exc)
[picked, refused]
"""
        result = await python(surface=sandbox_surface(context))(program)

        assert "Use `decide` to label" in sandbox_instructions(context)
        assert (
            result.data.result
            == "['bug', 'options must be distinct, pass each option once.']"
        )


class TestComplete:
    """The plain model call a program is handed and no tool list carries."""

    @pytest.fixture(autouse=True)
    def chosen(self, monkeypatch: pytest.MonkeyPatch, configure: Configure) -> Chosen:
        """The catalog of the deployment, whose model is the one a test chooses."""
        chosen = Chosen()
        configure(llm=catalog())
        monkeypatch.setattr(llm, "model_from_config", lambda _config: chosen.model)

        return chosen

    def test_is_declared_and_withheld_by_name(
        self, deps: UserDeps, configure: Configure
    ) -> None:
        declared = sandbox_instructions(run_context(deps))

        assert "async def complete(" in declared
        assert "reasoning: Literal['low', 'medium', 'high'] | None = None" in declared
        assert "Use `complete` to classify" in declared
        assert "complete" in sandbox_surface(run_context(deps)).functions

        configure(tools={"disabled": ["complete"]})
        withheld = run_context(deps)

        assert "complete" not in sandbox_surface(withheld).functions
        assert "`complete`" not in sandbox_instructions(withheld)

    async def test_a_program_gets_the_text_until_the_budget_is_spent(
        self, deps: UserDeps, python: PythonFactory, chosen: Chosen
    ) -> None:
        """The budget is the turn's, so its end is an exception the program catches."""
        chosen.model = TestModel(custom_output_text="sunny")
        context = run_context(replace(deps, completions=Completions(max_calls=1)))
        program = """
first = await complete(prompt='weather?')
try:
    second = await complete(prompt='again?')
except ValueError as exc:
    second = str(exc)
[first, second]
"""
        result = await python(surface=sandbox_surface(context))(program)

        assert result.data.result == (
            "['sunny', 'complete, judge, and decide may be called 1 times per turn "
            "together and this turn has used them all. Finish without them.']"
        )
        assert context.usage.requests == 1

    async def test_the_turn_limit_ends_the_turn_even_when_caught(
        self, deps: UserDeps, python: PythonFactory, chosen: Chosen
    ) -> None:
        """Running out of the shared budget is no program error, so no retry reports it."""

        def spent(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            raise UsageLimitExceeded("out of requests")

        chosen.model = FunctionModel(spent)
        program = """
try:
    await complete(prompt='x')
except RuntimeError:
    pass
'done'
"""
        tool = python(surface=sandbox_surface(run_context(deps)))

        with pytest.raises(UsageLimitExceeded):
            await tool(program)

    async def test_concurrent_programs_reserve_request_slots(
        self, deps: UserDeps, chosen: Chosen
    ) -> None:
        started: list[list[ModelMessage]] = []
        both_started = anyio.Event()

        async def respond(
            messages: list[ModelMessage], _info: AgentInfo
        ) -> ModelResponse:
            started.append(messages)

            if len(started) == 2:
                both_started.set()

            await both_started.wait()

            return ModelResponse(parts=[TextPart("sunny")])

        chosen.model = FunctionModel(respond)
        context = run_context(deps)
        context.usage.requests = 1
        context.usage_limits = UsageLimits(request_limit=4)
        surfaces = [sandbox_surface(context), sandbox_surface(context)]
        functions = [
            HostCalls(CallBudget(10)).bind(surface)["complete"] for surface in surfaces
        ]

        async def ask(index: int) -> JsonValue | ValueError:
            try:
                return await functions[index % 2](prompt="weather?")
            except ValueError as exc:
                return exc

        results = await gather(ask, range(4))

        assert results[:2] == ["sunny", "sunny"]
        assert all(isinstance(result, ValueError) for result in results[2:])
        assert len(started) == 2
        assert context.usage.requests == 3
        assert deps.completions.pending == 0

    async def test_retries_cannot_consume_reserved_slots(
        self, deps: UserDeps, chosen: Chosen
    ) -> None:
        def unknown_tool(
            messages: list[ModelMessage], info: AgentInfo
        ) -> ModelResponse:
            return ModelResponse(parts=[ToolCallPart("missing", {})])

        chosen.model = FunctionModel(unknown_tool)
        context = run_context(deps)
        context.usage.requests = 1
        context.usage_limits = UsageLimits(request_limit=3)
        complete = sandbox_surface(context).functions["complete"]

        with pytest.raises(Retry, match="keeps one for its response"):
            await complete(prompt="retry")

        assert context.usage.requests == 2
        assert deps.completions.pending == 0
