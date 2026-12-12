"""One-way export of what a person owns, one ZIP archive of the parts they ask for.

The archive holds their documents as the files of their workspace, each
conversation as the archive its export button downloads beside the files of
its ``/tmp`` and its delegated tasks, their memory page, their skills as their
files, and their preferences.
It is built in full before the first byte is sent, so a failure is an
error, never a truncated archive.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from tempfile import SpooledTemporaryFile
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

import anyio
import anyio.to_thread
from exar.helpers import is_partial
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse

from ..aio import both
from ..config import settings
from ..db.conversations import (
    OwnedConversation,
    load_conversation,
    load_conversation_summary,
    owned_conversations,
)
from ..db.memory import load_memory
from ..db.users import load_preferences
from ..delegations import TASKS_FOLDER
from ..shared.tree import tree
from ..shared.zips import build_zip, write_file
from ..skills import library
from ..store import User, UserScope
from ..tmp import TMP_FOLDER
from ..transparency import sign_provenance
from ..types import (
    ConversationArchive,
    InstructionsSnapshot,
    Preferences,
    ServerConversation,
)
from .turns import ui_id
from .vercel import dump_transcript

__all__ = [
    "DATABASE",
    "ExportPart",
    "ExportSources",
    "build_export",
    "conversation_archive",
    "export_filename",
    "generated_ids",
    "instruction_snapshots",
]


class ExportPart(StrEnum):
    """A part of what a person owns, exported on its own or with the others."""

    DOCUMENTS = "documents"
    CONVERSATIONS = "conversations"
    MEMORY = "memory"
    SKILLS = "skills"
    PREFERENCES = "preferences"


type _Members = Mapping[str, Path | str]
"""The members of an archive by name, a file to copy or a text to write."""


def instruction_snapshots(
    messages: Sequence[ModelMessage],
) -> list[InstructionsSnapshot]:
    """Group *messages* by the system prompt each was sent under, by their UI message ids.

    pydantic-ai stamps the fully composed prompt (agent-level blocks plus every
    live capability's) onto each
    ``ModelRequest`` it sends, and that survives into the stored history, so the
    prompts are read back here rather than recomposed, since recomposing would
    describe today's settings, not the ones the turn actually ran under.
    Consecutive messages sharing a prompt collapse into one snapshot.
    """
    snapshots: list[InstructionsSnapshot] = []

    for message in messages:
        if (
            not isinstance(message, ModelRequest)
            or not message.instructions
            or (message_id := ui_id(message)) is None
        ):
            continue

        text = message.instructions

        if snapshots and snapshots[-1].text == text:
            if message_id not in snapshots[-1].message_ids:
                snapshots[-1].message_ids.append(message_id)
        else:
            snapshots.append(InstructionsSnapshot(message_ids=[message_id], text=text))

    return snapshots


def generated_ids(messages: Sequence[ModelMessage]) -> set[str]:
    """Return the UI ids whose responses all come from a model run, which sets ``model_name``.

    No import sets it, since a UI message has no field for it, so an imported
    reply is never among them.
    """
    generated: set[str] = set()
    unknown: set[str] = set()

    for message in messages:
        if (
            not isinstance(message, ModelResponse)
            or (message_id := ui_id(message)) is None
        ):
            continue

        if message.model_name:
            generated.add(message_id)
        else:
            unknown.add(message_id)

    return generated - unknown


async def conversation_archive(
    conversation: OwnedConversation,
) -> ConversationArchive | None:
    """The archive of *conversation*'s active history, ``None`` once it is gone.

    Its ``backend`` half carries the persisted messages and the system prompts
    they ran under, while ``frontend`` is left unset, since no browser state
    speaks for it here.  Its provenance signs the messages the deployment
    generated (:func:`generated_ids`), so none for a history that holds only imports.
    """
    summary, loaded = await both(
        load_conversation_summary(conversation), load_conversation(conversation)
    )

    if summary is None or loaded is None:
        return None

    conversation_id = str(summary.id)
    server = ServerConversation(
        id=conversation_id,
        title=summary.title,
        messages=dump_transcript(loaded.messages, loaded.deferred_tool_requests),
        instructions=instruction_snapshots(loaded.messages),
    )

    # Signed metadata is the machine-readable marking a container format
    # carries (Code of Practice, Sub-measure 1.1.1).  It vouches only for what
    # this deployment generated, never for an imported message.
    if settings.transparency is not None:
        server = server.model_copy(
            update={
                "provenance": sign_provenance(
                    settings.transparency,
                    conversation_id,
                    server.messages,
                    generated_ids(loaded.messages),
                )
            }
        )

    return ConversationArchive(backend=server)


def _files(root: Path, prefix: str) -> dict[str, Path]:
    """The regular files below *root* by their path below *prefix*, partial writes and symlinks left out.  Blocking."""
    return {
        f"{prefix}/{path.relative_to(root).as_posix()}": path
        for path in sorted(tree(root))
        if not path.is_symlink() and path.is_file() and not is_partial(path.name)
    }


@dataclass(frozen=True, slots=True)
class ExportSources:
    """Where an export reads what the database keeps of a person, the database by default."""

    conversations: Callable[[User], Awaitable[Sequence[OwnedConversation]]] = (
        owned_conversations
    )
    archive: Callable[[OwnedConversation], Awaitable[ConversationArchive | None]] = (
        conversation_archive
    )
    memory: Callable[[User], Awaitable[str | None]] = load_memory
    preferences: Callable[[str], Awaitable[Mapping[str, Any]]] = load_preferences


DATABASE = ExportSources()
"""The sources reading the database."""


async def _conversations(user: User, sources: ExportSources) -> dict[str, Path | str]:
    members: dict[str, Path | str] = {}

    # One at a time, so a long history never holds many connections of the pool.
    for conversation in await sources.conversations(user):
        archive = await sources.archive(conversation)

        if archive is None:
            continue

        prefix = f"{ExportPart.CONVERSATIONS}/{conversation.id}"
        members[f"{prefix}.json"] = archive.model_dump_json(indent=2)
        folder = conversation.folder(settings.data_dir)

        for name in (TMP_FOLDER, TASKS_FOLDER):
            members |= await anyio.to_thread.run_sync(
                _files, folder / name, f"{prefix}/{name}", abandon_on_cancel=True
            )

    return members


async def _members(user: User, part: ExportPart, sources: ExportSources) -> _Members:
    scope = UserScope(user.id)

    match part:
        case ExportPart.DOCUMENTS:
            return await anyio.to_thread.run_sync(
                _files, user.home.path, part, abandon_on_cancel=True
            )
        case ExportPart.CONVERSATIONS:
            return await _conversations(user, sources)
        case ExportPart.MEMORY:
            memory = await sources.memory(user)

            return {} if memory is None else {"memory.md": memory}
        case ExportPart.SKILLS:
            return await anyio.to_thread.run_sync(
                _files, library(scope).path, part, abandon_on_cancel=True
            )
        case ExportPart.PREFERENCES:
            preferences = Preferences.stored(await sources.preferences(user.id))

            return {"preferences.json": preferences.model_dump_json(indent=2)}


def _write(members: _Members, archive: ZipFile) -> None:
    for name, member in members.items():
        if isinstance(member, str):
            archive.writestr(name, member)
            continue

        # A file removed since it was listed, such as an evicted tool result, is no longer the user's.
        with suppress(FileNotFoundError):
            write_file(archive, member, name)


async def build_export(
    user: User, parts: Collection[ExportPart], sources: ExportSources = DATABASE
) -> SpooledTemporaryFile[bytes]:
    """The ZIP archive of the *parts* of what *user* owns read from *sources*, rewound for reading.

    Raises:
        AccessDenied: For a service principal, which owns nothing.
    """
    user.require_person()
    members: dict[str, Path | str] = {}

    for part in ExportPart:
        if part in parts:
            members |= await _members(user, part, sources)

    return await anyio.to_thread.run_sync(
        build_zip, partial(_write, members), ZIP_DEFLATED
    )


def export_filename(parts: Collection[ExportPart]) -> str:
    """The name of the archive of *parts*, after the part when it is one."""
    match list(parts):
        case [part]:
            return f"hivegent-{part}.zip"
        case _:
            return "hivegent-export.zip"
