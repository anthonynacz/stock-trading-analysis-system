"""Store-only news extras (services/news_extras.py) and the legacy set every reader keeps to (db/news_sets.py).

The payload shapes follow FMP's v3 endpoints as the radar reads them (tests/radar/test_iv_context.py) and FMP's
documentation; they are not captured from the production key (none in this container)."""
from __future__ import annotations

import asyncio
import importlib.util
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, func, insert, inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from config import NEWS_EXTRAS
from db.models import (Base, DiscoveryCandidate, MarketNews, NewsTickerRelevance, Position, Recommendation, Sector, UniverseStock,
                       User, UserPreferences, Watchlist)
from db.news_sets import extra_news, legacy_news
from services import news_extras as nx

UTC = timezone.utc
BACKEND = Path(__file__).resolve().parents[1]
NOW = datetime.now(UTC).replace(microsecond=0)


# ---------------------------------------------------------------- fixtures: FMP payloads

def fmp_et(dt: datetime) -> str:
    """An FMP-style offset-less US/Eastern timestamp for a UTC instant."""
    from radar.calendar_nyse import ET
    return dt.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S")


def news_rows(sym="AAPL", n=3, start=None):
    start = start or NOW - timedelta(hours=1)
    return [{"symbol": sym, "publishedDate": fmp_et(start - timedelta(minutes=10 * i)),
             "title": f"Apple story {i}: iPhone demand", "image": "https://img/x.jpg", "site": "reuters.com",
             "text": f"{sym} shares moved after report {i}.", "url": f"https://www.reuters.com/{sym.lower()}-{i}"}
            for i in range(n)]


def press_rows(sym="AAPL", n=2):
    return [{"symbol": sym, "date": fmp_et(NOW - timedelta(hours=2 + i)),
             "title": f"Apple announces product {i}", "text": (f"{sym}. Cupertino, CA. " + "Lorem ipsum " * 400)}
            for i in range(n)]


def filing_rows(sym="AAPL", form="8-K"):
    return [{"symbol": sym, "fillingDate": "2026-12-17 00:00:00", "acceptedDate": "2026-12-17 16:30:12",
             "cik": "0000320193", "type": form,
             "link": f"https://www.sec.gov/Archives/edgar/data/320193/x-{sym}-{form}-index.htm",
             "finalLink": f"https://www.sec.gov/Archives/edgar/data/320193/{sym.lower()}-{form}.htm"},
            {"symbol": sym, "fillingDate": "2026-12-16 00:00:00", "acceptedDate": "2026-12-16 08:00:00",
             "cik": "0000320193", "type": "4", "link": "https://www.sec.gov/form4", "finalLink": "https://sec/f4"}]


def fake_get(calls=None, status=None, payloads=None):
    """A Getter serving the fixtures; `status` maps a path prefix to an HTTP status."""
    def get(path, query):
        if calls is not None:
            calls.append((path, dict(query)))
        for prefix, code in (status or {}).items():
            if path.startswith(prefix):
                return code, None
        if payloads and path in payloads:
            return 200, payloads[path]
        sym = query.get("tickers") or path.rstrip("/").split("/")[-1]
        if path == "/api/v3/stock_news":
            return 200, news_rows(sym)
        if path.startswith("/api/v3/press-releases/"):
            return 200, press_rows(sym)
        if path.startswith("/api/v3/sec_filings/"):
            return 200, filing_rows(sym, query["type"]) if query["type"] == "8-K" else []
        return 404, None
    return get


# ---------------------------------------------------------------- times

@pytest.mark.parametrize("text_, expected", [
    ("2026-03-06 09:30:00", "2026-03-06T14:30:00"),   # EST, UTC-5
    ("2026-03-09 09:30:00", "2026-03-09T13:30:00"),   # EDT from Sunday 2026-03-08
    ("2026-03-08 01:59:59", "2026-03-08T06:59:59"),   # last second of EST
    ("2026-03-08 03:00:00", "2026-03-08T07:00:00"),   # first second of EDT
    ("2026-10-30 16:30:00", "2026-10-30T20:30:00"),   # EDT
    ("2026-11-02 16:30:00", "2026-11-02T21:30:00"),   # EST from Sunday 2026-11-01
    ("2026-10-15T19:11:38.000Z", "2026-10-15T19:11:38"),   # explicit UTC stays UTC
])
def test_fmp_times_are_eastern_and_follow_dst(text_, expected):
    got = nx.fmp_time_to_utc(text_)
    assert got.tzinfo is not None and got.utcoffset() == timedelta(0)
    assert got.strftime("%Y-%m-%dT%H:%M:%S") == expected


