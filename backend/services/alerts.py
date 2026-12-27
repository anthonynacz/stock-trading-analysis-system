"""Alerts worker.

Periodic scanner that detects per-user trigger conditions, dedups via
`alert_log`, and dispatches via the delivery layer. Delivery goes to the
user's Discord webhook when `alerts_config.channel == "discord"` and
`discord_webhook_url` is set (services/delivery.py); otherwise it falls back
to the structured-log email stub. Cron runs every 30 minutes during market
hours (06:00–17:30 ET) — see services/scheduler.py.

Triggers (one entry in alerts_config gates each):
  - rec_change         — today's action differs from yesterday's for a held/watched ticker
  - conviction_breach  — abs(today's weighted conviction) >= alerts_config.conviction_threshold
  - earnings_proximity — earnings within alerts_config.earnings_days_before for held/watched
  - unusual_flow       — options_snapshots.unusual_activity flips True
  - news_spike         — news_sentiment magnitude >= 0.5 today
  - insider_filing     — new analyst_ratings or insider entries (not yet — placeholder)
  - radar_entry        — a stock enters the Momentum Radar. Market-wide, not
                         scope-filtered, and NOT scanned here: the radar worker
                         pushes it via dispatch_radar_entries after each tick.
  - exit_watch         — an open option reached one of the user's exit limits (price,
                         days left, earnings before expiry). NOT scanned here:
                         services/exit_watch.py checks every 5 minutes of the session.

Tier gating: an alert fires only if the user's tier permits it
(`ALERT_KEYS[k].tier_min` from services/preferences.py). Alerts saved by a
FREE user are persisted to prefs but never delivered until they upgrade.

Dedup keys are deterministic so duplicate detection is cheap. Examples:
  rec_change:NVDA:2026-05-07:HOLD->BUY   (one fire per same-day flip)
  conviction_breach:NVDA:2026-05-07:+72  (one fire per breach value)
  earnings_proximity:NVDA:2026-05-12:T-3 (one fire per (ticker, earnings_date, days))
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from db.connection import async_session
from db.models import (
    AlertLog,
    EarningsCalendar,
    MarketNews,
    NewsTickerRelevance,
    OptionsSnapshot,
    Position,
    Recommendation,
    User,
    UserPreferences,
    Watchlist,
)
from db.news_sets import legacy_news
from services.delivery import send_discord
from services.entitlements import (
    get_entitlements_for,
    get_subscription,
    get_tier_for,
)
from services.preferences import (
    ALERT_KEYS,
    apply_signal_weights,
    get_signal_group_weights,
)
from utils.labels import action_label

logger = logging.getLogger(__name__)


# Tier ordering (mirror of frontend SettingsPage TIER_RANK)
_TIER_RANK = {"FREE": 0, "STARTER": 1, "PRO": 2, "PREMIUM": 3, "ADMIN": 99}


def _tier_meets_min(current: str, min_tier: str | None) -> bool:
    if not min_tier:
        return True
    return _TIER_RANK.get(current, 0) >= _TIER_RANK.get(min_tier, 0)


_ALERT_TIER_MIN: dict[str, str] = {a["key"]: a.get("tier_min") for a in ALERT_KEYS}


# ── Dispatch ────────────────────────────────────────────────────────────────

def _format_alert(alert_type: str, ticker: str | None, payload: dict[str, Any]) -> str:
    """Human-readable one-liner for outbound delivery (Discord)."""
    t = ticker or "?"
    if alert_type == "rec_change":
        return f"📊 **{t}** signal summary: {action_label(payload.get('prev'))} → {action_label(payload.get('now'))}"
    if alert_type == "conviction_breach":
        return (f"🚨 **{t}** conviction {payload.get('conviction'):+} "
                f"crossed your threshold ({payload.get('threshold')})")
    if alert_type == "earnings_proximity":
        return (f"📅 **{t}** earnings in {payload.get('days_until')}d "
                f"({payload.get('earnings_date')})")
    if alert_type == "unusual_flow":
        detail = payload.get("detail") or "unusual options activity"
        return (f"🐋 **{t}** {detail} — calls {payload.get('call_volume')} "
                f"/ puts {payload.get('put_volume')}")
    if alert_type == "news_spike":
        msg = (f"📰 **{t}** news spike ({payload.get('sentiment'):+.2f} "
               f"{payload.get('source') or ''}): {payload.get('headline')}")
        rec = payload.get("rec_change")
        if rec:
            msg += (f"\n↪ Signals: {action_label(rec.get('prior_action'))} → **{action_label(rec.get('action'))}** "
                    f"(conv {rec.get('prior_conviction'):+.0f} → {rec.get('conviction'):+.0f})")
        link = payload.get("link")
        if link:
            msg += f"\n{link}"
        return msg
    if alert_type == "radar_entry":
        arrow = "↓" if payload.get("direction") == "down" else "↑"
        msg = f"📡 **{t}** racing {arrow}"
        if payload.get("detail"):
            msg += f" — {payload['detail']}"
        if payload.get("intensity") is not None:
            msg += f" (intensity {payload['intensity']})"
        link = payload.get("link")
        if link:
            msg += f"\n{link}"
        return msg
    if alert_type == "exit_watch":
        from services.exit_watch import message
        return message(t, payload)
    return f"🔔 **{t}** {alert_type}: {payload}"


async def _dispatch_alert(
    session: AsyncSession,
    user: User,
    cfg: dict[str, Any],
    alert_type: str,
    ticker: str | None,
    key: str,
    payload: dict[str, Any],
    *,
    retry_undelivered: bool = False,
) -> bool:
    """Insert into alert_log (dedup) and deliver. Returns True iff a NEW
    alert was recorded (false on dedup hit).

    With `retry_undelivered` (the exit watch) a key whose Discord send failed
    is sent again and its row updated; True then means it went out this time.

    Delivery: Discord webhook when cfg selects it, else email log stub.
    The alert_log row is written either way — `delivered` records whether
    the outbound send succeeded, so failed webhooks are auditable.

    The unique constraint on (user_id, key) is the dedup primitive — we
    rely on IntegrityError to short-circuit duplicates without a SELECT-
    then-INSERT race.
    """
    # Check existence first (cheap; avoids loud rollback log noise on dup)
    existing = await session.execute(
        select(AlertLog).where(
            AlertLog.user_id == user.id, AlertLog.key == key,
        )
    )
    row = existing.scalars().first()
    if row is not None and (row.delivered or not retry_undelivered):
        return False

    webhook = cfg.get("discord_webhook_url") if cfg.get("channel") == "discord" else None
    if webhook:
        delivered = await send_discord(webhook, _format_alert(alert_type, ticker, payload))
        channel = "discord"
        if not delivered:
            logger.warning(
                "Discord alert delivery failed user=%s key=%s — logged undelivered",
                user.email, key,
            )
    else:
        delivered = True  # stub-delivered immediately
        channel = "email_log_stub"
        logger.info(
            "ALERT_STUB user=%s type=%s ticker=%s key=%s payload=%s",
            user.email, alert_type, ticker, key, payload,
        )

    if row is not None:
        row.payload, row.delivered, row.delivery_channel = payload, delivered, channel
        await session.flush()
        return delivered

    log = AlertLog(
        user_id=user.id,
        alert_type=alert_type,
        ticker=ticker,
        key=key,
        payload=payload,
        delivered=delivered,
        delivery_channel=channel,
    )
    session.add(log)
    await session.flush()
    return True


# ── Detectors ───────────────────────────────────────────────────────────────

async def _scan_rec_change(
    session: AsyncSession, user: User, cfg: dict[str, Any],
    scope_tickers: set[str], weights: dict[str, float],
) -> int:
    """Today's weighted_action != yesterday's weighted_action for a ticker
    in the user's scope. Fires once per (ticker, date, transition)."""
    if not scope_tickers:
        return 0
    today = date.today()
    yesterday = today - timedelta(days=1)
    res = await session.execute(
        select(Recommendation).where(
            Recommendation.ticker.in_(scope_tickers),
            Recommendation.recommendation_date.in_([today, yesterday]),
        )
    )
    by_ticker_date: dict[tuple[str, date], Recommendation] = {}
    for r in res.scalars():
        by_ticker_date[(r.ticker, r.recommendation_date)] = r

    fires = 0
    for ticker in scope_tickers:
        today_rec = by_ticker_date.get((ticker, today))
        prev_rec = by_ticker_date.get((ticker, yesterday))
        if today_rec is None or prev_rec is None:
            continue
        # Apply user's signal weights to both for comparable action values
        _, today_action, _ = apply_signal_weights(
            float(today_rec.conviction_score or 0), today_rec.action, today_rec.signals, weights,
        )
        _, prev_action, _ = apply_signal_weights(
            float(prev_rec.conviction_score or 0), prev_rec.action, prev_rec.signals, weights,
        )
        if today_action == prev_action:
            continue
        key = f"rec_change:{ticker}:{today.isoformat()}:{prev_action}->{today_action}"
        sent = await _dispatch_alert(
            session, user, cfg, "rec_change", ticker, key,
            {"prev": prev_action, "now": today_action},
        )
        if sent:
            fires += 1
    return fires


