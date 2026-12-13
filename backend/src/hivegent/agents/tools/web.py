"""Web-oriented agent tool registrations.

The tool factories are settings-free, and this module is where the application
settings are applied to their parameters.  Each web tool is gated on
what it needs: ``web_search`` on a search service
(``HIVEGENT_TOOLS__SEARCH_URL``), and ``web_fetch`` on a web allow list naming
at least one host (``HIVEGENT_SECURITY__WEB_URLS__ALLOW_HOSTS``).  Both are
unset by default, so the model answers from the indexed documents alone.
"""

import contextlib
from collections.abc import Iterable, Iterator, Sequence
from importlib.metadata import metadata

from exar.tools.web import HostClient, WebFetch, WebSearch
from exar.tools.web.backends import AnySearchBackend, SearchBackend
from exar.tools.web.session import HostSession, KnownUrls, WebResult
from exar.typing import Tool
from pydantic import TypeAdapter, ValidationError
from pydantic_ai import RunContext
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.ui.vercel_ai.response_types import DataChunk

from ...config import model_settings, settings
from ...db.conversations import prompt_items, prompt_text
from ...http_client import get_trusted_http_client, get_web_http_client
from ...shared.l10n import format_bytes
from ..common import WINDOW_MAX_CHARS, AgentTools, UserDeps

__all__ = [
    "WEB_TOOLS",
    "build_user_agent",
    "record_known_urls",
    "web_enabled",
    "web_tools",
    "web_toolset",
]


def build_user_agent(contact: str | None = None) -> str:
    """Build a descriptive User-Agent identifying the app and an operator.

    Well-behaved hosts such as Wikipedia reject a generic library agent, so
    name the application and, when given, the operator's *contact* email for
    traffic questions.
    """
    meta = metadata("hivegent-backend")
    suffix = "" if contact is None else f" (+mailto:{contact})"

    return f"{meta['Name']}/{meta['Version']}{suffix}"


_user_agent = build_user_agent(model_settings.network.contact_email)

_FETCH_NOTES = (
    "Requests leave through an egress proxy, which also enforces the URL host policy."
)

_search_url = settings.tools.search_url
_fetch_enabled = model_settings.security.web_policy().has_allowlist

_backend = (
    None
    if _search_url is None
    else TypeAdapter[SearchBackend](AnySearchBackend).validate_python(
        {"kind": settings.tools.search_backend, "url": _search_url}
    )
)


# The pooled clients come from the lifespan, so the tools take their getters,
# which is what lets one research turn reuse a single connection.  The search
# service is an operator endpoint, so search takes the trusted client, while
# fetching takes the web client with its URL policy, egress proxy, and redirect
# limit.  The turn's known URLs and fetched pages are its deps'.
def web_tools(ctx: RunContext[UserDeps]) -> list[Tool]:
    """The enabled web tools, for one run.

    Each is gated on what it needs, which states each gate exactly once, so
    every consumer, the toolset and the sandbox, reads a list that is already
    correct.
    """
    session = HostSession("web", func=lambda: ctx.deps.web)
    network = model_settings.network
    tools: list[Tool] = []

    if (search_url := _search_url) is not None and (backend := _backend) is not None:
        tools.append(
            WebSearch(
                client=HostClient(
                    "search", func=lambda: get_trusted_http_client(search_url)
                ),
                session=session,
                backend=backend,
                timeout_seconds=network.web_timeout_seconds,
            ).tool()
        )

    if _fetch_enabled:
        tools.append(
            WebFetch(
                client=HostClient("web", func=get_web_http_client),
                session=session,
                timeout_seconds=network.web_timeout_seconds,
                max_response_bytes=network.webfetch_max_response_bytes,
                max_chars=WINDOW_MAX_CHARS,
                user_agent=_user_agent,
                fast=network.webfetch_fast_extraction,
                notes=_FETCH_NOTES,
                size=format_bytes,
            ).tool()
        )

    return tools


web_toolset = AgentTools(factory=web_tools)
"""The web tools, held to the host policy."""

web_enabled = _search_url is not None or _fetch_enabled

WEB_TOOLS = frozenset({"web_search", "web_fetch"})
"""The names of the web tools, whichever of them the operator enabled."""


_WEB_RESULT = TypeAdapter[WebResult](WebResult)


def _stored_results(data: object) -> Iterator[WebResult]:
    """The results of a stored batch that still validate, each on its own so one that does not drops only itself."""
    if not isinstance(data, Sequence) or isinstance(data, str):
        return

    for item in data:
        with contextlib.suppress(ValidationError):
            yield _WEB_RESULT.validate_python(item)


def record_known_urls(
    known: KnownUrls,
    messages: Iterable[ModelMessage],
    *,
    fetch_enabled: bool = _fetch_enabled,
) -> None:
    """Know the URLs a history holds from sources the model cannot write.

    Those are the user's prompts and the web tools' structured results, which
    exar's rule records as the tools do within a turn, a fetched page with its
    links to its own host alone, so a link from an earlier turn can still be
    fetched.  The model's responses, compaction summaries among them, the
    results of every other tool, and a stored result that no longer validates
    add nothing.
    Without ``web_fetch`` (*fetch_enabled*, the operator's setting by default)
    nothing reads them, so the history is not scanned.
    """
    if not fetch_enabled:
        return

    parts = (
        part
        for message in messages
        if isinstance(message, ModelRequest)
        for part in message.parts
    )

    for part in parts:
        if (
            isinstance(part, ToolReturnPart)
            and part.tool_name in WEB_TOOLS
            and isinstance(part.metadata, DataChunk)
        ):
            known.add_results(_stored_results(part.metadata.data))
        elif isinstance(part, UserPromptPart):
            for item in prompt_items(part):
                if (text := prompt_text(item)) is not None:
                    known.add_text(text)
