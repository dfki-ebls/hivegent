"""Golden turns pinning that a streamed turn ends as the turn a reload shows.

Each scenario drives turns through the chat route over pydantic-ai's
in-memory conversation store and records what the client of its last turn sees: the messages it held,
the chunks it streamed, and the stored turn it swaps in once the stream ends.
``frontend/src/test/lib/turn-parity.test.ts`` replays the chunks through the
AI SDK and checks that the swap changes nothing on screen.  The fixtures are
regenerated with ``UPDATE_FIXTURES=1``.
"""

import base64
import logging
import os
import re
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import anyio
import pytest
from pydantic_ai import FunctionToolset, RunContext
from pydantic_ai.capabilities import Capability
from pydantic_ai.conversation_store import InMemoryConversationStore
from pydantic_ai.exceptions import ApprovalRequired
from pydantic_ai.messages import (
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaThinkingPart,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_core import from_json, to_json
from starlette.requests import Request
from starlette.responses import StreamingResponse

from hivegent import failures
from hivegent.agents import RunPrefix, UserDeps, build_capabilities
from hivegent.agents.compaction import compaction_capabilities
from hivegent.db.conversations import OwnedConversation
from hivegent.runs import runs
from hivegent.server.routes.conversations import compaction, history, turn
from hivegent.server.vercel import TURN_CHUNK_TYPE, UI_MESSAGES
from hivegent.shared.text import sha256
from hivegent.store import User
from hivegent.types import ChatRequest
from tests.helpers import OVERFLOW, label_id, owned, png_bytes, sse_chunks

_FIXTURES = Path(__file__).parents[3] / "frontend/src/test/fixtures/turns"

_USER = User("u")

type Stream = AsyncIterator[str | DeltaToolCalls | dict[int, DeltaThinkingPart]]
type Script = Callable[[Sequence[ModelMessage]], Stream]


@dataclass
class _Tree:
    """The conversation a scenario drives, its turns, and whether its record exists yet."""

    conversation: OwnedConversation
    use_prefix: Callable[[RunPrefix], None]
    run_prefix: RunPrefix
    exists: bool = False
    second_streamed: anyio.Event = field(default_factory=anyio.Event)
    """Set once the client received the result of the second lookup."""

    def prefix(self, script: Script, **changes: Any) -> RunPrefix:
        """The run prefix whose model streams *script*, over the tools of :func:`_toolset`."""
        extra = [Capability(toolsets=[_toolset(self.second_streamed)])]
        deps = self.run_prefix.deps

        return replace(
            self.run_prefix,
            model=_model(script),
            capabilities=[
                *build_capabilities(deps, extra=extra),
                *compaction_capabilities(self.run_prefix.llm),
            ],
            **changes,
        )

    async def messages(self) -> list[dict[str, Any]]:
        """The conversation as a client loads it."""
        return UI_MESSAGES.dump_python(
            await history.active_messages(self.conversation),
            mode="json",
            by_alias=True,
        )

    async def turn(
        self,
        prefix: RunPrefix,
        sent: dict[str, Any] | None,
        *,
        stop_after: int | None = None,
        **body: Any,
    ) -> list[dict[str, Any]]:
        """Run one turn sending *sent*, returning the chunks its client receives."""

        self.use_prefix(prefix)
        request = ChatRequest.model_validate(
            {
                "id": str(self.conversation.id),
                "messages": [sent] if sent else [],
                **body,
            }
        )
        response = await turn.create_conversation_chat(
            (self.conversation, self.exists),
            _USER,
            request,
            Request({"type": "http", "headers": []}),
        )
        assert isinstance(response, StreamingResponse)
        chunks: list[dict[str, Any]] = []

        async for encoded in response.body_iterator:
            chunks.extend(
                sse_chunks(
                    encoded if isinstance(encoded, str) else bytes(encoded).decode()
                )
            )

            if any(_streams_second_lookup(chunk) for chunk in chunks):
                self.second_streamed.set()

            if stop_after is not None and len(chunks) == stop_after:
                await runs.cancel(self.conversation)

        self.exists = True

        return chunks

    async def submit(
        self, prefix: RunPrefix, name: str, text: str, **options: Any
    ) -> list[dict[str, Any]]:
        """Run the turn asking *text* and pin it as the fixture *name*."""
        sent = _prompt(text, name)
        initial = [*await self.messages(), sent]
        chunks = await self.turn(prefix, sent, **options)
        _record(name, initial, chunks)

        return chunks


def _streams_second_lookup(chunk: dict[str, Any]) -> bool:
    return chunk["type"] == "tool-output-available" and chunk["toolCallId"] == "c2"


def _toolset(second_streamed: anyio.Event) -> FunctionToolset[UserDeps]:
    """Tools a script calls: one that answers, one that asks for approval, one that fails."""
    tools = FunctionToolset[UserDeps]()

    @tools.tool_plain(metadata={"effect": "read"})
    async def lookup(term: str) -> str:
        """Look *term* up, the first term once the second one reached the client, so calls finish out of order."""
        if term == "a":
            await second_streamed.wait()

        return f"found {term}"

    @tools.tool(metadata={"effect": "read"})
    def write(ctx: RunContext[UserDeps], value: str) -> str:
        """Write *value*."""
        if not ctx.tool_call_approved:
            raise ApprovalRequired({"value": value})

        return "written"

    @tools.tool_plain(metadata={"effect": "read"})
    def boom() -> str:
        """Fail."""
        raise RuntimeError("simulated tool failure")

    return tools


def _summarizing(messages: Sequence[ModelMessage]) -> bool:
    last = messages[-1].parts[-1]

    return isinstance(last, UserPromptPart) and "handover note" in str(last.content)


def _model(script: Script) -> FunctionModel:
    """A model streaming *script*, which also answers the summary a compaction asks for."""

    async def stream(messages: list[ModelMessage], _info: AgentInfo) -> Stream:
        if _summarizing(messages):
            yield "the gist"
            return

        async for delta in script(messages):
            yield delta

    def respond(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        assert _summarizing(messages)

        return ModelResponse(parts=[TextPart("the gist")], model_name="m")

    return FunctionModel(respond, stream_function=stream)


def _call(name: str, args: dict[str, Any], id: str) -> DeltaToolCalls:
    return {0: DeltaToolCall(name, to_json(args).decode(), tool_call_id=id)}


def _answered(messages: Sequence[ModelMessage]) -> bool:
    """Whether the run already got back a result of a call it made itself."""
    return any(
        isinstance(part, ToolReturnPart) and part.tool_name != "read_memory"
        for part in messages[-1].parts
    ) and isinstance(messages[-1], ModelRequest)


async def _text(_messages: Sequence[ModelMessage]) -> Stream:
    yield {0: DeltaThinkingPart(content="weighing options")}
    yield "Hello there."


async def _tools(messages: Sequence[ModelMessage]) -> Stream:
    if _answered(messages):
        yield "Both found."
        return

    yield {
        0: DeltaToolCall("lookup", to_json({"term": "a"}).decode(), tool_call_id="c1"),
        1: DeltaToolCall("lookup", to_json({"term": "b"}).decode(), tool_call_id="c2"),
    }


async def _approval(messages: Sequence[ModelMessage]) -> Stream:
    if _answered(messages):
        yield "Written."
        return

    yield "Writing it."
    yield _call("write", {"value": "x"}, "w1")


async def _question(_messages: Sequence[ModelMessage]) -> Stream:
    question = {
        "header": "Scope",
        "question": "Which?",
        "options": [{"label": "All"}, {"label": "Some"}],
    }
    yield _call("ask_user", {"questions": [question]}, "q1")


async def _failing(_messages: Sequence[ModelMessage]) -> Stream:
    yield "Trying."
    yield _call("boom", {}, "b1")


async def _cut_off(_messages: Sequence[ModelMessage]) -> Stream:
    """A model failing once a call's input streamed, before the call ran."""
    yield {0: DeltaToolCall("lookup", None, tool_call_id="x1")}
    yield {0: DeltaToolCall(None, to_json({"term": "a"}).decode())}
    raise RuntimeError("simulated model failure")


def _refused(messages: Sequence[ModelMessage]) -> bool:
    """Whether the window refuses *messages*, a history with no compaction to shrink it."""
    return len(messages) > 2 and not any(
        isinstance(part, CompactionPart) for m in messages for part in m.parts
    )


def _overflowing(script: Script) -> Script:
    """*script*, but the context window refuses its first prompt after a compaction-free history."""

    async def stream(messages: Sequence[ModelMessage]) -> Stream:
        if _refused(messages):
            raise OVERFLOW

        async for delta in script(messages):
            yield delta

    return stream


@pytest.fixture()
def tree(
    data_dir: Path,
    memory_store: InMemoryConversationStore,
    run_prefix: RunPrefix,
    use_prefix: Callable[[RunPrefix], None],
) -> _Tree:
    return _Tree(owned("parity"), use_prefix, run_prefix)


def _prompt(text: str, id: str) -> dict[str, Any]:
    return {
        "id": str(label_id(id)),
        "role": "user",
        "parts": [{"type": "text", "text": text}],
    }


_VOLATILE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|pyd_ai_[0-9a-f]+)$"
)
_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+(Z|[+-]\d{2}:\d{2})?$")