@pytest.mark.parametrize("text_, expected", [
    ("2026-03-07", "2026-03-08T04:59:59"),             # date only: end of the Eastern day (EST)
    ("2026-03-08", "2026-03-09T03:59:59"),             # DST day: end of day is EDT
    ("2026-11-01", "2026-11-02T04:59:59"),             # back to EST
    ("2026-07-01 00:00:00", "2026-07-02T03:59:59"),    # FMP's bare date spelled as midnight
])
def test_date_only_is_the_end_of_the_eastern_day(text_, expected):
    got = nx.fmp_time_to_utc(text_, midnight_is_date=True)
    assert got.strftime("%Y-%m-%dT%H:%M:%S") == expected


def test_midnight_news_stays_midnight_and_garbage_is_none():
    assert nx.fmp_time_to_utc("2026-07-01 00:00:00").strftime("%H:%M") == "04:00"
    assert nx.fmp_time_to_utc("garbage") is None and nx.fmp_time_to_utc(None) is None
    assert nx.fmp_time_to_utc("2026-13-45", midnight_is_date=True) is None


# ---------------------------------------------------------------- parsing

def test_parse_news_keeps_the_symbol_caps_and_parses_eastern_time():
    rows = news_rows("AAPL", 5) + [{"symbol": "MSFT", "title": "x", "publishedDate": "2026-12-17 10:00:00"}]
    rows.append({"symbol": "AAPL", "title": "", "publishedDate": "2026-12-17 10:00:00"})
    items, dropped = nx.parse_news("AAPL", rows, cap=3)
    assert len(items) == 3 and dropped == 3          # 6 AAPL rows, 3 kept, the rest past the cap
    it = items[0]
    assert it["kind"] == "news" and it["source"] == "reuters.com" and it["url"].startswith("https://www.reuters")
    assert it["published_at"] == NOW - timedelta(hours=1) and it["category"]
    assert nx.parse_news("AAPL", {"Error Message": "x"}, 3) == ([], 0)


def test_parse_press_stores_title_and_a_bounded_excerpt():
    items, dropped = nx.parse_press("AAPL", press_rows(n=3), cap=2, excerpt_chars=1500)
    assert len(items) == 2 and dropped == 1
    it = items[0]
    assert it["kind"] == "press_release" and it["headline"] == "Apple announces product 0"
    assert len(it["summary"]) == 1500 and "  " not in it["summary"] and it["url"] is None
    assert it["source"] == "press release" and it["published_at"].tzinfo is not None


def test_parse_filings_keeps_the_forms_and_uses_the_acceptance_time():
    rows = filing_rows("AAPL", "8-K") + filing_rows("AAPL", "8-K/A")[:1]
    rows.append({"type": "8-K", "fillingDate": "2026-12-15 00:00:00", "finalLink": "https://sec/no-accept"})
    rows.append({"type": "8-K", "acceptedDate": "2026-12-15 10:00:00"})                 # no link: dropped
    items, _ = nx.parse_filings("AAPL", rows, cap=20, forms=NEWS_EXTRAS["filing_forms"])
    assert [i["headline"] for i in items] == ["Form 8-K filed with the SEC", "Form 8-K/A filed with the SEC",
                                              "Form 8-K filed with the SEC"]
    assert items[0]["published_at"] == datetime(2026, 12, 17, 21, 30, 12, tzinfo=UTC)   # 16:30:12 EST
    assert items[0]["url"].endswith("aapl-8-K.htm") and items[0]["source"] == "SEC" and items[0]["summary"] is None
    assert items[2]["published_at"] == datetime(2026, 12, 16, 4, 59, 59, tzinfo=UTC)    # date only: end of day
    assert nx.filing_headline({"type": "8-k", "items": ["2.02", "9.01"]}) == "Form 8-K filed with the SEC: 2.02, 9.01"


