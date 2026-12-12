"""Routes handing a reply to RAGold as a gold benchmark entry, hidden while it is not configured."""

from collections.abc import Callable
from functools import partial
from typing import Annotated
from urllib.parse import quote, urljoin

import anyio
import anyio.to_thread
from exar.helpers import gather
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import AwareDatetime, HttpUrl, ValidationError
from starlette.responses import StreamingResponse

from ... import workspace
from ...auth import CurrentUser
from ...config import settings
from ...config.integrations import RagoldSettings
from ...db.conversations import OwnedConversation
from ...ragold import (
    RagoldCitedPassage,
    RagoldExcerpt,
    RagoldFile,
    RagoldRequest,
    RagoldSource,
    ShippedFile,
    build_archive,
    cited_passages,
)
from ...shared.l10n import Localized, format_bytes
from ...shared.models import ApiModel
from ...store import User
from ..common import resolve_workspace_path
from ..operations import zip_response
from ..rate_limit import GENERATION_LIMIT
from .conversations.deps import Owned
from .conversations.history import active_messages

__all__ = ["router"]

router = APIRouter()

_RAGOLD_DISABLED = Localized(
    en="RAGold export is disabled", de="Der RAGold-Export ist deaktiviert"
)
_REPLY_NOT_FOUND = Localized(
    en="The reply is not in this conversation",
    de="Die Antwort ist nicht in dieser Konversation",
)
_ANONYMOUS = "Anonymous"


def _too_many(limit: int) -> Localized[str]:
    return Localized(
        en=f"An entry ships at most {limit} documents",
        de=f"Ein Eintrag enthält höchstens {limit} Dokumente",
    )


def _file_too_large(limit: int) -> Localized[str]:
    return Localized(
        en=f"A document of an entry holds at most {format_bytes(limit)}",
        de=f"Ein Dokument eines Eintrags umfasst höchstens {format_bytes(limit)}",
    )


def _too_large(limit: int) -> Localized[str]:
    return Localized(
        en=f"The documents of an entry hold at most {format_bytes(limit)}",
        de=f"Die Dokumente eines Eintrags umfassen höchstens {format_bytes(limit)}",
    )


def _within(value: int, limit: int, message: Callable[[int], Localized[str]]) -> None:
    """Refuse a request whose *value* exceeds *limit* with a 413 naming the limit."""
    if value > limit:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, message(limit).current)


def _require_ragold() -> RagoldSettings:
    """Hide the RAGold transfer while it is not configured."""
    if settings.ragold.url is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _RAGOLD_DISABLED.current)

    return settings.ragold


type RagoldConfigured = Annotated[RagoldSettings, Depends(_require_ragold)]


@router.get("/ragold/documents/{filepath:path}")
async def get_ragold_source(
    filepath: str, user: CurrentUser, _ragold: RagoldConfigured
) -> RagoldSource:
    """The plain text passages of a document are picked from, and the name of the file it ships as.

    The text renders the document's markdown once, so a passage is shipped
    exactly as the picker shows it.
    """
    store, safe = resolve_workspace_path(user, filepath)
    shipped, description = await workspace.find_described_source(store, safe)

    return await anyio.to_thread.run_sync(RagoldSource.read, shipped, description)


@router.post(
    "/ragold/passages/{filepath:path}",
    response_model_exclude_none=True,
)
async def cite_ragold_source(
    filepath: str,
    excerpts: list[RagoldExcerpt],
    user: CurrentUser,
    _ragold: RagoldConfigured,
) -> list[RagoldCitedPassage]:
    """The passages of the markdown lines a reply cites, as the tool outputs it saw captured them.

    Each passage is the captured text as the picker shows it,
    located only while the document still holds it at those lines.
    """
    store, safe = resolve_workspace_path(user, filepath)
    shipped, description = await workspace.find_described_source(store, safe)

    return await anyio.to_thread.run_sync(
        cited_passages, shipped, description, excerpts
    )


class _MessageTime(ApiModel, frozen=True):
    timestamp: AwareDatetime


class _ReplyMetadata(ApiModel, frozen=True):
    """The metadata pydantic-ai dumps on a reply, the time of its latest message under ``pydantic_ai``."""

    pydantic_ai: _MessageTime


def _author(user: User) -> str:
    """The name of the annotator, never the opaque id of the account."""
    return (user.name or "").strip() or _ANONYMOUS


def _app_origin(request: Request) -> str:
    """Where the app is served, the origin the browser names, else the URL the request reached."""
    if origin := request.headers.get("origin"):
        try:
            return str(HttpUrl(origin))
        except ValidationError:
            pass

    return str(request.base_url)


def _reply_url(request: Request, conversation: OwnedConversation, reply: str) -> str:
    """The URI of *reply* in the app, the page of its conversation scrolled to it."""
    page = urljoin(_app_origin(request), f"/conversations/{conversation.id}")

    return f"{page}#{quote(reply, safe='')}"


@router.post("/conversations/{conversation_id}/ragold", dependencies=[GENERATION_LIMIT])
async def export_ragold_route(
    conversation: Owned,
    user: CurrentUser,
    entry: RagoldRequest,
    ragold: RagoldConfigured,
    request: Request,
) -> StreamingResponse:
    """Build one RAGold gold entry with its original documents and cited web pages as a zip.

    The entry's origin points to the reply it is made from, which must be in
    the conversation, and the entry and its documents carry the reply's time.
    Every document resolves with the caller's access, their count and sizes are
    capped, and the zip is complete before the first byte is sent, so a
    failure is an HTTP error, never a truncated archive.
    """
    _within(len(entry.documents), ragold.max_documents, _too_many)
    paths = list(
        dict.fromkeys(
            document.path
            for document in entry.documents
            if isinstance(document, RagoldFile)
        )
    )
    # Every scope is checked before any document is read.
    located = [resolve_workspace_path(user, path) for path in paths]

    reply = next(
        (
            message
            for message in await active_messages(conversation)
            if message.id == entry.message_id and message.role == "assistant"
        ),
        None,
    )

    if reply is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _REPLY_NOT_FOUND.current)

    replied_at = _ReplyMetadata.model_validate(reply.metadata).pydantic_ai.timestamp

    sources = await gather(lambda found: workspace.find_source(*found), located)
    # A document is identified by its scope's key and local path, unlike its path relative to the caller.
    files = {
        path: ShippedFile(f"{store.store_key}/{safe}", source)
        for path, (store, safe), source in zip(paths, located, sources, strict=True)
    }
    sizes = await anyio.to_thread.run_sync(
        lambda: [file.stat().st_size for file in sources]
    )
    _within(max(sizes, default=0), ragold.max_file_bytes, _file_too_large)
    _within(sum(sizes), ragold.max_bytes, _too_large)

    spool = await anyio.to_thread.run_sync(
        partial(
            build_archive,
            entry,
            files,
            author=_author(user),
            project=ragold.project,
            conversation=conversation.key,
            reply_url=_reply_url(request, conversation, entry.message_id),
            replied_at=replied_at,
        )
    )

    return zip_response(spool, "ragold.zip")
