"""The owner's desk: scoreboard (own trades against an index fund), trade check (cost and size of a contract they
picked) and the earnings of the names they follow. The rules live in services/scoreboard.py, services/trade_check.py and
services/earnings_calendar.py; this file only loads data."""
from __future__ import annotations

import asyncio
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException 
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import get_current_user
from db.connection import get_db
from db.models import AnalystRating, EarningsCalendar, FmpUsage, OptionsSnapshot, Position, QuantDailyBar, User, UserPreferences
from db.queries import followed_tickers
from radar import calendar_nyse as cal
from radar import fmp_usage
from services import scoreboard as sb
from services import trade_check as tc
from services.analyst_tracker import changes_for_display
from services.earnings_calendar import next_earnings, report_before_expiry, report_reaction, split_reports
from services.exit_watch import limits as exit_limits
from utils.data_sources import DataSourceClient

router = APIRouter(prefix="/api", tags=["desk"])

FUND = "SPY"
STRIKE_BAND = 0.30          # strikes offered within 30% of the stock price
EARNINGS_AHEAD, EARNINGS_BACK = 30, 14       # calendar days shown on News & earnings
ANALYST_BACK = 14           # calendar days of analyst changes shown there
HISTORY_DAYS = 760          # calendar days of closes behind the break-even history (~2 years)
IV_MAX_AGE = timedelta(days=5)
_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


def _ticker(raw: str) -> str:
    t = raw.strip().upper()
    if not _TICKER.match(t):
        raise HTTPException(status_code=400, detail="That is not a ticker")
    return t


async def _rules(db: AsyncSession, user: User) -> tuple[dict[str, Any], dict[str, Any]]:
    row = (await db.execute(select(UserPreferences.money_rules, UserPreferences.alerts_config).where(
        UserPreferences.user_id == user.id))).first()
    return sb.rules_of(row[0] if row else None), dict((row[1] if row else None) or {})


async def _positions(db: AsyncSession, user: User) -> list[Position]:
    return list((await db.execute(select(Position).where(Position.user_id == user.id))).scalars())


async def _closes(db: AsyncSession, ticker: str, since: date) -> list[tuple[date, float, float | None]]:
    b = QuantDailyBar
    rows = await db.execute(select(b.bar_date, b.close, b.adj_close).where(
        b.ticker == ticker, b.bar_date >= since).order_by(b.bar_date))
    return [tuple(r) for r in rows]


