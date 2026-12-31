"""radar_context_cache

The parts of the radar's market context that rarely change (radar/context.py): the earnings calendar once a day, analyst
actions and float per ticker hourly.

Idempotent, like the revisions before it.

Revision ID: a9e3c7d2f518
Revises: f7c1d9e4a230
Create Date: 2026-12-31 09:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'a9e3c7d2f518'
down_revision: Union[str, Sequence[str], None] = 'f7c1d9e4a230'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS radar_context_cache (
            key VARCHAR(40) PRIMARY KEY,
            doc JSON NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL
        )
    """)


def downgrade() -> None:
    # Nothing is dropped: the table is harmless to older code.
    pass
