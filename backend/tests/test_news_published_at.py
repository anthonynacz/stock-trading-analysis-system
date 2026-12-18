"""What `market_news.published_at` is stored for each news source's timestamp format.

FMP's `publishedDate` is US/Eastern wall time without an offset ("2026-12-17 14:30:00" = 19:30 UTC). Before the
fix it was stored as a naive 14:30, which the database (session time zone UTC) takes as 14:30 UTC: 5 hours early
in winter, 4 in summer. These tests run the real FMP fallback (`DataSourceClient.get_news` with Finnhub empty)
into the real `NewsScanner.scan_news`.
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from config import settings
from services.news_scanner import NewsScanner
from tests.test_news_scanner_cache import _FakeResult, _FakeSession
from utils.data_sources import DataSourceClient

UTC = timezone.utc


def _fmp_item(published: str, url: str = "https://www.example-wire.com/a/1") -> dict:
    """The shape of an /api/v3/stock_news row."""
    return {
        "symbol": "AAPL",
        "publishedDate": published,
        "title": "Apple supplier lifts outlook on strong iPhone demand",
        "image": "https://cdn.example-wire.com/a/1.jpg",
        "site": "example-wire.com",
        "text": "The supplier raised its quarterly revenue forecast.",
        "url": url,
    }


def _client(fmp_rows: list[dict], monkeypatch) -> DataSourceClient:
    """A client whose Finnhub answer is empty, so get_news falls through to FMP."""
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-fmp-key")
    client = DataSourceClient.__new__(DataSourceClient)   # no httpx client
    client._cache = {}
    client._finnhub_get = MagicMock(return_value=[])
    client._fmp_get = MagicMock(return_value=fmp_rows)
    client._newsapi_get = MagicMock(return_value={"articles": []})
    return client


async def _stored(client: DataSourceClient) -> list:
    session = _FakeSession(results=[_FakeResult([]), _FakeResult([])])
    scanner = NewsScanner(session, client)
    with patch("services.news_scanner.score_batch", side_effect=lambda texts: [0.1] * len(texts)):
        await scanner.scan_news(["AAPL"], {"AAPL": "Apple Inc"})
    return [row for row in session.added if row.ticker == "AAPL"]


@pytest.mark.asyncio
async def test_fmp_winter_time_is_stored_as_utc(monkeypatch):
    rows = await _stored(_client([_fmp_item("2026-12-17 14:30:00")], monkeypatch))
    assert len(rows) == 1
    stored = rows[0].published_at
    assert stored.tzinfo is not None, f"stored naive {stored!r}: the database would read it as UTC"
    assert stored == datetime(2026, 12, 17, 19, 30, tzinfo=UTC)      # EST = UTC-5


@pytest.mark.asyncio
async def test_fmp_summer_time_is_stored_as_utc(monkeypatch):
    rows = await _stored(_client([_fmp_item("2026-07-15 09:45:00")], monkeypatch))
    assert rows[0].published_at == datetime(2026, 7, 15, 13, 45, tzinfo=UTC)   # EDT = UTC-4


@pytest.mark.asyncio
async def test_fmp_explicit_offset_and_z_are_respected(monkeypatch):
    rows = await _stored(_client([
        _fmp_item("2026-12-17T14:30:00Z", url="https://www.example-wire.com/a/z"),
        _fmp_item("2026-12-17T14:30:00+01:00", url="https://www.example-wire.com/a/offset"),
        _fmp_item("2026-12-17T14:30:00.000Z", url="https://www.example-wire.com/a/ms"),
        _fmp_item("2026-12-17T14:30:00-08:00", url="https://www.example-wire.com/a/west"),
    ], monkeypatch))
    by_url = {r.source_url.rsplit("/", 1)[1]: r.published_at for r in rows}
    assert by_url["z"] == datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    assert by_url["offset"] == datetime(2026, 12, 17, 13, 30, tzinfo=UTC)
    assert by_url["ms"] == datetime(2026, 12, 17, 14, 30, tzinfo=UTC)
    assert by_url["west"] == datetime(2026, 12, 17, 22, 30, tzinfo=UTC)


@pytest.mark.asyncio
async def test_fmp_unparseable_time_is_stored_as_none(monkeypatch):
    rows = await _stored(_client([_fmp_item("yesterday afternoon")], monkeypatch))
    assert rows[0].published_at is None


def test_other_sources_keep_their_meaning():
    """Finnhub sends epoch seconds and NewsAPI ISO with Z: both already UTC, now explicitly so."""
    parse = NewsScanner._parse_datetime
    assert parse(1797535800) == datetime.fromtimestamp(1797535800, tz=UTC)
    assert parse("2026-12-17T19:30:00Z") == datetime(2026, 12, 17, 19, 30, tzinfo=UTC)
    assert parse("2026-12-17T14:30:00-05:00") == datetime(2026, 12, 17, 19, 30, tzinfo=UTC)
    # A naive string from a non-FMP source is what the database assumed before: UTC.
    assert parse("2026-12-17 19:30:00") == datetime(2026, 12, 17, 19, 30, tzinfo=UTC)
    assert parse("2026-12-17 19:30:00").tzinfo is not None
    assert parse(None) is None and parse("") is None
