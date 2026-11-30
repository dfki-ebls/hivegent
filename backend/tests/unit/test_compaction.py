"""Tests for compaction through pydantic-ai's hook and the window it opens."""

from collections.abc import AsyncIterator
from dataclasses import replace

import pytest
from exar.agents import session
from exar.pydantic_ai.compaction import (
    compaction_cut,
    compaction_window,
    is_compaction,
    place_compactions,
)
from pydantic_ai import CapturedConversation, capture_run_conversation
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    CompactionEndEvent,
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    DeltaToolCalls,
    FunctionModel,
)
from pydantic_ai.usage import RunUsage

from hivegent.agents import RunPrefix, chat_agent
from hivegent.agents.compaction import COMPACT_PROMPT
from hivegent.agents.guards import TOOL_OUTPUT_FENCE
from hivegent.db.conversations import is_user_request
from hivegent.server.turns import Replay
from tests.helpers import MEMORY_READ, OVERFLOW


def _prompt(text: str) -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(content=text)])


def _tool_round(call_id: str) -> list[ModelMessage]:
    """A tool call and its return."""
    return [
        ModelResponse(
            parts=[
                ToolCallPart(tool_name="read_document", args={}, tool_call_id=call_id)
            ],
            model_name="m",
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="read_document", content="more", tool_call_id=call_id
                )
            ]
        ),
    ]


_TURN = [
    _prompt("What does the manual say?"),
    *_tool_round("1"),
    ModelResponse(
        parts=[TextPart(content="It covers safety procedures.")], model_name="m"
    ),
]
_COMPACTION = ModelRequest(parts=[CompactionPart(content="the gist")])


@pytest.mark.parametrize(
    ("messages", "cut"),
    [
        # After the answer, never on a prompt, so a trailing prompt follows the summary.
        ([*_TURN, _prompt("And the appendix?")], 4),
        # Never between a call and its return.
        ([*_TURN[:3], *_tool_round("2")], 5),
        # Only with something a model made past the latest compaction, not the notes it reported.
        ([*_TURN, _COMPACTION, _prompt("go on")], None),
        ([*_TURN, _COMPACTION, *MEMORY_READ], None),
        ([*_TURN, _COMPACTION, *_TURN], 9),
        # Never ahead of a call still awaiting its answer.
        (_TURN[:2], None),
        # Never past a prompt before a model answered it, such as the memory read beside it.
        ([*_TURN, _prompt("go on"), *MEMORY_READ], None),
    ],
)
def test_cut(messages: list[ModelMessage], cut: int | None) -> None:
    assert compaction_cut(messages) == cut


def test_window_sends_the_summary_and_drops_what_it_replaced() -> None:
    prompt = _prompt("go on")

    window = compaction_window([*_TURN, _COMPACTION, prompt])

    assert window == [_COMPACTION, prompt]
    assert compaction_window(_TURN) == _TURN


_HISTORY = [_TURN[0], *MEMORY_READ, *_TURN[1:]]