def _stable(
    value: object, ids: dict[str, str] | None = None, *, durations: bool = False
) -> object:
    """*value* with its generated ids, times, and *durations* replaced by stable placeholders."""
    ids = {} if ids is None else ids

    match value:
        case dict():
            return {
                ids.setdefault(k, f"id-{len(ids)}")
                if _VOLATILE.match(k)
                else k: _stable(
                    v, ids, durations=durations or k == "reasoningDurationsMs"
                )
                for k, v in value.items()
            }

        case list():
            return [_stable(v, ids, durations=durations) for v in value]

        case int() if durations:
            return 0

        case str() if _VOLATILE.match(value):
            return ids.setdefault(value, f"id-{len(ids)}")

        case str() if _TIME.match(value):
            return "<time>"

        case _:
            return value


def _record(
    name: str, initial: list[dict[str, Any]], chunks: list[dict[str, Any]]
) -> None:
    """Pin the turn the client of *initial* streamed as *chunks*."""
    snapshots = [c for c in chunks if c.get("type") == TURN_CHUNK_TYPE]

    # The client stops reading at an error, so the stored turn comes first.
    assert len(snapshots) == 1
    assert all(c["type"] != "error" for c in chunks[: chunks.index(snapshots[0])])

    fixture = _stable({"initial": initial, "chunks": chunks})
    path = _FIXTURES / f"{name}.json"
    text = to_json(fixture, indent=2).decode() + "\n"

    if os.environ.get("UPDATE_FIXTURES"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    assert path.read_text() == text, f"{path.name} is stale, set UPDATE_FIXTURES=1"


@pytest.mark.parametrize(
    ("name", "script"),
    [
        ("text", _text),
        ("tools", _tools),
        ("question", _question),
        ("error", _failing),
        ("cut-off", _cut_off),
    ],
)
async def test_a_turn_ends_as_it_reloads(
    tree: _Tree, name: str, script: Script, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(failures, "token_hex", lambda _: "reference")
    await tree.submit(tree.prefix(script), name, "Go.")


async def test_an_attachment_keeps_its_filename(tree: _Tree) -> None:
    """The stored turn names an attached image as the client sent it."""
    vision = replace(tree.run_prefix.llm, vision=True)
    sent = _prompt("Look.", "attachment")
    sent["parts"].append(
        {
            "type": "file",
            "mediaType": "image/png",
            "filename": "diagram.png",
            "url": f"data:image/png;base64,{base64.b64encode(png_bytes()).decode()}",
        }
    )
    initial = [*await tree.messages(), sent]
    chunks = await tree.turn(tree.prefix(_text, llm=vision), sent)
    _record("attachment", initial, chunks)


@pytest.mark.parametrize("race_at_claim", [False, True], ids=["after-open", "at-claim"])
async def test_a_racing_turn_appends_to_the_history_it_replays(
    tree: _Tree, monkeypatch: pytest.MonkeyPatch, race_at_claim: bool
) -> None:
    """A stale existence check or a lost claim cannot replace the active transcript."""
    prefix = tree.prefix(_text)
    await tree.turn(prefix, _prompt("Hi.", "first"))
    before = await tree.messages()
    tree.exists = False

    async def absent(_conversation: OwnedConversation) -> None:
        return None

    with monkeypatch.context() as racing:
        if race_at_claim:
            racing.setattr(turn, "load_conversation", absent)
            racing.setattr(history, "load_conversation", absent)

        await tree.turn(prefix, _prompt("Again.", "second"))

    assert (await tree.messages())[:-2] == before


async def test_a_continued_turn_ends_as_it_reloads(tree: _Tree) -> None:
    prefix = tree.prefix(_approval)
    await tree.submit(prefix, "approval", "Write x.")

    *_, paused = await tree.messages()
    paused["parts"] = [
        {
            **part,
            "state": "approval-responded",
            "approval": {**part["approval"], "approved": True},
        }
        if part.get("state") == "approval-requested"
        else part
        for part in paused["parts"]
    ]
    initial = [*(await tree.messages())[:-1], paused]
    chunks = await tree.turn(prefix, paused, messageId=paused["id"])
    _record("approval-continued", initial, chunks)


async def test_two_approval_answers_correlate_with_their_calls(
    tree: _Tree, caplog: pytest.LogCaptureFixture
) -> None:
    async def writes(messages: Sequence[ModelMessage]) -> Stream:
        if _answered(messages):
            yield "Done."
            return

        yield {
            i: DeltaToolCall("write", '{"value":"private"}', tool_call_id=call_id)
            for i, call_id in enumerate(("first-call", "second-call"))
        }

    caplog.set_level(logging.INFO, logger="hivegent.audit")
    prefix = tree.prefix(writes)
    await tree.turn(prefix, _prompt("Write both.", "both"))
    paused = (await tree.messages())[-1]

    for part in paused["parts"]:
        if part.get("state") == "approval-requested":
            part["state"] = "approval-responded"
            part["approval"]["approved"] = part["toolCallId"] == "first-call"

    await tree.turn(prefix, paused, messageId=paused["id"])
    events: list[dict[str, str]] = [
        from_json(record.getMessage())
        for record in caplog.records
        if record.name == "hivegent.audit"
    ]
    answers = {
        event["call_id"]: event["decision"]
        for event in events
        if event["event"] == "approval" and event["operation"] == "tool"
    }

    assert answers == {
        sha256("first-call")[:24]: "allow",
        sha256("second-call")[:24]: "deny",
    }
    assert answers.keys() <= {
        event["call_id"]
        for event in events
        if event["event"] == "authorization" and event["operation"] == "tool"
    }
    assert all(
        value not in str(events) for value in ("first-call", "second-call", "private")
    )


async def test_an_overtaken_approval_reloads_as_it_was_left(tree: _Tree) -> None:
    await tree.submit(tree.prefix(_approval), "abandon", "Write x.")
    await tree.submit(tree.prefix(_text), "abandoned", "Never mind.")


async def test_a_compacted_turn_ends_as_it_reloads(tree: _Tree) -> None:
    await tree.submit(tree.prefix(_text), "compact-first", "Hi.")
    await tree.submit(tree.prefix(_overflowing(_text)), "compacted", "Again.")


async def test_a_stopped_turn_ends_as_it_reloads(tree: _Tree) -> None:
    async def hanging(_messages: Sequence[ModelMessage]) -> Stream:
        yield "Partial"
        await anyio.sleep_forever()
        yield "never"

    await tree.submit(tree.prefix(hanging), "stopped", "Go.", stop_after=4)


async def test_a_turn_that_was_not_stored_keeps_what_it_streamed(
    tree: _Tree, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the turn's own write settles it, so a failed one leaves the client its turn to retry."""

    async def failing(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database down")

    monkeypatch.setattr(compaction.store, "save", failing)
    chunks = await tree.turn(tree.prefix(_text), _prompt("Go.", "unsaved"))

    assert all(chunk["type"] != TURN_CHUNK_TYPE for chunk in chunks)
    assert chunks[-1]["type"] == "error"


async def test_a_regenerated_turn_ends_as_it_reloads(tree: _Tree) -> None:
    prefix = tree.prefix(_text)
    await tree.submit(prefix, "regenerate-first", "Hi.")

    *asked, answer = await tree.messages()
    chunks = await tree.turn(
        prefix, None, trigger="regenerate-message", messageId=answer["id"]
    )
    _record("regenerated", asked, chunks)


async def test_an_edited_turn_ends_as_it_reloads(tree: _Tree) -> None:
    prefix = tree.prefix(_text)
    await tree.submit(prefix, "edit-first", "Hi.")

    *before, asked, _ = await tree.messages()
    edited = _prompt("Hello instead.", "edited")
    chunks = await tree.turn(prefix, edited, messageId=asked["id"])
    _record("edited", [*before, edited], chunks)


async def test_a_turn_after_the_compact_button_ends_as_it_reloads(tree: _Tree) -> None:
    """The summary stays in the reply it compacted, the next turn after it."""
    prefix = tree.prefix(_text)
    await tree.submit(prefix, "compact-button-first", "Hi.")

    initial = await tree.messages()
    chunks = await tree.turn(prefix, None, compact=True)
    _record("compact-button", initial, chunks)
    await tree.submit(prefix, "after-compact-button", "Again.")


async def test_a_regenerate_keeps_the_compaction_made_for_its_prompt(
    tree: _Tree,
) -> None:
    """The summary covers only the history before the prompt, so a regenerate reuses it rather than overflowing again."""
    refused: list[None] = []

    async def counted(messages: Sequence[ModelMessage]) -> Stream:
        if _refused(messages):
            refused.append(None)

        async for delta in _overflowing(_text)(messages):
            yield delta

    prefix = tree.prefix(counted)
    await tree.turn(tree.prefix(_text), _prompt("Hi.", "keep-1"))
    await tree.turn(prefix, _prompt("Again.", "keep-2"))
    assert len(refused) == 1

    *_, answer = await tree.messages()
    await tree.turn(prefix, None, trigger="regenerate-message", messageId=answer["id"])

    assert len(refused) == 1


async def test_a_turn_runs_as_its_conversation(tree: _Tree) -> None:
    """Its messages and spans name the conversation, not an id pydantic-ai made up."""
    seen: list[str | None] = []

    async def script(messages: Sequence[ModelMessage]) -> Stream:
        seen.extend(m.conversation_id for m in messages)
        yield "Hi."

    deps = replace(tree.run_prefix.deps, conversation=tree.conversation)
    await tree.turn(tree.prefix(script, deps=deps), _prompt("Go.", "go"))

    assert set(seen) == {str(tree.conversation.id)}