# ---------------------------------------------------------------- database

async def run_extras(maker, tickers, *, get, params=NEWS_EXTRAS, key="k"):
    async with maker() as s:
        return await nx.store_extras(s, tickers, {"AAPL": "Apple Inc", "MSFT": "Microsoft Corp"}, get=get,
                                     params=params, key=key)


TABLES = [m.__table__ for m in (DiscoveryCandidate, User, Sector, UniverseStock, Watchlist, Recommendation, Position, UserPreferences,
                                MarketNews, NewsTickerRelevance)]


@pytest_asyncio.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 'n.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        s.add(Sector(id=1, name="Consumer/Cloud/Enterprise", max_stocks=12))
        s.add(UniverseStock(ticker="AAPL", company_name="Apple Inc", sector_id=1, source="SEED", is_active=True,
                              added_at=NOW))
        s.add(UniverseStock(ticker="MSFT", company_name="Microsoft Corp", sector_id=1, source="SEED", is_active=True,
                              added_at=NOW))
        s.add(Watchlist(ticker="AAPL", company_name="Apple Inc", added_date=NOW.date(), is_active=True))
        s.add(User(id=1, email="t@example.com"))
        for i in range(3):
            d = NOW.date() - timedelta(days=i)
            s.add(Recommendation(recommendation_date=d, ticker="AAPL", action="BUY", conviction_score=Decimal("40"),
                                 current_price=Decimal("200"), signals=[], rationale="", revision_number=0))
        await s.commit()
    yield maker
    await engine.dispose()


def _legacy(headline, sent, *, url, category="PRODUCT", impact="HIGH", hours=1, ticker="AAPL", rel=1.0,
            provider="finnhub"):
    row = MarketNews(ticker=ticker, headline=headline, summary="s", source="Wire", category=category,
                     sentiment_score=Decimal(str(sent)), impact_level=impact, provider=provider,
                     published_at=NOW - timedelta(hours=hours), source_url=url)
    row.ticker_relevances.append(NewsTickerRelevance(ticker=ticker, relevance_score=Decimal(str(rel)),
                                                     relevance_source="HEADLINE"))
    return row


async def seed_legacy(maker):
    async with maker() as s:
        s.add_all([_legacy("Apple surges on iPhone record", 0.8, url="https://l/1"),
                   _legacy("Apple sector tailwind for cloud", -0.6, url="https://l/2", category="SECTOR",
                           impact="MEDIUM", hours=3),
                   _legacy("Apple steady", 0.05, url="https://l/3", impact="LOW", hours=30, rel=0.5)])
        await s.commit()


async def seed_extras(maker):
    """Extras that would move every reader if it saw them: strong, recent, highly relevant, every kind."""
    async with maker() as s:
        for kind, cat in (("news", "SECTOR"), ("press_release", "EARNINGS"), ("filing", None)):
            for i in range(3):
                row = MarketNews(ticker="AAPL", headline=f"Apple AAPL {kind} {i} beats earnings tariff war sanctions",
                                 summary="Apple AAPL", source="x", category=cat, sentiment_score=None,
                                 impact_level="HIGH" if i == 2 else None, published_at=NOW - timedelta(minutes=5 + i),
                                 source_url=f"https://x/{kind}/{i}", provider="fmp", kind=kind, is_extra=True)
                for tk in ("AAPL", "MSFT"):
                    row.ticker_relevances.append(NewsTickerRelevance(ticker=tk, relevance_score=Decimal("1.0"),
                                                                     relevance_source="ISSUER"))
                s.add(row)
        await s.commit()


def _dump(x):
    if hasattr(x, "model_dump"):
        return x.model_dump(mode="json")
    if isinstance(x, list):
        return [_dump(i) for i in x]
    return x


