"""marketdata_ondemand

MarketData.app for the backend's on-demand option menus (utils/marketdata_options.py):
- marketdata_budget: the backend's own credit budget and counters (one row, key "backend"); the radar keeps
  its budget in radar_runtime.option_feed and never writes this table.
- positions.price_source / price_basis / price_as_of: how an option position was marked (MarketData mid,
  MarketData last, Yahoo last trade, or a manual price).
- deep_options_analyses.quote_source, research_results.quote_source: where the chain's quotes came from.

Idempotent (CREATE TABLE / ADD COLUMN IF NOT EXISTS) so it co-exists with Base.metadata.create_all() on fresh
databases, like the radar and quant migrations.

Revision ID: a5c3e8d1f247
Revises: b7e2f4a9c618
Create Date: 2026-12-04 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'a5c3e8d1f247'
down_revision: Union[str, Sequence[str], None] = 'b7e2f4a9c618'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS marketdata_budget (
            key VARCHAR(32) NOT NULL,
            state JSON NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (key)
        )
    """)
    op.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS price_source VARCHAR(20)")
    op.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS price_basis VARCHAR(10)")
    op.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS price_as_of TIMESTAMPTZ")
    op.execute("ALTER TABLE deep_options_analyses ADD COLUMN IF NOT EXISTS quote_source JSON")
    op.execute("ALTER TABLE research_results ADD COLUMN IF NOT EXISTS quote_source JSON")


def downgrade() -> None:
    # Nothing is dropped: the columns and the table are harmless to older code, and a later upgrade re-uses
    # them (IF NOT EXISTS).
    pass
