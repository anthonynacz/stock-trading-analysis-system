"""user_preferences.money_rules

The owner's own limits for the scoreboard and the trade check (services/scoreboard.DEFAULT_RULES): account size, money
set aside for options, loss per trade, open trades, buy/sell gap, broker fees. NULL = the defaults.

Idempotent, like the revisions before it.

Revision ID: f7c1d9e4a230
Revises: e8b3c5d17f20
Create Date: 2026-12-27 17:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'f7c1d9e4a230'
down_revision: Union[str, Sequence[str], None] = 'e8b3c5d17f20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE user_preferences ADD COLUMN IF NOT EXISTS money_rules JSON")


def downgrade() -> None:
    pass