async def reader_outputs(maker, monkeypatch) -> dict:
    """What every reader returns: engine sentiment / sector / geopolitical inputs, breaking strip, alerts,
    news API, trends API, Research news, discovery."""
    from api import routes
    from services import alerts
    from services.breaking_news import get_breaking_news
    from services.news_scanner import NewsScanner
    from services.research_enricher import _fetch_relevant_news
    from services.universe_discoverer import UniverseDiscoverer

    out: dict = {}
    async with maker() as s:
        sc = NewsScanner(s, MagicMock())
        out["sentiment"] = await sc.get_sentiment_summary("AAPL")
        out["recent_ticker"] = [n.id for n in await sc.get_recent_news(ticker="AAPL", hours=72)]
        out["recent_general"] = [n.id for n in await sc.get_recent_news(ticker=None, hours=48)]
        out["recent_sector"] = [n.id for n in await sc.get_recent_news(ticker=None, hours=48, category="SECTOR")]
        out["breaking"] = await get_breaking_news(s, None, 24, 50)

        sent: list[str] = []

        async def fake_dispatch(session, user, cfg, alert_type, ticker, key, payload):
            sent.append(key)
            return True
        monkeypatch.setattr(alerts, "_dispatch_alert", fake_dispatch)
        user = await s.get(User, 1)
        out["alerts"] = (await alerts._scan_news_spike(s, user, {}, {"AAPL", "MSFT"}), sorted(sent))

        api = {}
        for mode, ticker, industry in (("general", None, None), ("general", "AAPL", None), ("ticker", "AAPL", None),
                                       ("followed", None, None), ("held", None, None), ("general", None, "Consumer/Cloud/Enterprise")):
            api[f"{mode}:{ticker}:{industry}"] = _dump(await routes.get_news(
                ticker=ticker, mode=mode, category=None, impact_level=None, industry=industry, min_relevance=0.3,
                limit=50, db=s, user=user))
        out["api_news"] = api
        # SQLite has no DATE cast (CAST(x AS DATE) gives a number): spell the day as date() for this test only.
        from sqlalchemy import type_coerce
        monkeypatch.setattr(routes, "cast", lambda col, typ: type_coerce(func.date(col), typ))
        out["api_trends"] = _dump(await routes.get_ticker_trends("AAPL", days=5, sma=2, db=s))
        from services.chart_builder import ChartBuilder
        out["charts"] = await ChartBuilder(s)._ticker_time_series(
            {"ticker": "AAPL", "metrics": ["avg_news_sentiment", "news_article_count"]})
        out["research"] = [n.id for n in await _fetch_relevant_news(s, "AAPL", 7)]
        out["research_msft"] = [n.id for n in await _fetch_relevant_news(s, "MSFT", 7)]
        disc = UniverseDiscoverer(s, MagicMock())
        out["trending"] = await disc._get_news_trending_tickers()
        out["mentions"] = await disc._get_headline_mention_tickers()
    return out


@pytest.mark.asyncio
async def test_extra_rows_change_no_reader(db, monkeypatch):
    await seed_legacy(db)
    before = await reader_outputs(db, monkeypatch)
    assert before["sentiment"]["total_count"] == 3 and before["breaking"] and before["alerts"][0] >= 1
    assert before["api_news"]["general:None:None"] and before["api_news"]["followed:None:None"]
    await seed_extras(db)
    async with db() as s:
        assert (await s.execute(select(func.count()).select_from(MarketNews).where(extra_news()))).scalar() == 9
    after = await reader_outputs(db, monkeypatch)
    assert after == before


@pytest.mark.asyncio
async def test_the_readers_would_see_extras_without_the_filter(db, monkeypatch):
    """Guard on the regression test itself: flipping the extras to legacy does change the outputs."""
    await seed_legacy(db)
    before = await reader_outputs(db, monkeypatch)
    await seed_extras(db)
    async with db() as s:
        await s.execute(text("UPDATE market_news SET is_extra = 0"))
        await s.commit()
    after = await reader_outputs(db, monkeypatch)
    for key in ("sentiment", "recent_ticker", "recent_general", "recent_sector", "api_news", "api_trends", "charts",
                "research", "trending"):
        assert after[key] != before[key], key


