"""Earnings calendar service.

Manages earnings date ingestion, catalyst-window calculations, and
peer-earnings detection across the sector universe.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from config import SECTORS
from db.models import EarningsCalendar
from utils.data_sources import DataSourceClient

logger = logging.getLogger(__name__)

# Reports of one company are about 90 days apart, so two dates closer than this are the same report, moved.
SAME_REPORT_DAYS = 45


def moved_row_ids(stored: Iterable[tuple[int, date, bool]], fetched: Iterable[date]) -> list[int]:
    """Ids of stored (id, date, has a reported EPS) rows that the provider has replaced: no reported EPS, no longer
    in its answer, and another date of the same report is. A row with no such neighbour stays (a partial answer
    must not empty the calendar), and so does every row with a result."""
    dates = set(fetched)
    return [i for i, d, reported in stored
            if not reported and d not in dates and any(abs((x - d).days) <= SAME_REPORT_DAYS for x in dates)]


def pick_relevant(rows: list[Any], today: date) -> Any | None:
    """The row a catalyst window is built on, from rows of one ticker in date order: the first one, except that a
    past date without a result is skipped when a later date of the same report exists (it moved)."""
    for i, r in enumerate(rows):
        if r.earnings_date < today and r.actual_eps is None and any(
                (x.earnings_date - r.earnings_date).days <= SAME_REPORT_DAYS for x in rows[i + 1:]):
            continue
        return r
    return None


def report_reaction(closes: list[tuple[date, float]], day: date, when: str | None) -> float | None:
    """% move over the first session that knew the report, from daily closes in date order: before the open = the
    report day against the close before it, after the close = the next session against the report day. None when the
    time of day is not known or a close is missing."""
    if when not in ("BMO", "AMC"):
        return None
    i = next((k for k, (d, _) in enumerate(closes) if d == day), None)
    if i is None:
        return None
    a, b = (i - 1, i) if when == "BMO" else (i, i + 1)
    if a < 0 or b >= len(closes) or not closes[a][1]:
        return None
    return round((closes[b][1] / closes[a][1] - 1) * 100, 2)


def split_reports(rows: list[Any], today: date, pending_days: int = 3) -> tuple[list[Any], list[Any]]:
    """(upcoming, reported) from stored rows in date order. Upcoming: the next date of each ticker, today included
    until its result is in. Reported: past or today's rows with a result, newest first, plus rows of the last
    `pending_days` still without one, unless a later date of the same report exists (it moved)."""
    by_ticker: dict[str, list[Any]] = {}
    for r in rows:
        by_ticker.setdefault(r.ticker, []).append(r)
    upcoming, reported = [], []
    for own in by_ticker.values():
        ahead = [r for r in own if r.earnings_date >= today and r.actual_eps is None]
        upcoming += ahead[:1]
        for r in own:
            if r.actual_eps is not None and r.earnings_date <= today:
                reported.append(r)
            elif (r.actual_eps is None and today - timedelta(days=pending_days) <= r.earnings_date < today
                  and not any(0 < (x.earnings_date - r.earnings_date).days <= SAME_REPORT_DAYS for x in own)):
                reported.append(r)
    upcoming.sort(key=lambda r: (r.earnings_date, r.ticker))
    reported.sort(key=lambda r: r.ticker)
    reported.sort(key=lambda r: r.earnings_date, reverse=True)
    return upcoming, reported


def report_before_expiry(expiry: date, earnings_date: date, earnings_time: str | None) -> bool:
    """Does the company report while the option is alive? After the close on the expiry day is too late."""
    return earnings_date < expiry or (earnings_date == expiry and earnings_time != "AMC")


async def next_earnings(session: AsyncSession, tickers: Iterable[str],
                        today: date | None = None) -> dict[str, tuple[date, str | None]]:
    """{ticker: (next stored earnings date from today on, BMO / AMC / None)}."""
    names = sorted(set(tickers))
    if not names:
        return {}
    res = await session.execute(
        select(EarningsCalendar.ticker, EarningsCalendar.earnings_date, EarningsCalendar.earnings_time)
        .where(EarningsCalendar.ticker.in_(names), EarningsCalendar.earnings_date >= (today or date.today()))
        .order_by(EarningsCalendar.earnings_date.asc())
    )
    out: dict[str, tuple[date, str | None]] = {}
    for t, d, when in res.all():
        out.setdefault(t, (d, when))
    return out


def _to_decimal(val: Any) -> Decimal | None:
    """Convert a value to Decimal, returning None for None/NaN/garbage."""
    if val is None:
        return None
    if isinstance(val, float) and (val != val or abs(val) == float("inf")):
        return None
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError):
        return None


def _sanitize_string_field(val: Any) -> str | None:
    """Convert a yfinance field to str, returning None for NaN/garbage.

    yfinance sometimes returns revenue estimates (large ints) in the
    fiscal_quarter field.  Drop pure-numeric values > 6 chars.
    """
    if val is None:
        return None
    # NaN check (NaN != NaN)
    if isinstance(val, float) and val != val:
        return None
    s = str(val).strip()
    if not s:
        return None
    # Drop large numeric strings (revenue estimates leaking into string fields)
    try:
        float(s)
        if len(s) > 6:
            return None
    except ValueError:
        pass
    return s


def _sanitize_earnings_time(val: Any) -> str | None:
    """Sanitize yfinance earnings_time — often a garbage float.

    Known good values: 'BMO', 'AMC', 'TAS' (time not supplied).
    If it's a float or unrecognizable string, return None.
    """
    if val is None:
        return None
    if isinstance(val, float):
        if val != val:  # NaN
            return None
        return None  # garbage float like 2.68593
    s = str(val).strip().upper()
    if s in ("BMO", "AMC", "TAS", "TNS"):
        return s
    # Check if it looks like a numeric string (garbage)
    try:
        float(s)
        return None
    except ValueError:
        pass
    return s if s else None


class EarningsCalendarService:
    """Fetches, stores, and queries earnings calendar data."""

    def __init__(self, session: AsyncSession, data_client: DataSourceClient) -> None:
        self._session = session
        self._data_client = data_client

    # ------------------------------------------------------------------
    # 1. Refresh calendar from external sources
    # ------------------------------------------------------------------

    async def refresh_calendar(self, tickers: list[str]) -> int:
        """Fetch earnings dates for *tickers* and upsert into the database.

        Stored dates the provider has since moved are removed (`moved_row_ids`), and a field the provider leaves
        empty (the Yahoo fallback has no EPS) keeps its stored value. Returns the count of records upserted.
        """
        loop = asyncio.get_event_loop()
        upserted = 0
        removed = 0

        for ticker in tickers:
            try:
                results: list[dict] = await loop.run_in_executor(
                    None, self._data_client.get_earnings_calendar, [ticker]
                )
            except Exception:
                logger.exception("Failed to fetch earnings calendar for %s", ticker)
                continue

            fetched: set[date] = set()
            for entry in results:
                raw_date = entry.get("earnings_date")
                if not raw_date:
                    continue

                try:
                    if isinstance(raw_date, date):
                        earnings_date = raw_date
                    else:
                        # Handle datetime strings — take date portion
                        earnings_date = date.fromisoformat(str(raw_date)[:10])
                except (ValueError, TypeError):
                    logger.warning(
                        "Unparseable earnings_date %r for %s — skipping",
                        raw_date,
                        ticker,
                    )
                    continue

                fetched.add(earnings_date)
                catalyst_window_start = earnings_date - timedelta(days=14)
                catalyst_window_end = earnings_date + timedelta(days=10)

                # Check for existing record (unique on ticker + earnings_date)
                stmt = select(EarningsCalendar).where(
                    EarningsCalendar.ticker == ticker,
                    EarningsCalendar.earnings_date == earnings_date,
                )
                result = await self._session.execute(stmt)
                existing = result.scalar_one_or_none()

                # yfinance may return float/NaN for string fields
                raw_time = entry.get("earnings_time")
                earnings_time = _sanitize_earnings_time(raw_time)
                raw_quarter = entry.get("fiscal_quarter")
                fiscal_quarter = _sanitize_string_field(raw_quarter)

                # EPS / revenue fields (populated by FMP, None from yfinance)
                consensus_eps = _to_decimal(entry.get("consensus_eps"))
                actual_eps = _to_decimal(entry.get("actual_eps"))
                consensus_revenue = _to_decimal(entry.get("consensus_revenue"))
                actual_revenue = _to_decimal(entry.get("actual_revenue"))

                # Calculate surprise percentage when both actual and consensus are available
                surprise_pct = None
                if actual_eps is not None and consensus_eps is not None and consensus_eps != 0:
                    raw = (actual_eps - consensus_eps) / abs(consensus_eps) * 100
                    # Clamp to column precision Numeric(10,4) — max ±999999
                    surprise_pct = max(Decimal("-999999"), min(Decimal("999999"), raw))

                if existing:
                    existing.catalyst_window_start = catalyst_window_start
                    existing.catalyst_window_end = catalyst_window_end
                    for field, value in (
                        ("earnings_time", earnings_time), ("fiscal_quarter", fiscal_quarter),
                        ("consensus_eps", consensus_eps), ("actual_eps", actual_eps),
                        ("consensus_revenue", consensus_revenue), ("actual_revenue", actual_revenue),
                        ("surprise_pct", surprise_pct),
                    ):
                        if value is not None:
                            setattr(existing, field, value)
                else:
                    record = EarningsCalendar(
                        ticker=ticker,
                        earnings_date=earnings_date,
                        earnings_time=earnings_time,
                        fiscal_quarter=fiscal_quarter,
                        catalyst_window_start=catalyst_window_start,
                        catalyst_window_end=catalyst_window_end,
                        consensus_eps=consensus_eps,
                        actual_eps=actual_eps,
                        consensus_revenue=consensus_revenue,
                        actual_revenue=actual_revenue,
                        surprise_pct=surprise_pct,
                    )
                    self._session.add(record)

                upserted += 1

            if fetched:
                stored = await self._session.execute(
                    select(EarningsCalendar.id, EarningsCalendar.earnings_date, EarningsCalendar.actual_eps)
                    .where(EarningsCalendar.ticker == ticker)
                )
                gone = moved_row_ids([(i, d, eps is not None) for i, d, eps in stored.all()], fetched)
                if gone:
                    await self._session.execute(delete(EarningsCalendar).where(EarningsCalendar.id.in_(gone)))
                    removed += len(gone)

        try:
            await self._session.flush()
        except Exception:
            logger.exception("Failed to flush earnings calendar upserts")
            await self._session.rollback()
            raise

        logger.info("Upserted %d earnings calendar records, removed %d moved dates", upserted, removed)
        return upserted

    # ------------------------------------------------------------------
    # 2. Get catalyst window for a single ticker
    # ------------------------------------------------------------------

    async def get_catalyst_window(self, ticker: str) -> dict | None:
        """Return the nearest relevant catalyst window for *ticker*.

        Relevant means the next upcoming earnings, or recent earnings
        still within T+10.  Returns ``None`` if no relevant record exists.
        """
        today = date.today()
        cutoff_past = today - timedelta(days=10)

        stmt = (
            select(EarningsCalendar)
            .where(
                EarningsCalendar.ticker == ticker,
                EarningsCalendar.earnings_date >= cutoff_past,
            )
            .order_by(EarningsCalendar.earnings_date.asc())
            .limit(6)
        )

        result = await self._session.execute(stmt)
        record = pick_relevant(list(result.scalars().all()), today)
        if record is None:
            return None

        window_status = self._compute_window_status(today, record.earnings_date)

        return {
            "ticker": record.ticker,
            "earnings_date": record.earnings_date,
            "earnings_time": record.earnings_time,
            "catalyst_window_start": record.catalyst_window_start,
            "catalyst_window_end": record.catalyst_window_end,
            "window_status": window_status,
        }

    # ------------------------------------------------------------------
    # 3. Get upcoming catalysts across all tickers
    # ------------------------------------------------------------------

    async def get_upcoming_catalysts(self, days: int = 14) -> list[dict]:
        """Return all earnings records within the next *days* calendar days."""
        today = date.today()
        horizon = today + timedelta(days=days)

        stmt = (
            select(EarningsCalendar)
            .where(
                EarningsCalendar.earnings_date >= today,
                EarningsCalendar.earnings_date <= horizon,
            )
            .order_by(EarningsCalendar.earnings_date.asc())
        )

        result = await self._session.execute(stmt)
        records = result.scalars().all()

        catalysts: list[dict] = []
        for rec in records:
            days_until = (rec.earnings_date - today).days
            window_status = self._compute_window_status(today, rec.earnings_date)
            catalysts.append(
                {
                    "ticker": rec.ticker,
                    "earnings_date": rec.earnings_date,
                    "earnings_time": rec.earnings_time,
                    "fiscal_quarter": rec.fiscal_quarter,
                    "consensus_eps": rec.consensus_eps,
                    "days_until": days_until,
                    "window_status": window_status,
                }
            )

        return catalysts

    # ------------------------------------------------------------------
    # 4. Detect peer earnings
    # ------------------------------------------------------------------

    async def detect_peer_earnings(self, ticker: str) -> list[dict]:
        """Find same-sector peers with earnings within +/- 5 days of *ticker*."""
        # Identify the sector for the given ticker
        sector_name: str | None = None
        sector_tickers: list[str] = []

        for name, cfg in SECTORS.items():
            if ticker in cfg["universe"]:
                sector_name = name
                sector_tickers = [t for t in cfg["universe"] if t != ticker]
                break

        if not sector_name or not sector_tickers:
            logger.debug("No sector peers found for %s", ticker)
            return []

        # Find the ticker's nearest upcoming earnings
        today = date.today()
        stmt = (
            select(EarningsCalendar)
            .where(
                EarningsCalendar.ticker == ticker,
                EarningsCalendar.earnings_date >= today - timedelta(days=5),
            )
            .order_by(EarningsCalendar.earnings_date.asc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        anchor = result.scalar_one_or_none()

        if anchor is None:
            logger.debug("No upcoming earnings found for %s", ticker)
            return []

        window_start = anchor.earnings_date - timedelta(days=5)
        window_end = anchor.earnings_date + timedelta(days=5)

        # Query peers with earnings in that window
        peer_stmt = (
            select(EarningsCalendar)
            .where(
                EarningsCalendar.ticker.in_(sector_tickers),
                EarningsCalendar.earnings_date >= window_start,
                EarningsCalendar.earnings_date <= window_end,
            )
            .order_by(EarningsCalendar.earnings_date.asc())
        )

        peer_result = await self._session.execute(peer_stmt)
        peers = peer_result.scalars().all()

        return [
            {
                "ticker": p.ticker,
                "earnings_date": p.earnings_date,
                "earnings_time": p.earnings_time,
                "days_offset": (p.earnings_date - anchor.earnings_date).days,
            }
            for p in peers
        ]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_window_status(today: date, earnings_date: date) -> str:
        """Derive the catalyst window status relative to *today*.

        Returns one of: APPROACHING, ACTIVE, POST, NONE.
        """
        days_diff = (earnings_date - today).days

        if days_diff > 14:
            return "APPROACHING"
        elif days_diff >= 0:
            # Within T-14 to T-0 (inclusive of earnings day)
            return "ACTIVE"
        elif days_diff >= -10:
            # T+1 to T+10 after earnings
            return "POST"
        else:
            return "NONE"
