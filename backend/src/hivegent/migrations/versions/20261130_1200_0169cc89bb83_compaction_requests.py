"""compaction requests

A summary is stored as the request holding its provider-less ``CompactionPart``,
as pydantic-ai's compaction hook makes it, rather than as a response holding it.
Only the payload changes, so every message keeps its id and place in the tree.

Revision ID: 0169cc89bb83
Revises: 7293f92bc96d
Create Date: 2026-11-30 12:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0169cc89bb83"
down_revision: str | Sequence[str] | None = "7293f92bc96d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# A message of one or more parts that are all summaries without a provider,
# the containment test first, since it rules out almost every message cheaply.
_SUMMARY_ONLY = """
    payload -> 'parts' @> '[{"part_kind": "compaction"}]'
    AND NOT EXISTS (
        SELECT FROM jsonb_array_elements(payload -> 'parts') AS part
        WHERE part ->> 'part_kind' <> 'compaction'
        OR coalesce(jsonb_typeof(part -> 'provider_name'), 'null') <> 'null'
    )
"""


def _rewrite(source: str, target: str, timestamp: str) -> None:
    """Rewrite the summary-only messages of kind *source* as kind *target*, with what both kinds share."""
    op.execute(
        sa.text(f"""
            UPDATE messages SET payload = jsonb_build_object(
                'kind', '{target}',
                'parts', payload -> 'parts',
                'timestamp', {timestamp},
                'run_id', payload -> 'run_id',
                'conversation_id', payload -> 'conversation_id',
                'metadata', payload -> 'metadata'
            )
            WHERE payload ->> 'kind' = '{source}' AND {_SUMMARY_ONLY}
        """)
    )


def upgrade() -> None:
    _rewrite("response", "request", "payload -> 'timestamp'")


def downgrade() -> None:
    # A response requires a timestamp, which a request may lack.
    _rewrite(
        "request",
        "response",
        "coalesce(nullif(payload -> 'timestamp', 'null'), to_jsonb(created_at))",
    )