def test_every_market_news_query_uses_the_legacy_helper():
    """A file that queries market_news / news_ticker_relevance must filter with db.news_sets.legacy_news()
    (a new reader that forgets it fails here). Writers and the helper itself are listed."""
    writers = {"db/models.py", "db/news_sets.py", "services/news_extras.py"}
    pattern = re.compile(r"select\([^)]*\b(MarketNews|NewsTickerRelevance)\b|\bN\.c\.|FROM market_news")
    missing = []
    for path in BACKEND.rglob("*.py"):
        rel = path.relative_to(BACKEND).as_posix()
        if rel.startswith(("tests/", "alembic/")) or rel in writers:
            continue
        src = path.read_text()
        if pattern.search(src) and ("MarketNews" in src or "market_news" in src) and "legacy_news(" not in src:
            missing.append(rel)
    assert missing == []


# ---------------------------------------------------------------- the legacy scan and the extras

def _finnhub_item(url, headline="Apple AAPL beats earnings", summary="Apple results"):
    return {"headline": headline, "summary": summary, "source": "Finnhub wire", "url": url,
            "published_at": int((NOW - timedelta(minutes=20)).timestamp()), "category": "company",
            "related_tickers": ["AAPL"], "provider": "finnhub"}


async def _scan(maker, items):
    from services.intraday_news import filter_material_news
    from services.news_scanner import NewsScanner
    client = MagicMock()
    client.get_news = MagicMock(side_effect=lambda t: items if t == "AAPL" else [])
    async with maker() as s:
        with patch("services.news_scanner.score_batch", side_effect=lambda texts: [0.7] * len(texts)):
            new = await NewsScanner(s, client).scan_news(["AAPL"], {"AAPL": "Apple Inc", "MSFT": "Microsoft Corp"})
        rels = list((await s.execute(select(NewsTickerRelevance).where(
            NewsTickerRelevance.news_id.in_([n.id for n in new])))).scalars().all())
        triggers = filter_material_news(new, rels)
    return new, sorted((t.ticker, t.headline) for t in triggers)


@pytest.mark.asyncio
async def test_legacy_scan_ignores_extras_and_replaces_the_extra_copy(db, tmp_path):
    item = _finnhub_item("https://shared/1")
    # 1. reference: no extras
    new_ref, trig_ref = await _scan(db, [item])
    assert len(new_ref) == 1 and trig_ref
    async with db() as s:
        await s.execute(text("DELETE FROM news_ticker_relevance"))
        await s.execute(text("DELETE FROM market_news"))
        await s.commit()
    # 2. the extras step stored the same story first (same URL), and another with the same text
    async with db() as s:
        for url in ("https://shared/1", "https://other/2"):
            row = MarketNews(ticker="AAPL", headline=item["headline"], summary=item["summary"], source="fmp site",
                             published_at=NOW, source_url=url, provider="fmp", kind="news", is_extra=True,
                             content_hash=__import__("services.news_scanner", fromlist=["x"])._content_hash(
                                 item["headline"], item["summary"]))
            row.ticker_relevances.append(NewsTickerRelevance(ticker="AAPL", relevance_score=Decimal("1.0"),
                                                             relevance_source="HEADLINE"))
            s.add(row)
        await s.commit()
    new, trig = await _scan(db, [item])
    assert len(new) == 1 and trig == trig_ref                       # the live path is unchanged
    async with db() as s:
        rows = (await s.execute(select(MarketNews))).scalars().all()
        assert [(r.source_url, r.is_extra, r.provider, r.kind) for r in rows] == \
            [("https://shared/1", False, "finnhub", "news")]        # one row per story, the legacy one
        assert (await s.execute(select(func.count()).select_from(NewsTickerRelevance))).scalar() == 1


