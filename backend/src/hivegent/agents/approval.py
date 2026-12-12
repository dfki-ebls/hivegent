"""What a call waits for the user with, and the note a user attaches to an approved one.

A call waits by raising :func:`ask`, whose metadata is the changeset summary a
write would make, the one detail the client renders.  Every other call the host
policy asks about (``agents/policy.py``) waits by the ``ApprovalRequired``
that ``guards.HOST_GATE`` raises before it runs, with no metadata.

A denial already reaches the model as the refusal it reads in place of a result
(``ToolDenied.message``), but an approval has no text of its own: the call just
runs.  The chat adapter therefore hands an approval's note to the call as its
``DeferredToolResults.metadata`` entry under :data:`APPROVAL_NOTE`, which
pydantic-ai exposes to the run as ``RunContext.tool_call_metadata``, and
:class:`ApprovalNotes` appends it to the tool's return.  The note is then part
of the stored result, so the model reads it on the continuation and on every
later turn that replays the history.

Chat and MCP carry the workspace approval back in trusted tool call metadata.
The commit consumes it and compares its fingerprint under the workspace locks.

Not ``ToolReturn.content``: pydantic-ai sends that as a separate
``UserPromptPart``, which would be stored as a user turn nobody typed and
shown as one.  The note rides the return value instead, appended after
the `ToolOutputLimits` of pydantic-ai-harness bounded it, which
:meth:`ApprovalNotes.get_ordering` declares.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from time import time
from typing import Any, NoReturn
from uuid import uuid4

from exar.pydantic_ai.guards import with_note
from pydantic import TypeAdapter, ValidationError
from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering
from pydantic_ai.exceptions import ApprovalRequired
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import RunContext, ToolDefinition
from pydantic_ai_harness import ToolOutputLimits
from pydantic_core import to_jsonable_python

from ..tools.changes import ChangesetSummary, WriteApproval

__all__ = [
    "APPROVAL_NOTE",
    "APPROVED_CHANGES",
    "ApprovalNotes",
    "approval_metadata",
    "approval_note_text",
    "approved_changes",
    "ask",
]

APPROVAL_NOTE = "approval_note"
"""The key of the user's note in the ``DeferredToolResults.metadata`` of an approved call."""


APPROVED_CHANGES = "approved_changes"
"""The workspace approval in the metadata of an approved call."""

_APPROVAL = TypeAdapter(WriteApproval)
_APPROVAL_SECONDS = 24 * 60 * 60


def approval_metadata(metadata: object) -> dict[str, object]:
    """Carry the workspace approval from the original question into its reply."""
    if isinstance(metadata, Mapping) and APPROVED_CHANGES in metadata:
        return {APPROVED_CHANGES: metadata[APPROVED_CHANGES]}

    return {}


def approved_changes[D](ctx: RunContext[D]) -> WriteApproval | None:
    """Read the workspace approval carried by this approved tool call."""
    metadata = ctx.tool_call_metadata

    if not ctx.tool_call_approved or not isinstance(metadata, Mapping):
        return None

    try:
        approval = _APPROVAL.validate_python(metadata.get(APPROVED_CHANGES))
    except ValidationError:
        return None

    return approval if approval.expires_at > time() else None


def ask(summary: ChangesetSummary) -> NoReturn:
    """Wait for the user's answer, showing the changeset *summary* where there is one."""
    approval = WriteApproval(
        uuid4(), int(time()) + _APPROVAL_SECONDS, summary.fingerprint
    )
    raise ApprovalRequired(
        {**to_jsonable_python(summary), APPROVED_CHANGES: to_jsonable_python(approval)}
    )


def approval_note_text(note: str) -> str:
    """Render *note* as the line appended to the approved call's result.

    >>> approval_note_text("Keep the old file.")
    'Note from the user who approved this call: Keep the old file.'
    """
    return f"Note from the user who approved this call: {note}"


@dataclass(slots=True)
class ApprovalNotes(AbstractCapability[Any]):
    """Append the user's approval note to the result of the call it approved."""

    def get_ordering(self) -> CapabilityOrdering:
        """Wrap the spill, so the note joins the bounded return and is never cut off.

        An ``after_tool_execute`` hook of an outer capability runs after the
        inner ones have, and pydantic-ai sorts the agent's capabilities and the
        run's as one list, so this holds with the spill on the agent.
        """
        return CapabilityOrdering(wraps=[ToolOutputLimits])

    async def after_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        result: Any,
    ) -> Any:
        """Add the note to the LLM-facing return, keeping the structured metadata."""
        metadata = ctx.tool_call_metadata
        note = metadata.get(APPROVAL_NOTE) if isinstance(metadata, dict) else None

        if not isinstance(note, str) or not note:
            return result

        return with_note(result, approval_note_text(note))
