"""Tests for the ownership of lifespan resources."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import anyio
import pytest

from hivegent.aio import Tasks
from hivegent.lifespan import LifespanResource


async def test_lifespan_reserves_ownership_before_resource_startup() -> None:
    """A second owner is rejected while the first is still opening its resource, which opens once."""
    opening = anyio.Event()
    release = anyio.Event()
    opened: list[bool] = []

    @asynccontextmanager
    async def open_resource() -> AsyncGenerator[object]:
        opened.append(True)
        opening.set()
        await release.wait()
        yield object()

    holder = LifespanResource("Test resource", open_resource)

    async def enter() -> None:
        async with holder.lifespan():
            pass

    async with anyio.create_task_group() as group:
        _ = group.start_soon(enter)
        await opening.wait()

        with pytest.raises(RuntimeError):
            await enter()

        release.set()

    assert opened == [True]


async def test_background_task_contains_a_stray_cancel() -> None:
    """A task ending with a cancel not its own ends alone, while a cancel of its handle still cancels it."""
    tasks = Tasks()

    async def stray() -> None:
        raise anyio.get_cancelled_exc_class()

    served: list[bool] = []

    async with tasks.open():
        strayed = tasks.start(stray())
        sleeper = tasks.start(anyio.sleep_forever())
        await strayed.wait()
        sleeper.cancel()
        await sleeper.wait()
        served.append(True)

    assert served == [True]
    assert strayed.status is strayed.Status.FINISHED
    assert sleeper.status is sleeper.Status.CANCELLED
