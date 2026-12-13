"""The agent's tools served over MCP, from a client's side of the connection."""

import logging
from collections.abc import Sequence
from pathlib import Path

import pytest
from exar.mcp import server
from exar.policy import allow_all
from exar.tools import effect
from fastmcp import Client, FastMCP
from fastmcp.client.elicitation import ElicitRequestParams
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from mcp.types import ContentBlock, TextContent
from pydantic_ai import ModelRetry
from pydantic_core import from_json

from hivegent.agents import UserDeps, capabilities
from hivegent.agents.capabilities import invoke_agent_tool
from hivegent.mcp import adapter
from hivegent.plugins import api
from hivegent.store import User
from hivegent.tools.changes import Changeset, WriteApproval
from hivegent.workspace import Gateway
from tests.conftest import Configure


@pytest.fixture(autouse=True)
def user(data_dir: Path) -> User:
    """Every call is made as ``u``, whose workspace holds one note."""
    user = User("u")
    workspace = user.home.path
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.md").write_text("needle\n")

    return user


def _served(user: User) -> FastMCP:
    """The served tools, every call made as *user*."""

    async def caller(_token: AccessToken | None) -> User:
        return user

    confirmations = adapter.ToolConfirmations(key=b"test")

    return server(
        adapter.agent_tools(caller, confirmations),
        name="probe",
        policy=allow_all,
        confirmations=confirmations,
    )


@pytest.fixture()
def approvals() -> list[WriteApproval | None]:
    """The approval of every changeset the gateway committed."""
    return []


@pytest.fixture()
def applied(
    monkeypatch: pytest.MonkeyPatch, approvals: list[WriteApproval | None]
) -> list[str]:
    """The locations of every changeset the gateway committed, which commits none for real."""
    locations: list[str] = []

    async def commit(
        _gateway: Gateway,
        changeset: Changeset[str],
        approval: WriteApproval | None = None,
        *,
        tool_call_id: str | None = None,
    ) -> str:
        approvals.append(approval)
        locations.extend(changeset.locations)

        return "written"

    monkeypatch.setattr(Gateway, "commit", commit)

    return locations


def _text(blocks: Sequence[ContentBlock]) -> str:
    block = blocks[0]
    assert isinstance(block, TextContent)

    return block.text


async def test_a_read_tool_runs_as_the_agent_s_and_tmp_is_out_of_reach(
    user: User,
) -> None:
    async with Client(_served(user)) as client:
        names = {tool.name for tool in await client.list_tools()}
        result = await client.call_tool("grep", {"pattern": "needle"})

        with pytest.raises(ToolError, match="This tool addresses ~"):
            await client.call_tool(
                "write_document", {"file_path": "/tmp/a.md", "content": "x"}
            )

    assert {"grep", "read_document", "write_document"} <= names
    assert "apply_changes" not in names
    deps = await UserDeps(user=user, mode="interactive").with_roots()
    direct = await invoke_agent_tool("grep", {"pattern": "needle"}, deps)
    assert "~/notes.md" in direct.text
    assert _text(result.content) == direct.text


async def test_a_write_asks_then_applies_on_the_confirmed_retry(
    user: User,
    applied: list[str],
    approvals: list[WriteApproval | None],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="hivegent.audit")
    asked: list[str] = []

    async def _answer(
        message: str, _type: object, _params: ElicitRequestParams, _ctx: object
    ) -> bool:
        asked.append(message)

        return len(asked) > 1

    args = {"file_path": "~/report.md", "content": "hello"}

    async with Client(_served(user), elicitation_handler=_answer) as client:
        with pytest.raises(ToolError, match="denied by the user"):
            await client.call_tool("write_document", args)

        result = await client.call_tool("write_document", args)

    assert applied == ["~/report.md"]
    assert "- create ~/report.md" in asked[1] and "+hello" in asked[1]
    (approval,) = approvals
    assert approval is not None
    assert f"Fingerprint: {approval.fingerprint}" in asked[1]
    assert _text(result.content) == "written"
    events: list[dict[str, str]] = [
        from_json(record.getMessage())
        for record in caplog.records
        if record.name == "hivegent.audit"
    ]

    assert [
        event["decision"]
        for event in events
        if event["event"] == "approval" and event["operation"] == "tool"
    ] == ["deny", "allow"]
    assert all(event["surface"] == "mcp" for event in events)
    assert all(
        "report.md" not in str(event) and "hello" not in str(event) for event in events
    )


@pytest.mark.parametrize(
    ("setting", "tool"), [("disabled", "grep"), ("sandbox_only", "search")]
)
async def test_a_withheld_or_sandbox_only_tool_is_not_listed(
    configure: Configure, user: User, setting: str, tool: str
) -> None:
    """A sandbox-only tool is handed to a program alone, and a client is none."""
    configure(tools={setting: [tool]})

    async with Client(_served(user)) as client:
        names = {listed.name for listed in await client.list_tools()}

    assert tool not in names
    assert "read_document" in names

    if setting == "disabled":
        with pytest.raises(KeyError):
            await invoke_agent_tool(
                tool,
                {"pattern": "x"},
                await UserDeps(user=user, mode="interactive").with_roots(),
            )


async def test_a_write_refuses_to_run_without_a_bound_approval(
    user: User, applied: list[str]
) -> None:
    args = {"file_path": "~/report.md", "content": "hello"}

    with pytest.raises(ModelRetry, match="fresh review"):
        await invoke_agent_tool(
            "write_document",
            args,
            await UserDeps(user=user, mode="interactive").with_roots(),
            approved=True,
        )

    assert applied == []


async def test_a_plugin_tool_is_served_with_the_hints_of_its_effect(
    user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    @effect("execute")
    async def lookup_send(term: str) -> str:
        """Send a term."""
        return term

    feature = capabilities._plugin_feature(
        "lookup", api.Feature(id="lookup", tools=[lookup_send])
    )
    monkeypatch.setattr(adapter, "SERVED_FEATURES", (feature,))
    app = _served(user)

    (tool,) = await app.list_tools()

    assert tool.name == "lookup_send"
    assert tool.annotations is not None
    assert tool.annotations.open_world_hint
    assert not tool.annotations.read_only_hint
