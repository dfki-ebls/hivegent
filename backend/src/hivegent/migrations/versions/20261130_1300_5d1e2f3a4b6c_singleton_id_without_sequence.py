"""singleton id without sequence

The ``application_settings`` row is always ``id = 1``, so its key needs no
``SERIAL`` sequence, whose presence Alembic logged on every schema check.

Revision ID: 5d1e2f3a4b6c
Revises: 0169cc89bb83
Create Date: 2026-11-30 13:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5d1e2f3a4b6c"
down_revision: str | Sequence[str] | None = "0169cc89bb83"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SEQUENCE = sa.Sequence("application_settings_id_seq")


def upgrade() -> None:
    op.alter_column("application_settings", "id", server_default=None)
    op.execute(sa.schema.DropSequence(_SEQUENCE))


def downgrade() -> None:
    op.execute(sa.schema.CreateSequence(_SEQUENCE))
    op.execute(
        "ALTER SEQUENCE application_settings_id_seq OWNED BY application_settings.id"
    )
    op.alter_column("application_settings", "id", server_default=_SEQUENCE.next_value())
