"""The engines split pooled queries from the connections that hold locks."""

from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy.pool import NullPool, QueuePool

from hivegent.config.infra import DatabaseSettings
from hivegent.db import engine
from tests.conftest import Configure


@pytest.fixture(autouse=True)
def _engines(configure: Configure) -> None:
    """Point the engines at a URL nothing connects to."""
    configure(
        db=DatabaseSettings(
            url=SecretStr("postgresql+psycopg://hivegent@localhost/hivegent"),
            pool_size=3,
            max_overflow=2,
            pool_timeout_seconds=4.0,
        )
    )


async def test_locks_take_no_slot_of_the_configured_pool() -> None:
    async with engine.engine_lifespan():
        pool = engine.get_engine().pool

        assert isinstance(pool, QueuePool)
        assert (pool.size(), pool._max_overflow, pool.timeout()) == (3, 2, 4.0)
        assert isinstance(engine._shared.get().locks.pool, NullPool)


def test_the_engines_exist_only_inside_the_lifespan() -> None:
    with pytest.raises(RuntimeError, match="lifespan"):
        engine.get_engine()


def test_volume_lock_refuses_a_second_owner_until_released(
    data_dir: Path,
) -> None:
    with (
        engine._lock_volume(),
        pytest.raises(engine.ServerRunning, match="using this data volume"),
        engine._lock_volume(),
    ):
        pytest.fail("A second owner obtained the volume lock.")

    with engine._lock_volume():
        pass
