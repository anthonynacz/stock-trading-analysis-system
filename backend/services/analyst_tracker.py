"""Service for tracking analyst rating changes and persisting them."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import AnalystRating
from radar import calendar_nyse as nyse
from utils.data_sources import DataSourceClient
from utils.scoring import calculate_impact_score, classify_rating_type, get_firm_tier

logger = logging.getLogger(__name__)


def scored_only():
    """The rows a score may read. Yahoo's (price targets, more firms) are shown only, until a test on new dates says
    they predict something: every score reader of `analyst_ratings` uses this condition."""
    return AnalystRating.source.is_distinct_from("yahoo")


LATE_SESSIONS = 5       # a rating that reached us late still counts when it is dated within this many sessions


def recent_window(now: datetime) -> tuple[datetime, datetime]:
    """(start of the previous trading session's date, start of the date LATE_SESSIONS sessions back).

    The feeds date a rating by day (00:00 UTC). Counting 48 hours lost Friday's ratings on Monday, and every rating
    a feed published a day or two late."""
    today = now.astimezone(nyse.ET).date()
    days = [s.day for s in nyse.previous_sessions(today, LATE_SESSIONS)]
    return tuple(datetime(d.year, d.month, d.day, tzinfo=timezone.utc) for d in (days[-1], days[0]))


def is_recent(published: datetime, detected: datetime, now: datetime) -> bool:
    """Dated today or in the previous session, or first seen since then and not older than LATE_SESSIONS sessions."""
    prev, late = recent_window(now)
    return published >= prev or (detected >= prev and published >= late)


def _firm_key(name: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", "", (name or "").lower()).split()
    return words[0] if words else ""


def merge_for_display(rows: list[AnalystRating], limit: int = 12) -> list[AnalystRating]:
    """Yahoo's rows plus the feed rows it lacks (same firm within a day), newest first, no row without a firm."""
    named = [r for r in rows if (r.analyst_firm or "").strip()]
    yahoo = [r for r in named if r.source == "yahoo"]
    rest = [r for r in named if r.source != "yahoo" and not any(
        _firm_key(y.analyst_firm) == _firm_key(r.analyst_firm)
        and abs((y.published_at - r.published_at).total_seconds()) <= 36 * 3600 for y in yahoo)]
    return sorted(yahoo + rest, key=lambda r: r.published_at, reverse=True)[:limit]


# Words firms use for the same grade, lowest first. Two firms' "Outperform" and "Buy" are the same step here.
_GRADES: tuple[frozenset[str], ...] = tuple(frozenset(g.split("|")) for g in (
    "strong sell",
    "sell|underperform|underweight|reduce|negative|below average|sector underperform|market underperform|underperformer",
    "hold|neutral|equal weight|equalweight|market perform|sector perform|peer perform|sector weight|perform|in line|inline|mixed|average|fair value",
    "buy|outperform|overweight|positive|accumulate|add|above average|sector outperform|market outperform|outperformer|speculative buy|long term buy",
    "strong buy|top pick|conviction buy",
))


def _grade(name: str | None) -> int | None:
    n = " ".join((name or "").lower().replace("-", " ").split())
    return next((i for i, words in enumerate(_GRADES) if n in words), None)


def rating_change(previous_rating: str | None, new_rating: str | None, previous_pt, new_pt) -> str | None:
    """UPGRADE, DOWNGRADE, NEW (coverage started), TARGET_UP, TARGET_DOWN, or None when nothing moved. Shown only: the
    score has its own reading (recommendation_engine._is_upgrade)."""
    was, now = _grade(previous_rating), _grade(new_rating)
    if was is not None and now is not None and was != now:
        return "UPGRADE" if now > was else "DOWNGRADE"
    if not (previous_rating or "").strip() and now is not None:
        return "NEW"
    if previous_pt and new_pt and previous_pt != new_pt:
        return "TARGET_UP" if new_pt > previous_pt else "TARGET_DOWN"
    return None


def changes_for_display(rows: list[AnalystRating], held: set[str]) -> list[dict]:
    """What analysts changed, all names together: newest day first, rating changes ahead of targets within a day."""
    by_ticker: dict[str, list[AnalystRating]] = {}
    for r in rows:
        by_ticker.setdefault(r.ticker, []).append(r)
    out = []
    for ticker, own in by_ticker.items():
        for r in merge_for_display(own, limit=len(own)):
            change = rating_change(r.previous_rating, r.new_rating, r.previous_pt, r.new_pt)
            if change is None:
                continue
            at = r.published_at.astimezone(timezone.utc)
            # the feeds give a day only (00:00 UTC); Yahoo gives the time
            day = at.date() if (at.hour, at.minute) == (0, 0) else at.astimezone(nyse.ET).date()
            out.append({"id": r.id, "ticker": ticker, "held": ticker in held, "firm": r.analyst_firm, "date": day.isoformat(),
                        "change": change, "previous_rating": r.previous_rating or None, "new_rating": r.new_rating or None,
                        "previous_pt": float(r.previous_pt) if r.previous_pt else None,
                        "new_pt": float(r.new_pt) if r.new_pt else None})
    order = {"UPGRADE": 0, "DOWNGRADE": 0, "NEW": 1}
    out.sort(key=lambda c: (order.get(c["change"], 2), c["ticker"], c["firm"]))
    out.sort(key=lambda c: c["date"], reverse=True)
    return out


def insider_summary(trades: list[dict] | None, today: date, days: int = 90) -> dict | None:
    """Open-market purchases and sales of the last `days` (awards, exercises and gifts left out); None = no answer."""
    if trades is None:
        return None
    kept = []
    for t in trades:
        try:
            day = date.fromisoformat(str(t.get("date") or "")[:10])
        except ValueError:
            continue
        if t.get("side") in ("BUY", "SELL") and 0 <= (today - day).days <= days:
            kept.append({"date": day, "name": str(t.get("name") or "").strip(), "title": str(t.get("title") or "").strip(),
                         "side": t["side"], "value": abs(t["value"]) if t.get("value") else None})
    kept.sort(key=lambda t: t["date"], reverse=True)

    def total(side: str) -> float:
        return sum(t["value"] or 0 for t in kept if t["side"] == side)

    def people(side: str) -> int:
        return len({t["name"].lower() for t in kept if t["side"] == side})
    return {"days": days, "buyers": people("BUY"), "sellers": people("SELL"), "bought": total("BUY"), "sold": total("SELL"),
            "latest": kept[:5]}


class AnalystTracker:
    """Scans for new analyst ratings, scores them, and persists to the DB."""

    def __init__(self, session: AsyncSession, data_client: DataSourceClient) -> None:
        self._session = session
        self._data_client = data_client

    # ------------------------------------------------------------------ #
    # Scan & persist
    # ------------------------------------------------------------------ #

    async def scan_ratings(self, tickers: list[str]) -> list[AnalystRating]:
        """Fetch ratings for each ticker, deduplicate, and persist new ones.

        Returns the list of newly inserted ``AnalystRating`` objects.
        """
        all_new: list[AnalystRating] = []
        loop = asyncio.get_event_loop()

        for ticker in tickers:
            try:
                raw_ratings: list[dict] = await loop.run_in_executor(
                    None, self._data_client.get_analyst_ratings, ticker
                )
            except Exception:
                logger.exception("Failed to fetch ratings for %s", ticker)
                continue

            history: list[dict] = await loop.run_in_executor(None, self._data_client.get_rating_history, ticker)

            for raw in [*raw_ratings, *history]:
                try:
                    rating_obj = await self._process_rating(raw)
                    if rating_obj is not None:
                        all_new.append(rating_obj)
                except Exception:
                    logger.exception(
                        "Failed to process rating for %s from %s",
                        ticker,
                        raw.get("firm", "unknown"),
                    )

        if all_new:
            await self._session.flush()
            logger.info("Persisted %d new analyst ratings", len(all_new))

        return all_new

    async def _process_rating(self, raw: dict) -> AnalystRating | None:
        """Transform a raw rating dict into an ORM object and persist it.

        Returns ``None`` if the rating already exists in the database.
        """
        ticker: str = raw.get("ticker", "")
        firm: str = raw.get("firm", "")
        previous_rating: str | None = raw.get("previous_rating") or None
        new_rating: str | None = raw.get("new_rating") or None
        previous_pt = raw.get("previous_pt")
        new_pt = raw.get("new_pt")

        # Parse published_at
        published_raw = raw.get("published_at", "")
        if isinstance(published_raw, str) and published_raw:
            try:
                published_at = datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
            except ValueError:
                published_at = datetime.now(tz=timezone.utc)
        elif isinstance(published_raw, datetime):
            published_at = published_raw
        else:
            published_at = datetime.now(tz=timezone.utc)

        if published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=timezone.utc)
        source = raw.get("source")
        same_origin = AnalystRating.source == "yahoo" if source == "yahoo" else scored_only()

        # Deduplicate: same ticker + firm + published_at already in DB?
        existing = await self._session.execute(
            select(AnalystRating.id).where(
                AnalystRating.ticker == ticker,
                AnalystRating.analyst_firm == firm,
                AnalystRating.published_at == published_at,
                same_origin,
            ).limit(1)
        )
        if existing.scalar_one_or_none() is not None:
            return None

        # Scoring
        rating_type = classify_rating_type(previous_rating, new_rating)
        firm_tier = get_firm_tier(firm)

        pt_change_pct = 0.0
        if previous_pt is not None and new_pt is not None:
            try:
                prev = float(previous_pt)
                curr = float(new_pt)
                if prev != 0:
                    pt_change_pct = ((curr - prev) / prev) * 100.0
            except (TypeError, ValueError):
                pt_change_pct = 0.0

        impact_score = calculate_impact_score(rating_type, firm_tier, pt_change_pct)

        # Build ORM object
        obj = AnalystRating(
            ticker=ticker,
            analyst_firm=firm,
            analyst_name=raw.get("analyst_name") or None,
            rating_type=rating_type,
            previous_rating=previous_rating,
            new_rating=new_rating,
            previous_pt=Decimal(str(previous_pt)) if previous_pt is not None else None,
            new_pt=Decimal(str(new_pt)) if new_pt is not None else None,
            firm_tier=firm_tier,
            published_at=published_at,
            impact_score=Decimal(str(round(impact_score, 2))),
            source=source,
        )
        self._session.add(obj)
        return obj

    # ------------------------------------------------------------------ #
    # Queries
    # ------------------------------------------------------------------ #

    async def get_recent_ratings(self, ticker: str | None = None) -> list[AnalystRating]:
        """The scored ratings a recommendation reads (`is_recent`, in SQL), newest first."""
        prev, late = recent_window(datetime.now(tz=timezone.utc))
        stmt = (
            select(AnalystRating)
            .where(
                or_(AnalystRating.published_at >= prev,
                    and_(AnalystRating.detected_at >= prev, AnalystRating.published_at >= late)),
                scored_only(),
            )
            .order_by(AnalystRating.published_at.desc())
        )
        if ticker is not None:
            stmt = stmt.where(AnalystRating.ticker == ticker)

        result = await self._session.execute(stmt)
        return list(result.scalars().all())
