"""fmp_usage

Requests and bytes downloaded from FMP per UTC day and use (radar/fmp_usage.py), against the plan's 20 GB over 30 days.
Written by the backend and the radar.

Idempotent, like the revisions before it.

Revision ID: b3f8d1c6e742
Revises: a9e3c7d2f518
Create Date: 2026-12-31 09:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'b3f8d1c6e742'
down_revision: Union[str, Sequence[str], None] = 'a9e3c7d2f518'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS fmp_usage (
            day DATE NOT NULL,
            use VARCHAR(32) NOT NULL,
            requests BIGINT NOT NULL,
            bytes BIGINT NOT NULL,
            wire_bytes BIGINT NOT NULL,
            PRIMARY KEY (day, use)
        )
    """)


def downgrade() -> None:
    # Nothing is dropped: the table is harmless to older code.
    pass
