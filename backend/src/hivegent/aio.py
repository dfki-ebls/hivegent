"""The async plumbing anyio and exar leave to the app: awaiting two calls at once, and tasks that outlive the request starting them.

A turn, a job, or the delegated tasks of a conversation run apart from the
request that started them, so each is a task of a group the lifespan holds
open (`background`), whose handle a later request cancels and awaits.
"""

import logging
import math
from collections.abc import AsyncGenerator, Awaitable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import anyio
from anyio import TaskHandle
from anyio.abc import TaskGroup
from exar.helpers import task_group

__all__ = ["Tasks", "background", "both"]

logger = logging.getLogger(__name__)


async def both[A, B](
    first: Awaitable[A], second: Coroutine[Any, Any, B], /
) -> tuple[A, B]:
    """The results of two awaitables awaited at once, the first error cancelling the other and raising as itself.

    Examples:
        >>> async def double(value: int) -> int:
        ...     return 2 * value
        >>> anyio.run(lambda: both(double(1), double(2)))
        (2, 4)
    """
    async with task_group() as group:
        later = group.create_task(second)
        result = await first

    return result, later.return_value


@dataclass(slots=True, eq=False)
class Tasks:
    """A task group that starts tasks from any task, such as a request, while `open` holds it."""

    _group: TaskGroup | None = None

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[None]:
        """Run the tasks started meanwhile, cancelling those left on exit and returning once each unwound."""
        async with task_group() as group:
            self._group = group

            try:
                yield
            finally:
                self._group = None
                group.cancel()

    def start(self, work: Coroutine[Any, Any, None]) -> TaskHandle[None]:
        """Start *work* in the context of the caller, whose error, a cancel not its own included, is logged and ends only its task.

        Raises:
            RuntimeError: If the group is not open.
        """
        if self._group is None:
            work.close()

            raise RuntimeError("The task group is not open")

        return self._group.create_task(_logged(work))


async def _logged(work: Awaitable[None]) -> None:
    try:
        await work
    except anyio.get_cancelled_exc_class():
        # Only a cancel of this task ends it as a cancel, since a stray one would cancel the group and its host.
        if anyio.current_effective_deadline() == -math.inf:
            raise

        logger.exception("A background task was cancelled by something else")
    except Exception:
        logger.exception("A background task failed")


background = Tasks()
"""The tasks of this process that outlive the request starting them, open while the lifespan is."""
