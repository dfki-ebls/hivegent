"""What every start and every host command running alone do before they touch the data."""

from .db import apply_migrations, verify_schema
from .workspace import recover_changesets

__all__ = ["prepare_data"]


async def prepare_data() -> None:
    """Settle the workspace changes a crashed server left, then bring the schema to the latest revision and verify it.

    Called only while no server runs on the database (:func:`hivegent.db.engine.serving`).

    Raises:
        RuntimeError: When the schema differs from the models.
    """
    await recover_changesets()
    await apply_migrations()
    await verify_schema()
