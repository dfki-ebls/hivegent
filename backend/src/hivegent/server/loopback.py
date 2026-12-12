"""Keep the development server to loopback callers, since each of them acts as the development user."""

from fastapi import Request
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from ..security import is_loopback
from ..shared.l10n import Localized
from .problems import handle_problem

__all__ = ["LoopbackOnly"]

_NOT_LOOPBACK = Localized(
    en="The development server only answers loopback hosts and origins.",
    de="Der Entwicklungsserver antwortet nur Loopback-Hosts und -Ursprüngen.",
)


class LoopbackOnly:
    """ASGI middleware refusing a request whose ``Host`` or ``Origin`` is no loopback address.

    ``hivegent dev`` acts as the development user for every request, so neither
    a page of another site posting to it nor one whose name was rebound to
    loopback may reach it.  A request without an ``Origin``, from a tool
    rather than a page, passes on its host alone.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap *app*."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the wrapped app for a loopback caller, refuse anyone else with 403."""
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            origin = headers.get("origin")

            if not is_loopback(f"//{headers.get('host', '')}") or (
                origin is not None and not is_loopback(origin)
            ):
                response = await handle_problem(
                    Request(scope), HTTPException(403, _NOT_LOOPBACK.current)
                )
                await response(scope, receive, send)

                return

        await self.app(scope, receive, send)
