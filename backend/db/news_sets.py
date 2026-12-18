"""Which `market_news` rows a reader may see.

The *legacy set* is what the news phase stores through its Finnhub -> FMP -> NewsAPI chain: every row stored
before 2026-12-18 and every row the chain stores since. Rows stored by the store-only extras step
(`services/news_extras.py`: FMP stock news, press releases and SEC filings) carry `is_extra = true` and exist
for offline studies only.

Every reader of `market_news` / `news_ticker_relevance` in the live app (recommendation engine, intraday rescore,
Dashboard, alerts, Research, Charts, reports, discovery) and the two read-only studies filter with
`legacy_news()`. A query on `news_ticker_relevance` alone must join `market_news` to apply it.
`tests/test_news_extras.py` fails when an extra row reaches any of them.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import false, true

from db.models import MarketNews

KIND_NEWS, KIND_PRESS, KIND_FILING = "news", "press_release", "filing"
KINDS = (KIND_NEWS, KIND_PRESS, KIND_FILING)


def legacy_news(table: Any = None):
    """WHERE clause: the rows the live app sees (is_extra = false). `table`: a Core table or alias of
    market_news (the studies use `MarketNews.__table__`); default the ORM class."""
    col = MarketNews.is_extra if table is None else table.c.is_extra
    return col == false()


def extra_news(table: Any = None, kind: str | None = None, provider: str | None = None):
    """WHERE clause for the extras, optionally by kind and provider (for later studies)."""
    t = MarketNews if table is None else table.c
    clause = t.is_extra == true()
    if kind is not None:
        clause = clause & (t.kind == kind)
    if provider is not None:
        clause = clause & (t.provider == provider)
    return clause