@pytest.mark.asyncio
async def test_store_extras_stores_every_kind_with_marker_and_relevance(db):
    calls: list = []
    meta = await run_extras(db, ["AAPL"], get=fake_get(calls))
    assert meta["stored"] == {"news": 3, "press_release": 2, "filing": 1}
    assert meta["summary"] == "extras stored: 3 news, 2 press releases, 1 filings"
    assert meta["by_provider"] == {"fmp": 6} and meta["requests"] == 4 and meta["failed_requests"] == 0
    assert [c[0] for c in calls] == ["/api/v3/stock_news", "/api/v3/press-releases/AAPL",
                                     "/api/v3/sec_filings/AAPL", "/api/v3/sec_filings/AAPL"]
    assert calls[0][1] == {"tickers": "AAPL", "limit": NEWS_EXTRAS["news_per_ticker"]}
    async with db() as s:
        rows = (await s.execute(select(MarketNews).where(extra_news()))).scalars().all()
        assert len(rows) == 6 and all(r.is_extra and r.provider == "fmp" for r in rows)
        assert all(r.sentiment_score is None and r.impact_level is None for r in rows)
        assert (await s.execute(select(func.count()).select_from(MarketNews).where(legacy_news()))).scalar() == 0
        for kind in ("press_release", "filing"):
            rel = (await s.execute(select(NewsTickerRelevance.ticker, NewsTickerRelevance.relevance_source,
                                          NewsTickerRelevance.relevance_score)
                                   .join(MarketNews).where(extra_news(kind=kind)))).all()
            assert {(t, src, float(sc)) for t, src, sc in rel} == {("AAPL", "ISSUER", 1.0)}
        news_rel = (await s.execute(select(NewsTickerRelevance.relevance_source).join(MarketNews)
                                    .where(extra_news(kind="news", provider="fmp")))).scalars().all()
        assert set(news_rel) == {"HEADLINE"}    # "Apple story ..." names the company: the legacy computation
        filing = (await s.execute(select(MarketNews).where(extra_news(kind="filing")))).scalar_one()
        assert filing.category is None and filing.headline == "Form 8-K filed with the SEC"
    # a second run stores nothing new (URL and content-hash de-dup)
    again = await run_extras(db, ["AAPL"], get=fake_get())
    assert again["stored"] == {"news": 0, "press_release": 0, "filing": 0} and again["duplicates"] == 6


@pytest.mark.asyncio
async def test_extras_never_duplicate_or_touch_a_legacy_row(db):
    rows = news_rows("AAPL", 2)
    async with db() as s:
        legacy = MarketNews(ticker="AAPL", headline="Legacy copy", summary="x", sentiment_score=Decimal("0.3"),
                            published_at=NOW, source_url=rows[0]["url"], provider="fmp")   # came via the fallback
        legacy.ticker_relevances.append(NewsTickerRelevance(ticker="AAPL", relevance_score=Decimal("0.3"),
                                                            relevance_source="SEARCHED"))
        s.add(legacy)
        await s.commit()
    get = fake_get(payloads={"/api/v3/stock_news": rows, "/api/v3/press-releases/AAPL": [],
                             "/api/v3/sec_filings/AAPL": []})
    meta = await run_extras(db, ["AAPL"], get=get)
    assert meta["stored"]["news"] == 1 and meta["duplicates"] == 1
    async with db() as s:
        leg = (await s.execute(select(MarketNews).where(legacy_news()))).scalar_one()
        assert leg.is_extra is False and leg.headline == "Legacy copy"
        assert (await s.execute(select(func.count()).select_from(NewsTickerRelevance)
                                .where(NewsTickerRelevance.news_id == leg.id))).scalar() == 1


@pytest.mark.asyncio
async def test_a_joint_press_release_is_tagged_with_both_issuers(db):
    pr = press_rows("AAPL", 1)
    get = fake_get(payloads={"/api/v3/stock_news": [], "/api/v3/sec_filings/AAPL": [], "/api/v3/sec_filings/MSFT": [],
                             "/api/v3/press-releases/AAPL": pr, "/api/v3/press-releases/MSFT": pr})
    meta = await run_extras(db, ["AAPL", "MSFT"], get=get)
    assert meta["stored"]["press_release"] == 1
    async with db() as s:
        tickers = (await s.execute(select(NewsTickerRelevance.ticker).join(MarketNews)
                                   .where(extra_news(kind="press_release")))).scalars().all()
        assert sorted(tickers) == ["AAPL", "MSFT"]