@router.get("/scoreboard")
async def get_scoreboard(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    rules, _ = await _rules(db, user)
    positions = await _positions(db, user)
    today = datetime.now(cal.ET).date()
    first = min((sb.et_date(p.opened_at) for p in positions), default=today)
    fund = sb.FundPrices.from_rows(await _closes(db, FUND, first - timedelta(days=10)))
    return sb.scoreboard(positions, rules, fund, today)


async def _chain(ticker: str, mode: str) -> dict[str, Any]:
    client = DataSourceClient()
    try:
        return await asyncio.get_running_loop().run_in_executor(None, lambda: client.get_options_chain(
            ticker, mode=mode, source="marketdata", consumer="trade_check")) or {}
    finally:
        client.close()


@router.get("/trade-check/contracts/{ticker}")
async def list_contracts(ticker: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """Expiries and strikes to pick from: two-sided quotes within 30% of the stock price."""
    t = _ticker(ticker)
    today = datetime.now(cal.ET).date()
    res = await _chain(t, "spread")
    spot = res.get("current_price")
    if not spot or not res.get("chains"):
        raise HTTPException(status_code=404, detail=f"No option prices found for {t}")
    report = (await next_earnings(db, [t], today)).get(t)
    expiries = []
    for day, sides in sorted(res["chains"].items()):
        expiry = date.fromisoformat(day)
        if expiry < today:
            continue
        rows = {side: [{"strike": float(c["strike"]), "bid": c.get("bid"), "ask": c.get("ask")}
                       for c in sides.get(side) or [] if c.get("strike") and c.get("bid") and c.get("ask")
                       and abs(float(c["strike"]) / float(spot) - 1) <= STRIKE_BAND] for side in ("calls", "puts")}
        if rows["calls"] or rows["puts"]:
            expiries.append({"expiry": day, "days": (expiry - today).days, **rows,
                             "earnings_before": bool(report and report_before_expiry(expiry, *report))})
    return {"ticker": t, "spot": float(spot), "expiries": expiries, "quote_source": res.get("quote_source"),
            "earnings_date": report[0].isoformat() if report else None}


def _pct_over(actual: Any, expected: Any) -> float | None:
    return None if actual is None or not expected else round((float(actual) / float(expected) - 1) * 100, 1)


@router.get("/earnings")
async def get_earnings(ticker: str | None = None, db: AsyncSession = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """Reports coming up (30 days) and just out (14 days) for the names the user follows, or for one ticker. Dates of
    names neither watched nor held are not refreshed, so those stay out unless asked for by ticker."""
    today = datetime.now(cal.ET).date()
    watched, held = await followed_tickers(db, user)
    names = {_ticker(ticker)} if ticker else watched | held
    rows = (await db.execute(
        select(EarningsCalendar).where(
            EarningsCalendar.ticker.in_(names),
            EarningsCalendar.earnings_date.between(today - timedelta(days=EARNINGS_BACK),
                                                   today + timedelta(days=EARNINGS_AHEAD)),
        ).order_by(EarningsCalendar.earnings_date, EarningsCalendar.ticker))).scalars().all() if names else []
    upcoming, reported = split_reports(list(rows), today)
    closes: dict[str, list[tuple[date, float]]] = {}
    if reported:
        bars = await db.execute(select(QuantDailyBar.ticker, QuantDailyBar.bar_date, QuantDailyBar.close).where(
            QuantDailyBar.ticker.in_({r.ticker for r in reported}),
            QuantDailyBar.bar_date >= today - timedelta(days=EARNINGS_BACK + 7)).order_by(QuantDailyBar.bar_date))
        for t, d, c in bars.all():
            closes.setdefault(t, []).append((d, float(c)))

    def base(r: EarningsCalendar) -> dict[str, Any]:
        return {"ticker": r.ticker, "date": r.earnings_date.isoformat(), "held": r.ticker in held,
                "time": r.earnings_time if r.earnings_time in ("BMO", "AMC") else None,
                "eps_expected": None if r.consensus_eps is None else float(r.consensus_eps)}

    return {
        "today": today.isoformat(),
        "upcoming": [{**base(r), "days": (r.earnings_date - today).days} for r in upcoming],
        "reported": [{**base(r), "eps_actual": None if r.actual_eps is None else float(r.actual_eps),
                      "revenue_over_pct": _pct_over(r.actual_revenue, r.consensus_revenue),
                      "move_pct": report_reaction(closes.get(r.ticker, []), r.earnings_date, r.earnings_time)}
                     for r in reported],
    }


class TradeCheckRequest(BaseModel):
    ticker: str
    side: Literal["CALL", "PUT"]
    strike: float = Field(gt=0, le=99_999)
    expiry: date
    contracts: int = Field(1, ge=1, le=1000)


async def _quote(t: str, body: TradeCheckRequest, today: date) -> tuple[dict[str, Any], float | None]:
    """(bid / ask / where from, stock price): the exact contract when MarketData has it, else its row in the chain."""
    res = await _chain(t, f"dte:{(body.expiry - today).days}-{(body.expiry - today).days}")
    client = DataSourceClient()
    try:
        mark = await asyncio.get_running_loop().run_in_executor(None, lambda: client.get_option_contract_quote(
            t, body.expiry, body.side.lower(), body.strike, consumer="trade_check"))
    finally:
        client.close()
    spot = res.get("current_price")
    spot = float(spot) if spot else None
    if mark and mark.get("bid") and mark.get("ask"):
        return {"bid": mark["bid"], "ask": mark["ask"], "source": "marketdata", "as_of": mark.get("as_of"),
                "delayed": False}, spot
    src = res.get("quote_source") or {}
    rows = ((res.get("chains") or {}).get(body.expiry.isoformat()) or {}).get("calls" if body.side == "CALL" else "puts")
    row = next((r for r in rows or [] if r.get("strike") and abs(float(r["strike"]) - body.strike) < 0.005), None)
    if row is None and mark is None:
        raise HTTPException(status_code=404, detail="That contract was not found. Check the strike and expiry.")
    return {"bid": (row or {}).get("bid"), "ask": (row or {}).get("ask"), "source": src.get("source"),
            "as_of": src.get("as_of"), "delayed": bool(src.get("delayed"))}, spot


@router.post("/trade-check")
async def check_trade(body: TradeCheckRequest, db: AsyncSession = Depends(get_db),
                      user: User = Depends(get_current_user)):
    t = _ticker(body.ticker)
    now = datetime.now(timezone.utc)
    today = now.astimezone(cal.ET).date()
    if body.expiry < today:
        raise HTTPException(status_code=400, detail="That expiry has passed")
    rules, alerts = await _rules(db, user)
    positions = await _positions(db, user)
    report = (await next_earnings(db, [t], today)).get(t)
    snap = (await db.execute(select(OptionsSnapshot.iv_score).where(
        OptionsSnapshot.ticker == t, OptionsSnapshot.iv_score.is_not(None),
        OptionsSnapshot.snapshot_time >= now - IV_MAX_AGE).order_by(OptionsSnapshot.snapshot_time.desc()).limit(1)
    )).scalars().first()
    closes = [c for _, c, _ in await _closes(db, t, today - timedelta(days=HISTORY_DAYS))]
    await db.commit()                   # no transaction stays open while the quote is fetched
    quote, spot = await _quote(t, body, today)
    open_options = [p for p in positions if p.status == "OPEN" and p.position_type != "STOCK"]
    out = tc.evaluate(
        side=body.side, strike=body.strike, expiry=body.expiry, contracts=body.contracts, bid=quote["bid"],
        ask=quote["ask"], spot=spot or (closes[-1] if closes else None), rules=rules,
        cash=sb.option_cash(positions, rules), open_options=len(open_options),
        held=sum(1 for p in open_options if p.ticker == t), earnings=report,
        earnings_first=bool(report and report_before_expiry(body.expiry, *report)),
        iv=snap if isinstance(snap, dict) else None, drop_pct=exit_limits(alerts).drop_pct, closes=closes, today=today,
        session_open=tc.in_regular_session(now))
    return {"ticker": t, "side": body.side, "strike": body.strike, "expiry": body.expiry.isoformat(),
            "contracts": body.contracts, "quote": quote, "checked_at": now.isoformat(), **out}


@router.get("/analyst-changes")
async def get_analyst_changes(ticker: str | None = None, db: AsyncSession = Depends(get_db),
                              user: User = Depends(get_current_user)):
    """Upgrades, downgrades, new coverage and moved price targets: the names the user follows, or one ticker."""
    watched, held = await followed_tickers(db, user)
    names = {_ticker(ticker)} if ticker else watched | held
    if not names:
        return []
    since = datetime.now(timezone.utc) - timedelta(days=ANALYST_BACK)
    rows = (await db.execute(select(AnalystRating).where(
        AnalystRating.ticker.in_(names), AnalystRating.published_at >= since))).scalars().all()
    return changes_for_display(list(rows), held)


@router.get("/fmp-usage")
async def get_fmp_usage(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """What Vela downloaded from FMP over the last 30 days, by use, against the plan's limit."""
    U, today = FmpUsage, datetime.now(timezone.utc).date()
    rows = await db.execute(select(U.day, U.use, U.requests, U.bytes, U.wire_bytes).where(
        U.day > today - timedelta(days=fmp_usage.WINDOW_DAYS)))
    return fmp_usage.summary([tuple(r) for r in rows], today)
