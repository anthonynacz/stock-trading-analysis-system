"""Ratings with price targets and insider trades: read right, shown, and kept out of every score."""
from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from db.models import AnalystRating
from services import analyst_tracker as at
from services.recommendation_engine import RecommendationEngine
from utils import data_sources as ds

NOW = datetime(2026, 12, 25, 15, tzinfo=timezone.utc)
BACKEND = Path(__file__).resolve().parents[1]


def frame():
    return pd.DataFrame(
        [("Morgan Stanley", "Overweight", "Equal-Weight", "up", 210.0, 180.0),
         ("Barclays", "Hold", "Hold", "main", 0.0, 0.0),
         ("", "Buy", "Buy", "main", 50.0, 40.0),
         ("Old Firm", "Buy", "Hold", "up", 1.0, 1.0)],
        columns=["Firm", "ToGrade", "FromGrade", "Action", "currentPriceTarget", "priorPriceTarget"],
        index=pd.to_datetime(["2026-12-24 12:30", "2026-12-20 11:00", "2026-12-19 09:00", "2026-06-01 09:00"]))


def test_yahoo_history_is_read_with_targets_and_real_times():
    rows = ds.parse_rating_history("NVDA", frame(), NOW - timedelta(days=90))
    assert [r["firm"] for r in rows] == ["Morgan Stanley", "Barclays"]          # no blank firm, nothing too old
    assert rows[0]["new_pt"] == 210 and rows[0]["previous_pt"] == 180 and rows[1]["new_pt"] is None
    assert rows[0]["published_at"] == datetime(2026, 12, 24, 12, 30, tzinfo=timezone.utc)
    assert ds.parse_rating_history("NVDA", None, NOW) == [] == ds.parse_rating_history("NVDA", pd.DataFrame(), NOW)


@pytest.mark.parametrize("code,side", [
    ("P-Purchase", "BUY"), ("S-Sale", "SELL"), ("S-Sale+OE", "SELL"), ("P", "BUY"), ("s", "SELL"), ("A-Award", None),
    ("M-Exempt", None), ("F-InKind", None), ("G-Gift", None), ("", None), (None, None)])
def test_insider_codes(code, side):
    assert ds.insider_side(code) == side


def client(monkeypatch, fmp=None, finnhub=None):
    c = ds.DataSourceClient()
    monkeypatch.setattr(ds.settings, "FMP_API_KEY", "k")
    monkeypatch.setattr(c, "_fmp_get", lambda path, params=None: fmp)
    monkeypatch.setattr(c, "_finnhub_get", lambda path, params=None: finnhub)
    return c


def test_feeds_without_a_firm_or_date_are_dropped(monkeypatch):
    good = {"symbol": "A", "gradingCompany": "UBS", "previousGrade": "Hold", "newGrade": "Buy", "date": "2026-12-24"}
    c = client(monkeypatch, fmp=[good, {**good, "gradingCompany": ""}, {**good, "date": ""}])
    assert [(r["firm"], r["source"]) for r in c.get_analyst_ratings("A")] == [("UBS", "fmp")]
    c = client(monkeypatch, fmp=[], finnhub=[{"symbol": "A", "company": "UBS", "fromGrade": "Hold", "toGrade": "Buy",
                                              "gradeTime": 1_798_000_000}])
    assert c.get_analyst_ratings("A")[0]["published_at"].startswith("2026-12-2")
    c = client(monkeypatch, fmp=[], finnhub=[])
    assert c.get_analyst_ratings("A") == []                                     # no invented rows any more


def test_finnhub_size_is_the_trade_not_the_holding(monkeypatch):
    c = client(monkeypatch, fmp=[], finnhub={"data": [
        {"name": "X", "share": 900_000, "change": -1_000, "transactionPrice": 50.0, "transactionCode": "S",
         "transactionDate": "2026-12-20"}]})
    t = c.get_insider_trades("A")[0]
    assert t["value"] == 50_000 and t["side"] == "SELL" and t["source"] == "finnhub"


def engine_signals(trades):
    e = RecommendationEngine.__new__(RecommendationEngine)
    e._data_client = SimpleNamespace(get_insider_trades=lambda t: trades)
    out: list[dict] = []
    asyncio.run(e._check_insider_activity("A", out))
    return [s["signal"] for s in out]


def test_newly_recognised_insider_trades_add_no_points():
    day = date.today().isoformat()
    buy = {"name": "X", "value": 9e6, "date": day, "transaction_type": "P"}
    assert engine_signals([{**buy, "source": "finnhub"}]) == ["Insider Buying"]             # as before
    assert engine_signals([{**buy, "source": "fmp"}]) == []
    assert engine_signals([{**buy, "source": "fmp", "transaction_type": "P-Purchase"}]) == []


def test_insider_summary():
    t = date(2026, 12, 25)
    rows = [{"name": "Ann", "side": "BUY", "value": 1000, "date": "2026-12-20"},
            {"name": "ann", "side": "BUY", "value": 500, "date": "2026-12-22"},
            {"name": "Bob", "side": "SELL", "value": None, "date": "2026-12-01"},
            {"name": "Cy", "side": None, "value": 9, "date": "2026-12-20"},
            {"name": "Di", "side": "SELL", "value": 9, "date": "2026-01-20"}, {"side": "BUY", "date": ""}]
    s = at.insider_summary(rows, t)
    assert (s["buyers"], s["sellers"], s["bought"], s["sold"]) == (1, 1, 1500, 0)
    assert [x["date"] for x in s["latest"]] == [date(2026, 12, 22), date(2026, 12, 20), date(2026, 12, 1)]
    assert at.insider_summary(None, t) is None and at.insider_summary([], t)["latest"] == []


