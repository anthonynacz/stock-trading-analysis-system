"""market_news_origin

market_news.provider / kind / is_extra: where a news row came from. The store-only extras step
(services/news_extras.py) stores FMP stock news, press releases and SEC filings with is_extra = true; every
live reader and the read-only studies keep to is_extra = false (db/news_sets.py).

Existing rows become the legacy set: kind 'news' and is_extra false through the column defaults (Postgres 11+
adds a NOT NULL column with a constant default without rewriting the table). provider is backfilled only where
it is knowable: a source_url on finnhub.io can only have come from Finnhub; everything else stays NULL
(unknown). The backfill runs in id ranges of BATCH rows.

Idempotent: each column and the index are added only when missing, so it co-exists with
Base.metadata.create_all() on fresh databases and runs on SQLite in tests.

Revision ID: f2b8c4d6a913
Revises: c3d8f1a6b402
Create Date: 2026-12-18 12:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'f2b8c4d6a913'
down_revision: Union[str, Sequence[str], None] = 'c3d8f1a6b402'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BATCH = 10_000
FINNHUB_URL = "https://finnhub.io/%"
INDEX = "ix_news_extra_kind_published"


def upgrade() -> None:
    columns = (
        sa.Column("provider", sa.String(16), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False, server_default="news"),
        sa.Column("is_extra", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    offline = bool(getattr(op.get_context(), "as_sql", False))   # `alembic upgrade --sql`
    if offline:
        existing: set[str] = set()
    else:
        existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("market_news")}
    for col in columns:
        if col.name not in existing:
            op.add_column("market_news", col)
    op.execute(f"CREATE INDEX IF NOT EXISTS {INDEX} ON market_news (is_extra, kind, published_at)")

    update = ("UPDATE market_news SET provider = 'finnhub' WHERE provider IS NULL "
              f"AND source_url LIKE '{FINNHUB_URL}'")
    if offline:
        op.execute(update)
        return
    bind = op.get_bind()
    lo, hi = bind.execute(sa.text("SELECT MIN(id), MAX(id) FROM market_news")).one()
    if lo is None:
        return
    start = int(lo)
    while start <= int(hi):
        bind.execute(sa.text(update + " AND id >= :a AND id < :b"), {"a": start, "b": start + BATCH})
        start += BATCH


def downgrade() -> None:
    op.execute(f"DROP INDEX IF EXISTS {INDEX}")
    # Extras are not part of the schema before this revision: drop them with the columns.
    op.execute("DELETE FROM market_news WHERE is_extra")
    for name in ("is_extra", "kind", "provider"):
        op.drop_column("market_news", name)
