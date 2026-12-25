"""Exit watch: tells the owner when an open option position has reached one of their own exit limits.

Every 5 minutes of the regular session (services/scheduler.py) each user's OPEN calls and puts are priced (exact
contract from MarketData, Yahoo's last trade when it cannot) and three things are checked:

  PRICE     the price is `exit_drop_pct` (default 20%) or more below the best price seen since the position is
            followed. The premium paid is the floor of that best price, so this is the loss limit at first and a
            trailing stop once the option has gained. A `stop_loss` saved with the position counts as well when it
            can be an option price (below the best price; the form also takes stock prices). `entry_price` is never
            used: for options opened from a recommendation it is the stock's price.
  TIME      `exit_days_left` (default 3) calendar days or fewer to expiry.
  EARNINGS  the company reports before the option expires (services/earnings_calendar.next_earnings).

It is a reminder, not an order: nothing here sells, and only positions recorded in the app are followed. Alerts go out
through services/alerts._dispatch_alert under the `exit_watch` key: price and time at most once a day per position while
the condition holds, earnings when first known and again on the last day before the report. One that Discord refused is
tried again on the next check. The best price only moves on a two-sided quote with a spread of at most MAX_PEAK_SPREAD,
so one wide opening quote cannot set a level the option never traded at; the check itself uses any price.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from db.connection import async_session
from db.models import Position, User, UserPreferences
from radar import calendar_nyse as cal
from services.earnings_calendar import next_earnings, report_before_expiry
from utils.data_sources import DataSourceClient

logger = logging.getLogger(__name__)

DEFAULT_DROP_PCT = 20
DEFAULT_DAYS_LEFT = 3
MAX_PEAK_SPREAD = 0.20
SKIP_AFTER_OPEN_S = 300      # opening quotes are wide and move fast


@dataclass(frozen=True)
class Limits:
    enabled: bool
    drop_pct: int
    days_left: int


def limits(cfg: dict[str, Any] | None) -> Limits:
    """The user's exit limits from alerts_config; the defaults where a row saved before this feature has no key."""
    cfg = cfg or {}
    return Limits(bool(cfg.get("exit_watch", True)), int(cfg.get("exit_drop_pct", DEFAULT_DROP_PCT)),
                  int(cfg.get("exit_days_left", DEFAULT_DAYS_LEFT)))


def is_open_option(pos: Position) -> bool:
    return pos.status == "OPEN" and pos.position_type in ("CALL", "PUT") and bool(pos.expiry)


def price_paid(pos: Position) -> float | None:
    return float(pos.premium_paid) if pos.premium_paid else None


def best_price(pos: Position) -> float | None:
    """None until there is something to measure from: no premium saved and no quote seen yet."""
    return max(price_paid(pos) or 0.0, float(pos.peak_price or 0)) or None


def exit_level(pos: Position, drop_pct: int) -> float | None:
    """The option price at which the price check fires: the drop from the best price, or the saved stop if higher."""
    best = best_price(pos)
    if best is None:
        return None
    stop = float(pos.stop_loss or 0)
    return round(max(best * (1 - drop_pct / 100), stop if stop < best else 0.0), 2)


def update_peak(pos: Position, mark: dict[str, Any], now: datetime) -> bool:
    """Raise the best price from one mark (`services/pnl.mark_option_positions`); True when it moved."""
    bid, ask, price = mark.get("bid"), mark.get("ask"), mark.get("price")
    if mark.get("basis") != "mid" or not bid or not ask or not price or (ask - bid) / price > MAX_PEAK_SPREAD:
        return False
    if price <= (best_price(pos) or 0):
        return False
    pos.peak_price, pos.peak_at = Decimal(str(round(price, 2))), now
    return True


def _name(pos: Position) -> str:
    strike = f"{float(pos.strike_price or 0):g}"
    return f"${strike} {pos.position_type.lower()}, {pos.expiry.day} {pos.expiry:%b %Y}"


def checks(pos: Position, price: float | None, basis: str | None, lim: Limits,
           report: tuple[date, str | None] | None, today: date) -> list[tuple[str, dict[str, Any]]]:
    """[(alert_log key, payload)] for one open position. Pure: no clock, no database."""
    out: list[tuple[str, dict[str, Any]]] = []
    paid, best = price_paid(pos), best_price(pos)
    base = {"position_id": pos.id, "contract": _name(pos), "paid": paid}
    level = exit_level(pos, lim.drop_pct)
    if price is not None and level is not None and price <= level:
        out.append((f"exit_price:{pos.id}:{today.isoformat()}", {
            **base, "reason": "price", "price": round(price, 2), "basis": basis, "best": round(best, 2),
            "level": level, "drop_pct": round((best - price) / best * 100), "limit_pct": lim.drop_pct,
            "own_stop": level > round(best * (1 - lim.drop_pct / 100), 2),
            "pnl_pct": round((price - paid) / paid * 100) if paid else None,
            "pnl": round((price - paid) * 100 * pos.quantity) if paid else None}))
    left = (pos.expiry - today).days
    if 0 <= left <= lim.days_left:
        out.append((f"exit_time:{pos.id}:{today.isoformat()}", {**base, "reason": "time", "days_left": left}))
    if report and report_before_expiry(pos.expiry, *report):
        when, timing = report
        eve = previous_session(when) if timing != "AMC" else when     # the last session to act in
        stage = "last" if today >= eve else "known"
        out.append((f"exit_earnings:{pos.id}:{when.isoformat()}:{stage}", {
            **base, "reason": "earnings", "earnings_date": when.isoformat(), "timing": timing, "last_day": stage == "last"}))
    return out