@pytest.mark.asyncio
async def test_caps_drop_the_oldest_items(db):
    params = {**NEWS_EXTRAS, "news_per_ticker": 2, "press_per_ticker": 1, "filings_per_ticker": 1}
    get = fake_get(payloads={"/api/v3/stock_news": news_rows("AAPL", 5)})
    meta = await run_extras(db, ["AAPL"], get=get, params=params)
    assert meta["stored"] == {"news": 2, "press_release": 1, "filing": 1}
    assert meta["dropped_over_cap"] == 3 + 1     # news 5 -> 2, press 2 -> 1 (filings: one 8-K kept of one)
    async with db() as s:
        heads = (await s.execute(select(MarketNews.headline).where(extra_news(kind="news")))).scalars().all()
        assert sorted(heads) == ["Apple story 0: iPhone demand", "Apple story 1: iPhone demand"]   # newest


@pytest.mark.asyncio
async def test_endpoint_off_rate_limit_stop_and_failures_are_soft(db):
    meta = await run_extras(db, ["AAPL", "MSFT"], get=fake_get(status={"/api/v3/press-releases": 402}))
    assert meta["stored"]["press_release"] == 0 and meta["stored"]["news"] == 6
    assert meta["endpoints_off"] == {"press_releases": "HTTP 402"} and meta["requests"] == 7   # MSFT skips press
    calls: list = []
    meta = await run_extras(db, ["AAPL", "MSFT"], get=fake_get(calls, status={"/api/v3/stock_news": 429}))
    assert len(calls) == 1 and "run stopped" in meta["errors"][0] and meta["tickers"] == 1


@pytest.mark.asyncio
async def test_a_storage_error_is_logged_masked_and_the_next_ticker_runs(db, monkeypatch, caplog):
    real = nx._store_ticker

    async def boom(session, items, *a, **k):
        if items and items[0]["ticker"] == "AAPL":
            raise RuntimeError("db down apikey=SECRET9")
        return await real(session, items, *a, **k)
    monkeypatch.setattr(nx, "_store_ticker", boom)
    meta = await run_extras(db, ["AAPL", "MSFT"], get=fake_get(), key="SECRET9")
    assert meta["tickers"] == 1 and meta["stored"]["news"] == 3
    assert "SECRET9" not in str(meta) and "SECRET9" not in caplog.text and "***" in meta["errors"][0]


@pytest.mark.asyncio
async def test_no_key_is_a_silent_no_op(db, monkeypatch, caplog):
    import httpx
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("no request without a key"))
    async with db() as s:
        assert await nx.store_extras(s, ["AAPL"], {}, key="") is None
        assert await nx.store_extras(s, ["AAPL"], {}, key="k", params={**NEWS_EXTRAS, "enabled": False}) is None
    assert caplog.text == ""


@pytest.mark.asyncio
async def test_the_news_phase_survives_a_failing_extras_step(monkeypatch):
    from services import news_extras, scheduler

    async def boom(*a, **k):
        raise RuntimeError("boom key=SECRET7")
    monkeypatch.setattr(news_extras, "store_extras", boom)
    import config
    monkeypatch.setattr(config.settings, "FMP_API_KEY", "SECRET7")

    class _S:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(scheduler, "async_session", lambda: _S())
    meta = await scheduler._run_news_extras(["AAPL"], {}, MagicMock())
    assert meta == {"error": "RuntimeError: boom key=***"}


def test_the_news_phase_runs_the_extras_and_records_meta():
    src = (BACKEND / "services" / "scheduler.py").read_text()
    news = src[src.index('elif phase == "news":'):src.index('elif phase == "options":')]
    assert "_run_news_extras(" in news and 'phase_meta["news_extras"]' in news
    assert "meta=phase_meta or None" in src
    assert "news_extras" not in (BACKEND / "services" / "intraday_news.py").read_text()


def test_pacer_keeps_to_three_requests_a_second():
    import time
    p = nx.Pacer(3.0)
    t0 = time.monotonic()
    for _ in range(4):
        p.wait()
    assert time.monotonic() - t0 >= 0.99


# ---------------------------------------------------------------- migration (SQLite)

