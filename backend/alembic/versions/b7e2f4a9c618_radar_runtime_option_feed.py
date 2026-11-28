"""radar_runtime_option_feed

radar_runtime.option_feed: the MarketData option-chain feed of the radar's option
refresh (radar/marketdata.py): today's credits and the remaining budget, the
per-endpoint breakers and the last refresh's counts per source. Written only
while MARKETDATA_TOKEN is set; display and budgeting only.

Idempotent ADD COLUMN IF NOT EXISTS so it co-exists with
Base.metadata.create_all() on fresh DBs.

Revision ID: b7e2f4a9c618
Revises: c9e4b2a7d315
Create Date: 2026-11-28 18:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'b7e2f4a9c618'
down_revision: Union[str, Sequence[str], None] = 'c9e4b2a7d315'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE radar_runtime ADD COLUMN IF NOT EXISTS option_feed JSON")


def downgrade() -> None:
    # Nothing is dropped on downgrade: the column is harmless to older code,
    # and a later upgrade re-uses it (ADD COLUMN IF NOT EXISTS).
    pass
