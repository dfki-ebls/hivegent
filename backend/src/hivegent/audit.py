"""Structured decisions for authorization and approval across the host."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from typing import Literal, LiteralString

from exar.typing import Decision, Effect
from opentelemetry.trace import format_trace_id, get_current_span
from pydantic_core import to_json

from .shared.text import sha256
from .store import AccessDenied, PrincipalKind

__all__ = ["AuditPrincipal", "AuditSurface", "ToolSurface", "audit", "audited"]

logger = logging.getLogger(__name__)
# Decisions are recorded whatever level the rest of the host logs at.
logger.setLevel(logging.INFO)

type AuditPrincipal = PrincipalKind | Literal["host", "anonymous"]
type ToolSurface = Literal["agent", "mcp", "debug"]
type AuditSurface = ToolSurface | Literal["rest", "job", "host"]


def audit(
    event: Literal["authorization", "approval"],
    decision: Decision,
    *,
    surface: AuditSurface,
    principal: AuditPrincipal,
    operation: LiteralString,
    effect: Effect | None = None,
    mode: LiteralString | None = None,
    tool_call_id: str | None = None,
) -> None:
    """Log the decision, hashing tool call IDs so a deferred reply can span traces."""
    fields: dict[str, str] = {
        "event": event,
        "decision": decision,
        "surface": surface,
        "principal": principal,
        "operation": operation,
    }

    if effect is not None:
        fields["effect"] = effect

    if mode is not None:
        fields["mode"] = mode

    if tool_call_id:
        fields["call_id"] = sha256(tool_call_id)[:24]

    span = get_current_span().get_span_context()

    if span.is_valid:
        fields["trace_id"] = format_trace_id(span.trace_id)

    logger.info(to_json(fields).decode(), extra=fields)


@contextmanager
def audited(
    surface: AuditSurface,
    principal: AuditPrincipal,
    operation: LiteralString,
    *,
    effect: Effect | None = None,
) -> Generator[None]:
    """Record a grant check as allowed, or as denied when it raises :class:`AccessDenied`."""
    try:
        yield
    except AccessDenied:
        audit(
            "authorization",
            "deny",
            surface=surface,
            principal=principal,
            operation=operation,
            effect=effect,
        )
        raise

    audit(
        "authorization",
        "allow",
        surface=surface,
        principal=principal,
        operation=operation,
        effect=effect,
    )
