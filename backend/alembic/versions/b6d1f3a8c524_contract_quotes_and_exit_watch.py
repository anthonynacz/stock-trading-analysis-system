"""contract quotes and exit watch

- suggested_options: the quote behind each suggested contract (bid, ask, basis, source, time) and the next
  earnings date when it falls before the expiry.
- positions.peak_price / peak_at: the best option price since the position is followed (services/exit_watch.py).

Idempotent (ADD COLUMN IF NOT EXISTS) so it co-exists with Base.metadata.create_all() on fresh databases.

Revision ID: b6d1f3a8c524
Revises: f2b8c4d6a913
Create Date: 2026-12-25 13:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'b6d1f3a8c524'
down_revision: Union[str, Sequence[str], None] = 'f2b8c4d6a913'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for col in ("bid NUMERIC(10, 2)", "ask NUMERIC(10, 2)", "price_basis VARCHAR(10)", "quote_source VARCHAR(20)",
                "quote_at TIMESTAMPTZ", "earnings_date DATE"):
        op.execute(f"ALTER TABLE suggested_options ADD COLUMN IF NOT EXISTS {col}")
    for col in ("peak_price NUMERIC(10, 2)", "peak_at TIMESTAMPTZ"):
        op.execute(f"ALTER TABLE positions ADD COLUMN IF NOT EXISTS {col}")


def downgrade() -> None:
    # Nothing is dropped: the columns are harmless to older code, and a later upgrade re-uses them.
    pass