def test_migration_backfills_existing_rows_as_legacy_and_is_idempotent(tmp_path):
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    engine = create_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")
    with engine.begin() as c:   # market_news as it was before the revision
        c.execute(text("CREATE TABLE market_news (id INTEGER PRIMARY KEY, ticker VARCHAR(10), headline TEXT NOT NULL,"
                       " summary TEXT, source VARCHAR(100), category VARCHAR(50), sentiment_score NUMERIC(5,3),"
                       " impact_level VARCHAR(20), published_at DATETIME, detected_at DATETIME,"
                       " source_url TEXT, content_hash VARCHAR(64))"))
        c.execute(text("INSERT INTO market_news (id, headline, source_url) VALUES (1, 'a', 'https://finnhub.io/api/news?id=1'),"
                       " (2, 'b', 'https://www.reuters.com/x'), (25001, 'c', 'https://finnhub.io/api/news?id=2'),"
                       " (3, 'd', NULL)"))
    path = BACKEND / "alembic" / "versions" / "f2b8c4d6a913_market_news_origin.py"
    spec = importlib.util.spec_from_file_location("news_origin_migration", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.down_revision == "c3d8f1a6b402"
    for _ in range(2):
        with engine.begin() as c:
            with Operations.context(MigrationContext.configure(c)):
                mod.upgrade()
    with engine.connect() as c:
        rows = c.execute(text("SELECT id, provider, kind, is_extra FROM market_news ORDER BY id")).all()
        assert rows == [(1, "finnhub", "news", 0), (2, None, "news", 0), (3, None, "news", 0),
                        (25001, "finnhub", "news", 0)]
        assert "ix_news_extra_kind_published" in {ix["name"] for ix in inspect(c).get_indexes("market_news")}
        c.execute(text("INSERT INTO market_news (headline) VALUES ('new')"))   # defaults for a new row
        assert c.execute(text("SELECT kind, is_extra FROM market_news WHERE headline = 'new'")).one() == ("news", 0)
    engine.dispose()


def test_model_matches_the_migration():
    cols = {c.name: c for c in MarketNews.__table__.columns}
    assert cols["kind"].nullable is False and cols["is_extra"].nullable is False and cols["provider"].nullable
    assert {ix.name for ix in MarketNews.__table__.indexes} >= {"ix_news_extra_kind_published"}


# ---------------------------------------------------------------- the studies keep to the legacy set

def _add_extras_sync(url: str, tickers: list[str], when: datetime) -> None:
    eng = create_engine(url)
    with eng.begin() as c:
        nid = c.execute(text("SELECT MAX(id) FROM market_news")).scalar() + 1000
        news, rel = [], []
        for i, t in enumerate(tickers):
            for j in range(3):
                k = nid + i * 10 + j
                news.append({"id": k, "headline": f"{t} extra {j}", "sentiment_score": 0.9, "published_at": when,
                             "detected_at": when, "provider": "fmp", "kind": "press_release", "is_extra": True,
                             "content_hash": f"h{k}"})
                rel.append({"news_id": k, "ticker": t, "relevance_score": 1.0, "relevance_source": "ISSUER"})
        c.execute(insert(MarketNews.__table__), news)
        c.execute(insert(NewsTickerRelevance.__table__), rel)
    eng.dispose()


def test_signal_report_and_news_event_study_exclude_extras(tmp_path):
    from services import news_event_study as ne
    from services import signal_report as sr
    from tests.test_signal_report import build_db

    url, today = build_db(tmp_path / "s.db", n_days=8, n_tickers=4)
    eng = sr.make_engine(url)
    news_before = sr.load(eng, 60, today)[3]
    since, lo, hi = ne.window_for(60, today)
    pairs_before = ne.collect_pairs(eng, since, lo, hi)
    eng.dispose()
    _add_extras_sync(url, ["T00", "T01", "T02", "T03"], datetime.combine(today - timedelta(days=3),
                                                                        datetime.min.time(), UTC) + timedelta(hours=15))
    eng = sr.make_engine(url)
    news_after = sr.load(eng, 60, today)[3]
    pairs_after = ne.collect_pairs(eng, since, lo, hi)
    eng.dispose()
    assert {t: a.ts for t, a in news_after.items()} == {t: a.ts for t, a in news_before.items()}
    assert pairs_after == pairs_before


def test_the_pre_registration_records_the_amendment():
    doc = (BACKEND.parent / "docs" / "news-event-study.md").read_text()
    amend = doc[doc.index("## Amendments"):]
    assert "2026-12-18" in amend and "is_extra" in amend and "exploratory" in amend
