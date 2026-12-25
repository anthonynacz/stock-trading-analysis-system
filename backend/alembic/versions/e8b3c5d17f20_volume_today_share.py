"""options_snapshots.volume_today_share

Share of a reading's option volume that comes from contracts already traded that day (0 to 1). Before the open and in
the first minutes Yahoo still shows the previous session's volume; NULL = not known (older rows, MarketData chains).

Idempotent, like the revisions before it.

Revision ID: e8b3c5d17f20
Revises: d4a7e2c91b63
Create Date: 2026-12-25 17:05:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'e8b3c5d17f20'
down_revision: Union[str, Sequence[str], None] = 'd4a7e2c91b63'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE options_snapshots ADD COLUMN IF NOT EXISTS volume_today_share NUMERIC(4, 3)")


def downgrade() -> None:
    pass
