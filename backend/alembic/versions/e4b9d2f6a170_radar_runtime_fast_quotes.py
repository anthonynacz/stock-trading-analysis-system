"""radar_runtime_fast_quotes

radar_runtime.fast_quotes: the fast stock-price overlay of the radar page
(radar/live.py): every ~2 minutes between scans, the latest FMP quote of each
radar name and mover and a short ring of recent prices (the 2 / 4 minute
moves). Display only: the engine never reads it.

Idempotent ADD COLUMN IF NOT EXISTS so it co-exists with
Base.metadata.create_all() on fresh DBs.

Revision ID: e4b9d2f6a170
Revises: a5c3e8d1f247
Create Date: 2026-12-04 18:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'e4b9d2f6a170'
down_revision: Union[str, Sequence[str], None] = 'a5c3e8d1f247'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE radar_runtime ADD COLUMN IF NOT EXISTS fast_quotes JSON")


def downgrade() -> None:
    # Nothing is dropped on downgrade: the column is harmless to older code,
    # and a later upgrade re-uses it (ADD COLUMN IF NOT EXISTS).
    pass
