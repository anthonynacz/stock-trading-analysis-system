"""radar_option_shadow

radar_option_shadow: the MarketData-vs-Yahoo study (radar/shadow.py, config.SOURCE_STUDY). One row per ticker
and full option refresh: the MarketData reading and a Yahoo reading of the same ticker taken right after it,
both slimmed like radar_option_history. Read by radar/source_compare.py only; pruned on write and by the
radar housekeeping's retention. Idempotent like the other radar migrations.

Revision ID: c3d8f1a6b402
Revises: e4b9d2f6a170
Create Date: 2026-12-04 21:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'c3d8f1a6b402'
down_revision: Union[str, Sequence[str], None] = 'e4b9d2f6a170'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS radar_option_shadow (
            id BIGSERIAL PRIMARY KEY,
            ticker VARCHAR(16) NOT NULL,
            as_of TIMESTAMPTZ NOT NULL,
            direction VARCHAR(4),
            tier VARCHAR(8),
            md JSON,
            yahoo JSON,
            CONSTRAINT uq_radar_option_shadow_ticker_as_of UNIQUE (ticker, as_of)
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_radar_option_shadow_as_of ON radar_option_shadow (as_of)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS radar_option_shadow")