def previous_session(d: date) -> date:
    return cal.previous_sessions(d, 1)[-1].day


def message(ticker: str, p: dict[str, Any]) -> str:
    """The Discord line."""
    head = f"🔔 **{ticker}** {p.get('contract')}"
    if p.get("reason") == "price":
        why = (f"at or below your saved stop of ${p['level']:.2f}" if p.get("own_stop") else
               f"down {p['drop_pct']}% from {'what you paid' if p['best'] == p['paid'] else 'its best price'} "
               f"(${p['best']:.2f}). Your limit is {p['limit_pct']}%")
        quote = "" if p.get("basis") == "mid" else " (last trade, may be out of date)"
        result = "" if p.get("pnl") is None else (
            f"Result so far: {p['pnl_pct']:+d}% ({'-' if p['pnl'] < 0 else '+'}${abs(p['pnl']):,}). ")
        return f"{head}: now ${p['price']:.2f}{quote}, {why}.\n{result}Check the live price and decide whether to sell."
    if p.get("reason") == "time":
        n = p["days_left"]
        left = "expires today" if n == 0 else f"{n} day{'s' if n != 1 else ''} to expiry"
        return f"{head}: {left}. Options lose value fastest now. Decide whether to sell."
    when = date.fromisoformat(p["earnings_date"])
    timing = {"BMO": " before the open", "AMC": " after the close"}.get(p.get("timing") or "", "")
    tail = " This is the last session before the report." if p.get("last_day") else ""
    return (f"{head}: the company reports on {when.day} {when:%b}{timing}, before this option expires. "
            f"Option prices often drop right after a report.{tail}")


def watching(now: float) -> bool:
    """Inside the regular session (holidays and half days included), past the first minutes."""
    s = cal.session_for(datetime.fromtimestamp(now, timezone.utc).astimezone(cal.ET).date())
    return s is not None and s.open_epoch + SKIP_AFTER_OPEN_S <= now <= s.close_epoch


async def run_exit_watch(now: float | None = None, client: DataSourceClient | None = None) -> dict[str, int]:
    """One check of every followed position. Prices and best prices are saved before any alert goes out."""
    from services.alerts import _ALERT_TIER_MIN, _dispatch_alert, _tier_meets_min
    from services.entitlements import get_entitlements_for, get_subscription, get_tier_for
    from services.pnl import mark_option_positions

    now = time.time() if now is None else now
    out = {"positions": 0, "priced": 0, "alerts": 0}
    if not watching(now):
        return out
    at = datetime.fromtimestamp(now, timezone.utc)
    today = at.astimezone(cal.ET).date()
    own_client = client is None
    async with async_session() as session:
        rows = (await session.execute(
            select(Position).join(User, User.id == Position.user_id).where(
                User.is_active.is_(True), Position.status == "OPEN", Position.position_type.in_(("CALL", "PUT")),
                Position.expiry >= today).order_by(Position.id))).scalars().all()
        followed: dict[int, tuple[dict, Limits]] = {}
        for uid in {p.user_id for p in rows}:
            user = await session.get(User, uid)
            pref = (await session.execute(
                select(UserPreferences).where(UserPreferences.user_id == uid))).scalars().first()
            cfg = dict((pref.alerts_config if pref else None) or {})
            tier = get_tier_for(user, await get_subscription(session, user))
            allowed = tier == "ADMIN" or (get_entitlements_for(tier).alerts_enabled
                                          and _tier_meets_min(tier, _ALERT_TIER_MIN.get("exit_watch")))
            lim = limits(cfg)
            if allowed and lim.enabled:
                followed[uid] = (cfg, lim)
        rows = [p for p in rows if p.user_id in followed]
        out["positions"] = len(rows)
        if not rows:
            return out
        reports = await next_earnings(session, [p.ticker for p in rows], today)
        await session.commit()                       # no transaction stays open while the quotes are fetched

        marks: dict[int, dict] = {}
        client = client or DataSourceClient()
        try:
            out["priced"] = await mark_option_positions(rows, client, use_marketdata=True, consumer="exit_watch",
                                                        marks=marks)
        finally:
            if own_client:
                client.close()
        for p in rows:
            if p.id in marks:
                update_peak(p, marks[p.id], at)
        await session.flush()
        still_open = set((await session.execute(     # the owner may have closed one meanwhile
            select(Position.id).where(Position.id.in_([p.id for p in rows]), Position.status == "OPEN"))).scalars())
        todo = [(p.user_id, p.ticker, key, payload) for p in rows if p.id in still_open
                for key, payload in checks(p, (marks.get(p.id) or {}).get("price"), (marks.get(p.id) or {}).get("basis"),
                                           followed[p.user_id][1], reports.get(p.ticker), today)]
        await session.commit()

        for uid, ticker, key, payload in todo:       # one commit per alert: the message is already out
            try:
                user = await session.get(User, uid)
                if await _dispatch_alert(session, user, followed[uid][0], "exit_watch", ticker, key, payload,
                                         retry_undelivered=True):
                    out["alerts"] += 1
                await session.commit()
            except Exception:
                logger.exception("exit alert failed key=%s", key)
                await session.rollback()
    if out["alerts"] or out["priced"] < out["positions"]:
        logger.info("Exit watch: %s", out)
    return out