def test_scan_stores_both_origins_and_scores_read_only_the_feeds():
    recent = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=20)
    feed = {"ticker": "A", "firm": "Morgan Stanley", "previous_rating": "Hold", "new_rating": "Buy",
            "published_at": recent.isoformat(), "source": "fmp"}
    yahoo = [{**feed, "published_at": recent, "source": "yahoo", "previous_pt": 100.0, "new_pt": 130.0},
             {**feed, "firm": "UBS", "published_at": recent - timedelta(hours=1), "source": "yahoo"}]
    fake = SimpleNamespace(get_analyst_ratings=lambda t: [feed], get_rating_history=lambda t: yahoo)

    async def go():
        eng = create_async_engine("sqlite+aiosqlite://")
        async with eng.begin() as c:
            await c.run_sync(AnalystRating.__table__.create)
        async with AsyncSession(eng) as s:
            tr = at.AnalystTracker(s, fake)
            first, second = len(await tr.scan_ratings(["A"])), None
            s.add(AnalystRating(ticker="A", analyst_firm="", rating_type="INITIATION", published_at=recent))
            await s.commit()
            second = len(await tr.scan_ratings(["A"]))
            scored = (await s.execute(select(AnalystRating.analyst_firm, AnalystRating.new_pt).where(at.scored_only()))).all()
            rows = [SimpleNamespace(analyst_firm=r.analyst_firm, source=r.source, new_pt=r.new_pt,
                                    published_at=r.published_at) for r in (await s.execute(select(AnalystRating))).scalars()]
        await eng.dispose()
        return first, second, scored, rows
    first, second, scored, rows = asyncio.run(go())
    assert first == 3 and second == 0                                           # stored once
    assert sorted(f for f, _ in scored) == ["", "Morgan Stanley"] and all(pt is None for _, pt in scored)
    shown = at.merge_for_display(rows)
    assert [(r.analyst_firm, r.source) for r in shown] == [("Morgan Stanley", "yahoo"), ("UBS", "yahoo")]


def test_every_score_reader_filters():
    """A new reader of analyst_ratings in services must use scored_only() (or be listed here as display / audit)."""
    allowed = {"source_audit.py"}
    for p in (BACKEND / "services").glob("*.py"):
        s = p.read_text()
        reads = len(re.findall(r"select\(\s*AnalystRating\b", s))
        if reads and p.name not in allowed:
            assert s.count("scored_only()") >= reads, p.name


def test_ratings_count_through_the_next_session_and_late_ones_are_not_lost():
    def et(*a):
        return datetime(*a, tzinfo=at.nyse.ET)

    def day(*a):
        return datetime(*a, tzinfo=timezone.utc)
    old = day(2026, 11, 1)
    fri, mon = day(2026, 12, 11), et(2026, 12, 14, 10, 0)
    assert at.is_recent(fri, fri, mon) and not at.is_recent(fri, fri, et(2026, 12, 15, 10, 0))
    assert at.is_recent(day(2026, 12, 23), old, et(2026, 12, 24, 10, 0))
    assert at.is_recent(day(2026, 12, 24), old, et(2026, 12, 28, 10, 0))                 # over Christmas and a weekend
    assert not at.is_recent(day(2026, 12, 23), old, et(2026, 12, 28, 10, 0))
    wed = day(2026, 12, 9)                                                                # dated Wednesday, seen Friday
    assert at.is_recent(wed, et(2026, 12, 11, 6, 0), et(2026, 12, 11, 10, 0))
    assert at.is_recent(wed, et(2026, 12, 11, 6, 0), mon) and not at.is_recent(wed, et(2026, 12, 9, 6, 0), mon)
    assert not at.is_recent(day(2026, 12, 1), et(2026, 12, 14, 6, 0), mon)                # found, but too old


def test_the_engine_query_is_the_same_rule(monkeypatch):
    now = datetime.now(timezone.utc)
    prev, late = at.recent_window(now)
    cases = {"today": (now, now), "previous": (prev, prev), "late": (late, now), "late, seen before": (late, late),
             "too old": (late - timedelta(days=1), now)}

    async def go():
        eng = create_async_engine("sqlite+aiosqlite://")
        async with eng.begin() as c:
            await c.run_sync(AnalystRating.__table__.create)
        async with AsyncSession(eng) as s:
            s.add_all([AnalystRating(ticker="A", analyst_firm=k, rating_type="TIER_CHANGE", published_at=p, detected_at=d,
                                     source="fmp") for k, (p, d) in cases.items()])
            s.add(AnalystRating(ticker="A", analyst_firm="shown", rating_type="TIER_CHANGE", published_at=now, source="yahoo"))
            await s.commit()
            got = {r.analyst_firm for r in await at.AnalystTracker(s, None).get_recent_ratings("A")}
        await eng.dispose()
        return got
    assert asyncio.run(go()) == {"today", "previous", "late"} == {k for k, (p, d) in cases.items() if at.is_recent(p, d, now)}