async def _scan_conviction_breach(
    session: AsyncSession,
    user: User,
    cfg: dict[str, Any],
    scope_tickers: set[str],
    weights: dict[str, float],
    threshold: int,
) -> int:
    """Today's weighted conviction crosses |threshold| for a scope ticker."""
    if not scope_tickers or threshold <= 0:
        return 0
    today = date.today()
    res = await session.execute(
        select(Recommendation).where(
            Recommendation.ticker.in_(scope_tickers),
            Recommendation.recommendation_date == today,
        )
    )
    fires = 0
    for r in res.scalars():
        new_conv, _, _ = apply_signal_weights(
            float(r.conviction_score or 0), r.action, r.signals, weights,
        )
        if abs(new_conv) < threshold:
            continue
        key = f"conviction_breach:{r.ticker}:{today.isoformat()}:{int(round(new_conv))}"
        sent = await _dispatch_alert(
            session, user, cfg, "conviction_breach", r.ticker, key,
            {"conviction": round(new_conv, 1), "threshold": threshold},
        )
        if sent:
            fires += 1
    return fires


async def _scan_earnings_proximity(
    session: AsyncSession,
    user: User,
    cfg: dict[str, Any],
    scope_tickers: set[str],
    days_before: int,
) -> int:
    """Earnings within `days_before` days for a scope ticker."""
    if not scope_tickers or days_before < 0:
        return 0
    today = date.today()
    horizon = today + timedelta(days=days_before)
    res = await session.execute(
        select(EarningsCalendar).where(
            EarningsCalendar.ticker.in_(scope_tickers),
            EarningsCalendar.earnings_date.between(today, horizon),
        )
    )
    fires = 0
    for ec in res.scalars():
        days_until = (ec.earnings_date - today).days
        key = f"earnings_proximity:{ec.ticker}:{ec.earnings_date.isoformat()}:T-{days_until}"
        sent = await _dispatch_alert(
            session, user, cfg, "earnings_proximity", ec.ticker, key,
            {"earnings_date": ec.earnings_date.isoformat(), "days_until": days_until,
             "fiscal_quarter": ec.fiscal_quarter},
        )
        if sent:
            fires += 1
    return fires


