"""The provider's cached prefix survives every turn of a conversation.

See "Run state appends its changes" in the backend README for why each request
must extend the previous one and add no user message mid-turn.
"""

from collections.abc import Iterator, Sequence
from datetime import date
from itertools import pairwise
from typing import Any

import httpx2
import pytest
from pydantic_ai import FunctionToolset, ModelRetry, models
from pydantic_ai.capabilities import Capability
from pydantic_ai.messages import ModelMessage
from pydantic_ai.usage import UsageLimits
from pydantic_core import from_json, to_json

from hivegent import llm
from hivegent.agents.app import chat_agent, turn_usage_limits
from hivegent.agents.capabilities import build_capabilities
from hivegent.agents.common import UserDeps
from hivegent.config.llm import InferenceProvider, LlmProviderSettings
from hivegent.db.conversations.postgres import _stored_entries
from hivegent.llm_config import LlmConfig
from hivegent.prompts import FENCE_TAG, compose_instructions
from hivegent.security import OperatorUrl
from hivegent.store import User
from hivegent.types import Mode
from tests.helpers import chain, in_run, owned

type Payload = dict[str, Any]


def _completion(message: Payload) -> Payload:
    return {
        "id": "completion",
        "object": "chat.completion",
        "created": 0,
        "model": "qwen",
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                "message": {"role": "assistant", "content": None, **message},
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _call_broken(index: int) -> Payload:
    call = {"name": "broken", "arguments": "{}"}
    tool_call = {"id": f"call-{index}", "type": "function", "function": call}

    return _completion(
        {"reasoning_content": f"Try {index}.", "tool_calls": [tool_call]}
    )


_ANSWER = _completion({"reasoning_content": "Done.", "content": "ok"})


def _rendered(messages: list[Payload]) -> list[Payload]:
    """*messages* as the chat template renders them.

    pydantic-ai sends an empty ``reasoning_content`` on the tool-calling steps
    after the last user message, which the template renders like a missing one.
    """
    return [
        {
            key: value
            for key, value in message.items()
            if not (key == "reasoning_content" and value == "")
        }
        for message in messages
    ]


def _users(request: Payload) -> int:
    return sum(message["role"] == "user" for message in request["messages"])


@pytest.fixture(autouse=True)
def _model_requests() -> Iterator[None]:
    """Let the endpoint of a mock transport answer, which the model of no other test may."""
    with models.override_allow_model_requests(True):
        yield


async def test_each_request_extends_the_previous_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[Payload] = []
    replies: list[Payload] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(from_json(request.content))

        return httpx2.Response(200, json=replies.pop(0))

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    monkeypatch.setattr(llm, "get_trusted_http_client", lambda _url: client)
    model = llm.model_from_config(
        LlmConfig(
            model="qwen3.8-27b",
            provider=LlmProviderSettings(
                base_url=OperatorUrl("http://llm/v1"),
                inference_provider=InferenceProvider.VLLM,
            ),
        )
    )

    broken = FunctionToolset[UserDeps]()

    @broken.tool_plain(name="broken", retries=4, metadata={"effect": "read"})
    def _broken() -> str:
        raise ModelRetry("still broken")

    turns: list[int] = []
    stored: list[str | None] = []

    async def turn(
        history: Sequence[ModelMessage],
        mode: Mode,
        relevant: frozenset[str],
        script: list[Payload],
        limits: UsageLimits = turn_usage_limits,
        today: date = date(2026, 1, 1),
    ) -> list[ModelMessage]:
        turns.append(len(requests))
        replies.extend(script)
        deps = UserDeps(
            user=User("u"),
            mode=mode,
            conversation=owned("c1"),
            relevant_documents=relevant,
            today=today,
        )
        result = await in_run(
            deps,
            chat_agent.run(
                "hi",
                model=model,
                deps=deps,
                capabilities=build_capabilities(
                    deps, extra=[Capability(toolsets=[broken])]
                ),
                instructions=compose_instructions("en"),
                message_history=list(history),
                usage_limits=limits,
            ),
        )
        assert not replies

        # A chat turn starts from the stored conversation, which keeps only instructions that changed.
        written = _stored_entries(chain(*result.all_messages()), {})
        stored[:] = [message.changes for message in written]

        return [message.entry().message for message in written]

    history = await turn(
        (), "interactive", frozenset({"~/a.md"}), [_call_broken(-1), _ANSWER]
    )
    # The day, the selection, and the mode change, and a tool fails until its
    # retry note fires mid-turn.
    history = await turn(
        history,
        "write",
        frozenset({"~/b.md"}),
        [_call_broken(i) for i in range(4)] + [_ANSWER],
        today=date(2026, 1, 2),
    )
    # The request budget runs low mid-turn.
    await turn(
        history,
        "write",
        frozenset({"~/b.md"}),
        [_call_broken(i) for i in range(4, 7)] + [_ANSWER],
        UsageLimits(request_limit=4),
        date(2026, 1, 2),
    )

    # Each change did reach the model, or the checks below would hold vacuously.
    sent = to_json(requests[-1]["messages"]).decode()
    assert "~/b.md" in sent and "Write mode" in sent and "Today is 2026-01-02." in sent
    assert "failed 3 times in a row" in sent
    assert "most of its 4 model requests" in sent
    assert f"<{FENCE_TAG}>" in sent
    assert all(message["role"] != "system" for message in requests[-1]["messages"][1:])

    for previous, current in pairwise(requests):
        assert current["tools"] == previous["tools"]
        prefix = _rendered(current["messages"])[: len(previous["messages"])]
        assert prefix == _rendered(previous["messages"])

    # Only the first request stores the prompt, which every later one is sent under.
    assert [i for i, changes in enumerate(stored) if changes is not None] == [0]

    # The last request is wrapped up by the request limit, which appends its prompt.
    assert requests[-1]["tool_choice"] == "none"

    # Only a turn's first request may carry a new user message.
    for index in set(range(1, len(requests) - 1)) - set(turns):
        assert _users(requests[index]) == _users(requests[index - 1]), index