class _Overflowing:
    """A model refusing its *refused* request, after a tool round before it, and rejecting its *rejected* one."""

    def __init__(
        self, run_prefix: RunPrefix, refused: int = 1, rejected: int | None = None
    ) -> None:
        self.refused = refused
        self.rejected = rejected
        self.usage = RunUsage()
        self.seen: list[list[ModelMessage]] = []
        self.compacted: list[CompactionEndEvent] = []
        self.captured = CapturedConversation()
        model = FunctionModel(self._respond, stream_function=self._stream)
        self.run = replace(run_prefix, model=model)

    def _respond(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        self.seen.append(messages)

        if len(self.seen) == self.refused:
            raise OVERFLOW

        if len(self.seen) == self.rejected:
            raise ModelHTTPError(status_code=400, model_name="m", body="rejected")

        if len(self.seen) < self.refused:
            call = ToolCallPart(tool_name="read_document", args={}, tool_call_id="d")
            return ModelResponse(parts=[call])

        return ModelResponse(parts=[TextPart(content=f"reply {len(self.seen)}")])

    async def _stream(
        self, messages: list[ModelMessage], info: AgentInfo
    ) -> AsyncIterator[str | DeltaToolCalls]:
        response = self._respond(messages, info)

        for call in response.tool_calls:
            yield {
                0: DeltaToolCall(call.tool_name, "{}", tool_call_id=call.tool_call_id)
            }

        if response.text:
            yield response.text

    async def run_turn(
        self, prompt: str | None, history: list[ModelMessage]
    ) -> tuple[list[ModelMessage], list[CompactionEndEvent]]:
        """The conversation the turn stores, each summary after what it summarized, and its compactions."""
        with capture_run_conversation() as self.captured:
            async with (
                session("", self.run.deps.run_config, name="chat", record=False),
                chat_agent.run_stream_events(
                    prompt,
                    message_history=list(history),
                    deps=self.run.deps,
                    model=self.run.model,
                    instructions=self.run.instructions,
                    capabilities=self.run.capabilities,
                    usage=self.usage,
                ) as events,
            ):
                async for event in events:
                    if isinstance(event, CompactionEndEvent):
                        self.compacted.append(event)

        return self.stored(), self.compacted

    def stored(self) -> list[ModelMessage]:
        """The conversation of the turn as it is stored, each summary after what it summarized, however it ended."""
        conversation = self.captured.conversation
        assert conversation is not None

        return place_compactions(
            conversation.messages,
            [event.record for event in self.compacted],
        )


def _prompts(message: ModelMessage) -> list[object]:
    """The prompts and summaries of *message*, as the model reads them."""
    return [
        part.content
        for part in message.parts
        if isinstance(part, UserPromptPart | CompactionPart)
    ]


def _calls(message: ModelMessage) -> list[str]:
    """The names of the tools *message* calls."""
    return [part.tool_name for part in message.parts if isinstance(part, ToolCallPart)]


def _compaction_index(messages: list[ModelMessage]) -> int:
    return next(i for i, message in enumerate(messages) if is_compaction(message))


async def test_an_overflowing_prompt_is_compacted_ahead_of_it_and_retried(
    run_prefix: RunPrefix,
) -> None:
    """The summary reuses the cached prefix, and the retry sends only its window."""
    model = _Overflowing(run_prefix)
    captured, compacted = await model.run_turn("next question", _HISTORY)

    # The refused turn, the summary asked as its next turn, then the retry.
    assert model.seen[1][: len(_HISTORY)] == TOOL_OUTPUT_FENCE.fence_messages(_HISTORY)
    # The summary, the memory it summarized reported again, and the prompt.
    retry = model.seen[2]
    assert _prompts(retry[0]) == ["reply 2"]
    assert _calls(retry[1]) == ["read_memory"]
    assert _prompts(retry[-1])[-1] == "next question"
    assert [event.record.part for event in compacted] == [
        CompactionPart(content="reply 2")
    ]
    # The summary is billed with the turn, which counts only its own requests,
    # and the refused request billed nothing.
    assert model.usage.requests == 1
    assert model.usage.output_tokens > len("reply 3")
    # Stored ahead of the prompt it was made for, past the persisted prefix,
    # with the memory note between them.
    assert captured[: len(_HISTORY)] == _HISTORY
    assert _compaction_index(captured) == len(_HISTORY)
    assert _calls(captured[len(_HISTORY) + 1]) == ["read_memory"]
    assert is_user_request(captured[len(_HISTORY) + 3])


async def test_a_summary_is_kept_when_the_request_after_it_fails(
    run_prefix: RunPrefix,
) -> None:
    """The summary streamed and is paid for, so a later turn continues from it."""
    model = _Overflowing(run_prefix, rejected=3)

    with pytest.raises(ModelHTTPError):
        await model.run_turn("next question", _HISTORY)

    stored = model.stored()

    assert _compaction_index(stored) == len(_HISTORY)
    assert is_user_request(stored[len(_HISTORY) + 1])


async def test_a_refused_tool_return_is_summarized_and_the_run_continues(
    run_prefix: RunPrefix,
) -> None:
    """The compaction follows what the client saw, live and once stored."""
    model = _Overflowing(run_prefix, refused=2)
    captured, _ = await model.run_turn("next question", _HISTORY)

    index = _compaction_index(captured)
    # Right after the refused request that closed the tool round.
    round_call, refused = captured[index - 2 : index]
    assert isinstance(round_call, ModelResponse) and round_call.tool_calls
    assert isinstance(refused, ModelRequest)
    assert _prompts(model.seen[2][-1]) == [COMPACT_PROMPT["en"]]
    assert _prompts(model.seen[3][0]) == ["reply 3"]


async def test_a_regenerated_prompt_is_compacted_ahead_of_it(
    run_prefix: RunPrefix,
) -> None:
    """The prompt is persisted already, so the compaction takes its place, in the order the retry sent it."""
    model = _Overflowing(run_prefix)
    prefix = [*_HISTORY, _prompt("next question")]
    captured, _ = await model.run_turn(None, prefix)
    turn = Replay.of(prefix).turn(captured)

    # The summary and its memory note ahead of the prompt, as the retry sent them,
    # so the next turn sends them again from the cache.
    assert _calls(model.seen[2][1]) == ["read_memory"]
    assert _compaction_index(captured) == len(_HISTORY)
    assert _calls(captured[len(_HISTORY) + 1]) == ["read_memory"]
    assert is_user_request(captured[len(_HISTORY) + 3])
    # Stored above the persisted prompt, the prompt as the run sent it again below its notes.
    assert turn.above is not None and is_compaction(turn.above)
    assert [is_user_request(message) for message in turn.messages] == [
        False,
        False,
        True,
        False,
    ]
    assert isinstance(turn.messages[-1], ModelResponse) and turn.messages[-1].text
