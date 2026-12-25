"""analyst_ratings.source

Where a rating came from. "yahoo" rows (firm, price targets, real publication time) are shown, never scored
(services/analyst_tracker.py: scored_only); NULL on rows stored before 2026-12-25, which came from the scored feeds.

Idempotent, like the revisions before it.

Revision ID: d4a7e2c91b63
Revises: b6d1f3a8c524
Create Date: 2026-12-25 17:00:00.000000
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'd4a7e2c91b63'
down_revision: Union[str, Sequence[str], None] = 'b6d1f3a8c524'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE analyst_ratings ADD COLUMN IF NOT EXISTS source VARCHAR(10)")


def downgrade() -> None:
    pass