async def _scan_unusual_flow(
    session: AsyncSession, user: User, cfg: dict[str, Any], scope_tickers: set[str]
) -> int:
    """Today's options snapshot has unusual_activity=True. One fire per
    (ticker, date) — won't repeat on subsequent scans the same day."""
    if not scope_tickers:
        return 0
    today_start = datetime.now(tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    res = await session.execute(
        select(OptionsSnapshot).where(
            OptionsSnapshot.ticker.in_(scope_tickers),
            OptionsSnapshot.unusual_activity.is_(True),
            OptionsSnapshot.snapshot_time >= today_start,
        )
    )
    fires = 0
    seen: set[str] = set()
    for snap in res.scalars():
        if snap.ticker in seen:
            continue
        seen.add(snap.ticker)
        key = f"unusual_flow:{snap.ticker}:{date.today().isoformat()}"
        sent = await _dispatch_alert(
            session, user, cfg, "unusual_flow", snap.ticker, key,
            {"detail": snap.unusual_activity_detail,
             "call_volume": snap.total_call_volume,
             "put_volume": snap.total_put_volume},
        )
        if sent:
            fires += 1
    return fires


async def _scan_news_spike(
    session: AsyncSession, user: User, cfg: dict[str, Any], scope_tickers: set[str]
) -> int:
    """News with FinBERT |sentiment| >= 0.5 today, mapped to scope tickers
    via news_ticker_relevance."""
    if not scope_tickers:
        return 0
    cutoff = datetime.now(tz=timezone.utc) - timedelta(hours=24)
    res = await session.execute(
        select(MarketNews, NewsTickerRelevance.ticker)
        .join(NewsTickerRelevance, NewsTickerRelevance.news_id == MarketNews.id)
        .where(
            NewsTickerRelevance.ticker.in_(scope_tickers),
            MarketNews.published_at >= cutoff,
            legacy_news(),
        )
    )
    fires = 0
    for news, ticker in res.all():
        score = float(news.sentiment_score) if news.sentiment_score is not None else 0.0
        if abs(score) < 0.5:
            continue
        key = f"news_spike:{ticker}:{news.id}"
        sent = await _dispatch_alert(
            session, user, cfg, "news_spike", ticker, key,
            {"headline": (news.headline or "")[:200],
             "sentiment": round(score, 2),
             "source": news.source},
        )
        if sent:
            fires += 1
    return fires


# ── Per-user driver ─────────────────────────────────────────────────────────

async def _scope_tickers(session: AsyncSession, user: User) -> set[str]:
    """Tickers the user "cares about" — held positions + active watchlist
    (which already includes any custom-universe injections)."""
    pos_res = await session.execute(
        select(Position.ticker).where(
            Position.user_id == user.id,
            Position.status == "OPEN",
        )
    )
    held = {row[0] for row in pos_res.all()}
    wl_res = await session.execute(
        select(Watchlist.ticker).where(Watchlist.is_active.is_(True))
    )
    watched = {row[0] for row in wl_res.all()}
    return held | watched


async def _scan_for_user(session: AsyncSession, user: User) -> dict[str, int]:
    pref_res = await session.execute(
        select(UserPreferences).where(UserPreferences.user_id == user.id)
    )
    pref = pref_res.scalars().first()
    if pref is None:
        return {}

    cfg = pref.alerts_config or {}
    sub = await get_subscription(session, user)
    tier = get_tier_for(user, sub)
    ent = get_entitlements_for(tier)

    # If alerts feature isn't unlocked at all, skip — user can save but won't deliver
    if not ent.alerts_enabled and tier != "ADMIN":
        return {}

    scope = await _scope_tickers(session, user)
    weights = get_signal_group_weights(pref)
    counts: dict[str, int] = {}

    if cfg.get("rec_change") and _tier_meets_min(tier, _ALERT_TIER_MIN.get("rec_change")):
        counts["rec_change"] = await _scan_rec_change(session, user, cfg, scope, weights)

    if cfg.get("conviction_breach") and _tier_meets_min(tier, _ALERT_TIER_MIN.get("conviction_breach")):
        threshold = int(cfg.get("conviction_threshold", 60))
        counts["conviction_breach"] = await _scan_conviction_breach(
            session, user, cfg, scope, weights, threshold
        )

    if cfg.get("earnings_proximity") and _tier_meets_min(tier, _ALERT_TIER_MIN.get("earnings_proximity")):
        days = int(cfg.get("earnings_days_before", 3))
        counts["earnings_proximity"] = await _scan_earnings_proximity(
            session, user, cfg, scope, days
        )

    if cfg.get("unusual_flow") and _tier_meets_min(tier, _ALERT_TIER_MIN.get("unusual_flow")):
        counts["unusual_flow"] = await _scan_unusual_flow(session, user, cfg, scope)

    if cfg.get("news_spike") and _tier_meets_min(tier, _ALERT_TIER_MIN.get("news_spike")):
        counts["news_spike"] = await _scan_news_spike(session, user, cfg, scope)

    # insider_filing intentionally not implemented yet — needs a per-user
    # baseline of "last seen insider filing", deferred until insider data
    # ingestion is hardened.

    return counts


# ── Cron entry point ────────────────────────────────────────────────────────

async def run_alerts_scan() -> dict[str, Any]:
    from services.run_log import (
        STATUS_FAILED,
        STATUS_SUCCESS,
        record_run_finish,
        record_run_start,
    )

    global_run_id = await record_run_start(phase="alerts_scan", user_id=None)
    started = datetime.now(tz=timezone.utc)
    summary: dict[str, Any] = {
        "started_at": started.isoformat(),
        "users_examined": 0,
        "alerts_fired": 0,
        "by_type": {},
        "errors": 0,
    }
    session = async_session()
    try:
        users_q = await session.execute(select(User).where(User.is_active.is_(True)))
        for user in users_q.scalars():
            summary["users_examined"] += 1
            try:
                counts = await _scan_for_user(session, user)
                fired_this_user = 0
                for k, v in counts.items():
                    summary["alerts_fired"] += v
                    summary["by_type"][k] = summary["by_type"].get(k, 0) + v
                    fired_this_user += v
                await session.commit()
                # Per-user row only when any alerts fired — keeps the log small
                if fired_this_user > 0:
                    u_run = await record_run_start(phase="alerts_scan", user_id=user.id)
                    await record_run_finish(
                        u_run,
                        status=STATUS_SUCCESS,
                        meta={"fired": fired_this_user, "by_type": counts},
                    )
            except Exception as exc:
                logger.exception("alerts scan failed for user %s", user.id)
                summary["errors"] += 1
                await session.rollback()
                u_run = await record_run_start(phase="alerts_scan", user_id=user.id)
                await record_run_finish(
                    u_run,
                    status=STATUS_FAILED,
                    error_message=f"{type(exc).__name__}: {exc}",
                )
    finally:
        await session.close()

    summary["finished_at"] = datetime.now(tz=timezone.utc).isoformat()
    logger.info("Alerts scan done: %s", summary)
    await record_run_finish(
        global_run_id,
        status=STATUS_SUCCESS if summary["errors"] == 0 else STATUS_FAILED,
        meta={k: v for k, v in summary.items() if k not in {"started_at", "finished_at"}},
    )
    return summary


# ── Immediate push from the intraday news tick ──────────────────────────────

async def dispatch_breaking_news(
    session: AsyncSession,
    triggers: list[Any],
    revised: dict[str, dict[str, Any]],
) -> int:
    """Called by intraday_news right after a tick so material headlines reach
    Discord within minutes instead of waiting for the 30-min alerts scan.

    `triggers` are intraday_news._NewsTrigger rows; `revised` maps ticker →
    {action, conviction, prior_action, prior_conviction} for tickers whose
    recommendation was actually rewritten this tick. Uses the same dedup key
    as _scan_news_spike so the periodic scan never double-sends.
    """
    if not triggers:
        return 0
    from config import settings

    users_q = await session.execute(select(User).where(User.is_active.is_(True)))
    fired = 0
    for user in users_q.scalars().all():
        pref_res = await session.execute(
            select(UserPreferences).where(UserPreferences.user_id == user.id)
        )
        pref = pref_res.scalars().first()
        cfg = (pref.alerts_config if pref else None) or {}
        if not cfg.get("news_spike"):
            continue
        sub = await get_subscription(session, user)
        tier = get_tier_for(user, sub)
        ent = get_entitlements_for(tier)
        if (not ent.alerts_enabled and tier != "ADMIN") or not _tier_meets_min(
            tier, _ALERT_TIER_MIN.get("news_spike")
        ):
            continue
        scope = await _scope_tickers(session, user)
        for t in triggers:
            if t.ticker not in scope:
                continue
            payload: dict[str, Any] = {
                "headline": (t.headline or "")[:200],
                "sentiment": round(float(t.sentiment_score), 2),
                "category": t.category,
                "impact_level": t.impact_level,
                "source": None,
            }
            if t.ticker in revised:
                payload["rec_change"] = revised[t.ticker]
            if settings.PUBLIC_APP_URL:
                payload["link"] = f"{settings.PUBLIC_APP_URL.rstrip('/')}/signals?ticker={t.ticker}"
            key = f"news_spike:{t.ticker}:{t.news_id}"
            try:
                if await _dispatch_alert(session, user, cfg, "news_spike", t.ticker, key, payload):
                    fired += 1
            except Exception:
                logger.exception("breaking-news dispatch failed user=%s key=%s", user.id, key)
                await session.rollback()
        await session.commit()
    return fired


# ── Immediate push from the Momentum Radar worker ───────────────────────────

def _radar_entry_payload(event: dict[str, Any], link: str | None) -> dict[str, Any]:
    """alert_log payload (and Discord line inputs) for one radar ENTER event.

    Intensity is shown as a whole number: it ranks movers and is never a
    probability or a confidence, so decimals would only suggest precision.
    """
    try:
        intensity: int | None = int(round(float(event["intensity"])))
    except (KeyError, TypeError, ValueError):
        intensity = None
    payload: dict[str, Any] = {
        "event_id": event["id"],
        "direction": "down" if event.get("dir") == "down" else "up",
        "detail": (event.get("detail") or "")[:160],
        "intensity": intensity,
        "price": event.get("price"),
        "ts": event.get("ts"),
        "late": bool(event.get("late")),
    }
    if link:
        payload["link"] = link
    return payload


@asynccontextmanager
async def _loop_local_session() -> AsyncIterator[AsyncSession]:
    """A session on a throwaway NullPool engine, disposed on the caller's loop.

    The radar worker is synchronous and calls
    `asyncio.run(dispatch_radar_entries(...))` after every tick, so each call
    runs on a brand-new event loop. asyncpg connections pooled by the shared
    `db.connection.engine` stay bound to the loop that opened them, and the
    next tick's loop would fail on them. A NullPool engine opens one fresh
    connection for this call and closes it before the loop ends.
    """
    from config import settings

    eng = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    try:
        async with AsyncSession(eng, expire_on_commit=False) as session:
            yield session
    finally:
        await eng.dispose()


async def dispatch_radar_entries(
    events: list[dict[str, Any]],
    *,
    session: AsyncSession | None = None,
) -> int:
    """Push new Momentum Radar entries to every user who opted in.

    Called by the radar worker (radar/worker.py) right after a successful
    tick with the ENTER events newer than its alert cursor; the periodic
    `run_alerts_scan` never looks at radar data. Mirrors
    `dispatch_breaking_news`: same tier gating and the same `_dispatch_alert`
    dedup on `alert_log` (key `radar_entry:{event_id}`), so a re-sent batch
    after a worker restart never double-posts. Radar data is market-wide, so
    unlike the watchlist alerts there is no per-user ticker scope.

    `session` is for tests and callers that already own one; the worker
    passes nothing and gets a loop-safe session (see `_loop_local_session`).
    Returns the number of alerts newly recorded (sent or logged undelivered).
    """
    entries = [
        e for e in (events or [])
        if isinstance(e, dict) and e.get("type") == "ENTER" and e.get("id") and e.get("ticker")
    ]
    if not entries:
        return 0
    if session is not None:
        return await _dispatch_radar_entries(session, entries)
    async with _loop_local_session() as own:
        return await _dispatch_radar_entries(own, entries)


async def _dispatch_radar_entries(session: AsyncSession, entries: list[dict[str, Any]]) -> int:
    from config import settings

    base = (settings.PUBLIC_APP_URL or "").rstrip("/")
    link = f"{base}/radar" if base else None
    tier_min = _ALERT_TIER_MIN.get("radar_entry")

    # Ids, not ORM rows: a rollback expires every loaded instance, and touching
    # an expired attribute outside the async machinery raises MissingGreenlet.
    # Each user is (re)loaded with session.get, which refreshes safely.
    ids_q = await session.execute(
        select(User.id).where(User.is_active.is_(True)).order_by(User.id)
    )
    fired = 0
    for user_id in ids_q.scalars().all():
        user = await session.get(User, user_id)
        if user is None:
            continue
        pref_res = await session.execute(
            select(UserPreferences).where(UserPreferences.user_id == user_id)
        )
        pref = pref_res.scalars().first()
        cfg = dict((pref.alerts_config if pref else None) or {})
        if not cfg.get("radar_entry"):
            continue
        sub = await get_subscription(session, user)
        tier = get_tier_for(user, sub)
        ent = get_entitlements_for(tier)
        if (not ent.alerts_enabled and tier != "ADMIN") or not _tier_meets_min(tier, tier_min):
            continue
        for ev in entries:
            key = f"radar_entry:{ev['id']}"
            try:
                if await _dispatch_alert(
                    session, user, cfg, "radar_entry", ev["ticker"], key,
                    _radar_entry_payload(ev, link),
                ):
                    fired += 1
                # Commit per alert: the Discord message is already out, so its
                # dedup row must survive a failure on a later event.
                await session.commit()
            except Exception:
                logger.exception("radar-entry dispatch failed user=%s key=%s", user_id, key)
                await session.rollback()
                user = await session.get(User, user_id)
                if user is None:
                    break
    if fired:
        logger.info("Radar entries dispatched: %d alert(s) for %d event(s)", fired, len(entries))
    return fired
