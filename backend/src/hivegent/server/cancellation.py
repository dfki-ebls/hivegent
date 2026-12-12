"""Cancel non-streaming handler work when the HTTP client disconnects.

Streaming responses already detect disconnect natively (sse-starlette
and Starlette's ``StreamingResponse``).  Plain ``POST`` / ``GET``
handlers that await a single long LLM call do not.  :func:`run_until_disconnect`
runs a push-based watcher beside the work that blocks on ``request.receive()``
and cancels the work on ``http.disconnect``.
"""

import logging
from collections.abc import Awaitable

import anyio
from exar.helpers import task_group
from fastapi import Request

__all__ = ["run_until_disconnect"]

logger = logging.getLogger(__name__)


async def _cancel_on_disconnect(request: Request, scope: anyio.CancelScope) -> None:
    """Cancel *scope* once the ASGI server delivers ``http.disconnect``.

    Push-based: blocks on ``request.receive()`` rather than polling.
    Tolerates ``receive()`` raising (some transports throw when the
    channel has already been torn down).  It logs and exits so the failure
    does not silently mask the wrapped result.
    """
    while True:
        try:
            message = await request.receive()
        except Exception:
            logger.warning(
                "receive() failed; disconnect watcher exiting",
                exc_info=True,
            )
            return

        if message["type"] == "http.disconnect":
            scope.cancel()
            return


async def run_until_disconnect[T](request: Request, work: Awaitable[T]) -> T:
    """Await *work*, cancelling it if the HTTP client disconnects.

    Use inside non-streaming handlers where a long LLM call (or DNS
    pre-flight, or buffered upload read) would otherwise keep running
    after the client aborts, which then unwind as a cancelled request does.
    """
    async with task_group() as group:
        _ = group.start_soon(_cancel_on_disconnect, request, group.cancel_scope)
        result = await work
        group.cancel()

        return result

    # Only a disconnect ends the group without a result.
    raise anyio.get_cancelled_exc_class()
