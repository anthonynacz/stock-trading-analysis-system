"""MarketData.app option chains and contract quotes for the backend's on-demand menus, Yahoo the fallback.

Opt-in per call: only `DataSourceClient.get_options_chain(..., source="marketdata")` and
`DataSourceClient.get_option_contract_quote` reach this module. A default call (the scheduled pipeline, the
recommendation engine's scheduled runs, the intraday rescore, the 15:00 ET IV capture, unusual options, rotation)
stays on Yahoo exactly as before, because their stored histories and thresholds are Yahoo's. Without
MARKETDATA_TOKEN nothing here makes a request or logs a line: the caller gets Yahoo's answer plus a tag.

Request pattern (config.MARKETDATA_ONDEMAND), one ticker per call:
- chains: ONE cached request first (`mode=cached&maxage=5min&expiration=all`, 1 credit whatever its size); the
  mode's expiries are then picked from it exactly as the Yahoo path picks them. On a miss (204, free) a live read
  of only those expiries: the expiry list (1 credit), then one request per expiry with the strikes whose |delta|
  is 0.05-0.95 (at most 60 strikes; iv30: the 4 strikes nearest the money), 1 credit per contract. A consumer in
  `cached_only` (the 60-ticker watchlist scan) never reads live. The chain of a ticker is reused for 60 s.
- contract quotes (positions): `/options/quotes/{OCC symbol}/`, 1 credit.
The response is translated by radar.marketdata.translate (the radar's translation into Yahoo's field names), then
into the dict get_options_chain returns, plus `quote_source` (source, delayed, quote_age_s, as_of, mode, fallback,
fallback_reason). Greeks are never taken from the provider: callers keep utils/greeks.py on the provider's IV.

Budget: left = min(daily_allowance - used today, the account's X-Api-Ratelimit-Remaining - account_reserve);
nothing at <= 0, no live read below live_min_left. 401 / 402 / a credits 429 stop it until the 09:30 ET reset,
a 403 for 5 minutes. The state is kept in memory (one backend process) and saved in the marketdata_budget
table, so a restart keeps the day's count. The token is sent in the Authorization header only and masked in
every log line.
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Callable

from config import MARKETDATA_ONDEMAND
from radar import calendar_nyse as cal
from radar.marketdata import MdFetch, expiry_day, http_fetch, in_session, mask, next_reset, token, translate
from utils.iv_measure import pick_iv_expiries

logger = logging.getLogger(__name__)

SCHEMA = 1
BUDGET_KEY = "backend"
YAHOO_COLS = ("strike", "bid", "ask", "lastPrice", "volume", "openInterest", "impliedVolatility")
CONSUMERS = ("options_lab", "strikes", "watchlist_strikes", "research", "positions", "pnl_snapshot",
             "trade_check")


# ---------------------------------------------------------------- pure helpers

def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(iso: Any) -> float | None:
    try:
        return datetime.strptime(str(iso), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def et_day(now: float) -> date:
    return datetime.fromtimestamp(now, timezone.utc).astimezone(cal.ET).date()


def occ_symbol(ticker: str, expiry: date, side: str, strike: float) -> str | None:
    """The OCC option symbol MarketData uses: root (no padding), YYMMDD, C/P, strike x 1000 in 8 digits
    (AAPL261218C00350000, AAPL261218P00352500). None when the contract cannot be named this way: a root longer
    than 6 characters, a strike with more than 3 decimals or above 99,999.999 (adjusted contracts after a split
    or merger carry another root and odd strikes: the caller falls back to Yahoo)."""
    root = re.sub(r"[^A-Z0-9]", "", (ticker or "").upper())     # BRK.B / BRK-B -> BRKB
    k = _num(strike)
    if not root or len(root) > 6 or k is None or k <= 0 or side not in ("call", "put"):
        return None
    milli = k * 1000
    if abs(milli - round(milli)) > 1e-6 or round(milli) > 99_999_999:
        return None
    return f"{root}{expiry:%y%m%d}{'C' if side == 'call' else 'P'}{int(round(milli)):08d}"


def chains_by_date(body: dict) -> tuple[dict[str, dict], float | None, float | None]:
    """({"YYYY-MM-DD": {"calls": [...], "puts": [...]}}, spot, newest `updated`) from one chain response, with
    exactly the fields DataSourceClient's Yahoo path returns per contract."""
    by_epoch, spot, newest = translate(body)
    out: dict[str, dict] = {}
    for e, ch in by_epoch.items():
        day = datetime.fromtimestamp(e, timezone.utc).date().isoformat()     # translate stamps 00:00 UTC of the day
        out[day] = {side: [{c: row.get(c) for c in YAHOO_COLS} for row in ch.get(side) or []]
                    for side in ("calls", "puts")}
    return out, spot, newest


def spread_expirations(expirations: list[str], today: date) -> list[str]:
    """DataSourceClient._spread_expirations for a given day (the same buckets)."""
    from utils.data_sources import DataSourceClient
    return DataSourceClient._spread_expirations(tuple(expirations), today=today)


def select_expiries(expirations: list[str], mode: str, today: date) -> list[str]:
    """The expiries the Yahoo path would read for `mode`, from the same expiry list."""
    if mode == "spread":
        return spread_expirations(expirations, today)
    if mode == "iv30":
        return pick_iv_expiries(expirations, today)
    if mode.startswith("dte:"):
        from utils.data_sources import window_expirations
        return window_expirations(expirations, mode, today)
    return list(expirations[:4])


def yahoo_tag(now: float, *, fallback: bool, reason: str | None = None) -> dict:
    """The tag of a Yahoo answer: delayed ~15 minutes; `fallback` only when MarketData is on (the marker shows)."""
    return {"source": "yahoo", "delayed": True, "quote_age_s": None, "as_of": _iso(now), "mode": None,
            "fallback": fallback, "fallback_reason": reason if fallback else None}


def mark_from_quote(q: dict, now: float, params: dict = MARKETDATA_ONDEMAND) -> tuple[dict | None, str | None]:
    """(mark, None) or (None, why) from one quote row: the mid when the quote is two-sided and sane (bid > 0,
    ask >= bid, (ask - bid) / mid <= quote_max_spread), else the last trade; during the session a quote older
    than quote_max_age_s is not used."""
    bid, ask, last, upd = _num(q.get("bid")), _num(q.get("ask")), _num(q.get("last")), _num(q.get("updated"))
    if in_session(now) and (upd is None or now - upd > float(params["quote_max_age_s"])):
        return None, "stale"
    base = {"bid": bid, "ask": ask, "last": last, "as_of": _iso(upd), "source": "marketdata"}
    if bid and ask and bid > 0 and ask >= bid:
        mid = (bid + ask) / 2.0
        if (ask - bid) / mid <= float(params["quote_max_spread"]):
            return {**base, "price": round(mid, 4), "basis": "mid"}, None
    if last and last > 0:
        return {**base, "price": last, "basis": "last"}, None
    return None, "no_quote"


# ---------------------------------------------------------------- persistence

class _DbStore:
    """The marketdata_budget row (sync engine, psycopg2: called from executor threads)."""

    def __init__(self) -> None:
        self._engine = None

    def _eng(self):
        if self._engine is None:
            from sqlalchemy import create_engine
            from radar.store import default_url
            self._engine = create_engine(default_url(), pool_size=1, max_overflow=1, pool_pre_ping=True,
                                         connect_args={"connect_timeout": 5, "application_name": "vela-md"})
        return self._engine

    def load(self) -> dict | None:
        from sqlalchemy import select
        from db.models import MarketdataBudget
        t = MarketdataBudget.__table__
        with self._eng().connect() as conn:
            doc = conn.execute(select(t.c.state).where(t.c.key == BUDGET_KEY)).scalar()
        return doc if isinstance(doc, dict) else None

    def save(self, doc: dict) -> None:
        from sqlalchemy.dialects.postgresql import insert
        from db.models import MarketdataBudget
        t = MarketdataBudget.__table__
        now = datetime.now(timezone.utc)
        stmt = insert(t).values(key=BUDGET_KEY, state=doc, updated_at=now)
        with self._eng().begin() as conn:
            conn.execute(stmt.on_conflict_do_update(index_elements=["key"],
                                                    set_={"state": stmt.excluded.state, "updated_at": now}))


class _Fail(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------- the feed (one per backend process)

class OnDemandFeed:
    """MarketData for the on-demand menus: budget, stops, the 60 s memo of chains and the usage counters."""

    def __init__(self, tok: str, *, fetch: MdFetch | None = None, store: Any = None,
                 params: dict = MARKETDATA_ONDEMAND, clock: Callable[[], float] = time.time) -> None:
        self._tok = tok
        self.p = params
        self._fetch = fetch or http_fetch(tok, float(params["timeout_s"]))
        self._store = store
        self._clock = clock
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(int(params["max_in_flight"]))
        self._memo: dict[tuple[str, str], tuple[float, dict]] = {}
        self._loaded = False
        self._fresh_day(clock())

    # ------------------------------------------------------------ state
    def _fresh_day(self, now: float) -> None:
        self.reset_at = next_reset(now)
        self.day = {"credits_used": 0, "requests": 0, "by_consumer": {}, "served": {}, "fallbacks": {}}
        self.remaining: int | None = getattr(self, "remaining", None)
        self.limit: int | None = getattr(self, "limit", None)
        self.disabled: str | None = None
        self.exhausted = False
        self.blocked_until: float | None = getattr(self, "blocked_until", None)
        self.last: dict | None = getattr(self, "last", None)
        self.last_error: dict | None = getattr(self, "last_error", None)

    def _load(self, now: float) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self._store is None:
            return
        try:
            st = self._store.load()
        except Exception as e:  # noqa: BLE001 - the budget then starts from zero in memory
            logger.info("marketdata budget unreadable: %s", mask(type(e).__name__, self._tok))
            return
        if not isinstance(st, dict) or st.get("schema") != SCHEMA:
            return
        self.blocked_until = _epoch(st.get("blocked_until"))
        self.remaining = st.get("remaining") if isinstance(st.get("remaining"), int) else None
        self.limit = st.get("limit") if isinstance(st.get("limit"), int) else None
        self.last, self.last_error = st.get("last"), st.get("last_error")
        reset = _epoch(st.get("reset_at"))
        if reset is None or now >= reset:
            return                                  # a new credit day: counters and day-long stops start over
        self.reset_at = reset
        d = st.get("day") if isinstance(st.get("day"), dict) else {}
        self.day = {"credits_used": int(d.get("credits_used") or 0), "requests": int(d.get("requests") or 0),
                    "by_consumer": dict(d.get("by_consumer") or {}), "served": dict(d.get("served") or {}),
                    "fallbacks": dict(d.get("fallbacks") or {})}
        self.disabled = st.get("disabled")
        self.exhausted = st.get("exhausted") is True

    def _roll(self, now: float) -> None:
        self._load(now)
        if now >= self.reset_at:
            self._fresh_day(now)

    def left(self) -> float:
        vals = [float(self.p["daily_allowance"]) - self.day["credits_used"]]
        if self.remaining is not None and self.limit:           # limit 0: the free sample, no real counter
            vals.append(float(self.remaining) - float(self.p["account_reserve"]))
        return min(vals)

    def _gate(self, now: float, *, live: bool = False) -> str | None:
        if self.disabled:
            return str(self.disabled)
        if self.blocked_until is not None and now < self.blocked_until:
            return "ip_blocked"
        if self.exhausted:
            return "budget"
        left = self.left()
        if left <= 0:
            return "budget"
        if live and left < float(self.p["live_min_left"]):
            return "budget_live"
        return None

    def usage(self) -> dict:
        """The persisted document; also what the radar page's Scanner health shows."""
        now = self._clock()
        with self._lock:
            self._roll(now)
            return {
                "schema": SCHEMA, "enabled": True, "reset_at": _iso(self.reset_at),
                "daily_allowance": int(self.p["daily_allowance"]), "left": int(self.left()),
                "remaining": self.remaining, "limit": self.limit, "disabled": self.disabled,
                "exhausted": self.exhausted,
                "blocked_until": _iso(self.blocked_until) if self.blocked_until and self.blocked_until > now else None,
                "day": {k: (dict(v) if isinstance(v, dict) else v) for k, v in self.day.items()},
                "last": self.last, "last_error": self.last_error,
            }

    def _save(self) -> None:
        if self._store is None:
            return
        try:
            self._store.save(self.usage())
        except Exception as e:  # noqa: BLE001 - counting goes on in memory
            logger.info("marketdata budget not saved: %s", mask(type(e).__name__, self._tok))

    def _note(self, consumer: str, ticker: str, source: str, reason: str | None, credits: int, now: float) -> None:
        with self._lock:
            served = self.day["served"].setdefault(consumer, {"marketdata": 0, "yahoo": 0})
            served[source] = served.get(source, 0) + 1
            if reason:
                self.day["fallbacks"][reason] = self.day["fallbacks"].get(reason, 0) + 1
                self.last_error = {"at": _iso(now), "consumer": consumer, "ticker": ticker, "reason": reason}
            self.last = {"at": _iso(now), "consumer": consumer, "ticker": ticker, "source": source,
                         "credits": credits, "reason": reason}

    # ------------------------------------------------------------ one request
    def _request(self, path: str, params: dict, consumer: str, cost: list[int]) -> tuple[int, Any]:
        """One GET. Returns (status, body) for 200 / 203 / 204 / 404; raises _Fail otherwise."""
        if not self._slots.acquire(timeout=float(self.p["slot_wait_s"])):
            raise _Fail("busy")
        try:
            status, headers, body = self._fetch(f"{self.p['base_url']}/{path}", params, float(self.p["timeout_s"]))
        except Exception as e:  # noqa: BLE001 - network errors fail this call over to Yahoo
            logger.info("marketdata on-demand: %s", mask(type(e).__name__, self._tok))
            raise _Fail("network") from None
        finally:
            self._slots.release()
        now = self._clock()
        with self._lock:
            used = self._account(headers or {}, status, body, params)
            cost[0] += used
            self.day["by_consumer"][consumer] = self.day["by_consumer"].get(consumer, 0) + used
            if status in (200, 203, 204, 404):
                return status, body
            if status == 401:
                self.disabled = "unauthorized"
            elif status == 402:
                self.disabled = "plan"
            elif status == 403:
                self.blocked_until = now + float(self.p["ip_block_s"])
            elif status == 429 and (self.remaining is None or self.remaining <= 0 or not self.limit):
                self.exhausted = True
        reason = {401: "unauthorized", 402: "plan", 403: "ip_blocked", 429: "rate_limited"}.get(status, f"http_{status}")
        if status in (401, 402, 403):
            logger.warning("marketdata on-demand: HTTP %s (%s); Yahoo serves", status, reason)
        else:
            logger.info("marketdata on-demand: HTTP %s", status)
        raise _Fail(reason)

    def _account(self, headers: dict, status: int, body: Any, params: dict) -> int:
        def hdr(name: str) -> int | None:
            v = _num(headers.get(f"x-api-ratelimit-{name}"))
            return int(v) if v is not None else None
        consumed, remaining, limit, reset = hdr("consumed"), hdr("remaining"), hdr("limit"), hdr("reset")
        if consumed is None and status in (200, 203):    # no header: estimate (cached 1, live 1 per contract)
            n = len((body or {}).get("optionSymbol") or []) if isinstance(body, dict) else 0
            consumed = 1 if params.get("mode") == "cached" else max(n, 1)
        consumed = consumed or 0
        self.day["credits_used"] += consumed
        self.day["requests"] += 1
        if limit:                                        # the free sample answers with zeros: no counter
            self.limit, self.remaining = limit, remaining
            if reset and reset > self._clock():
                self.reset_at = float(reset)
        return consumed

    # ------------------------------------------------------------ chains
    def _fresh(self, newest: float | None, now: float) -> float | None:
        """The chain's age against `now`, which must be the time the answer arrived (our clock after the request),
        not the call's start: an `updated` later than the call's start was clamped to 0 that way."""
        age = None if newest is None else max(0.0, now - newest)
        if in_session(now) and (age is None or age > float(self.p["max_age_s"])):
            raise _Fail("stale")
        return age

    def _cached(self, ticker: str, consumer: str, now: float, cost: list[int]) -> tuple | None:
        hit = self._memo_get((ticker, "*"), now)
        if hit is not None:
            return hit["chains"], hit["spot"], hit["newest"], "cached"
        status, body = self._request(f"options/chain/{ticker}/", {
            "mode": "cached", "maxage": f"{int(self.p['cached_maxage_min'])}min", "expiration": "all"},
            consumer, cost)
        if status == 204:
            return None
        if status == 404 or not isinstance(body, dict) or body.get("s") != "ok":
            raise _Fail("no_data")
        chains, spot, newest = chains_by_date(body)
        if not chains or not spot:
            raise _Fail("no_data")
        self._memo_put((ticker, "*"), now, {"chains": chains, "spot": spot, "newest": newest})
        return chains, spot, newest, "cached"

    def _live(self, ticker: str, mode: str, consumer: str, today: date, cost: list[int]) -> tuple:
        status, body = self._request(f"options/expirations/{ticker}/", {}, consumer, cost)
        if status == 404 or not isinstance(body, dict) or body.get("s") != "ok":
            raise _Fail("no_data")
        exps = sorted(e for e in (str(x) for x in body.get("expirations") or []) if e >= today.isoformat())
        picked = select_expiries(exps, mode, today)
        if not picked:
            raise _Fail("no_data")
        chains: dict[str, dict] = {}
        spot, newest = None, None
        for exp in picked:
            params = ({"expiration": exp, "strikeLimit": int(self.p["iv30_strike_limit"])} if mode == "iv30" else
                      {"expiration": exp, "delta": self.p["delta_band"], "strikeLimit": int(self.p["strike_limit"])})
            st, b = self._request(f"options/chain/{ticker}/", params, consumer, cost)
            if st in (204, 404) or not isinstance(b, dict) or b.get("s") != "ok":
                continue                                    # an expiry without data: left out, as an empty chain
            got, s, n = chains_by_date(b)
            chains.update(got)
            spot = s or spot
            if n is not None and (newest is None or n > newest):
                newest = n
        if not chains or not spot:
            raise _Fail("no_data")
        return chains, spot, newest, exps

    def _memo_get(self, key: tuple[str, str], now: float) -> dict | None:
        with self._lock:
            hit = self._memo.get(key)
            if hit and now - hit[0] <= float(self.p["memo_s"]):
                return hit[1]
            self._memo.pop(key, None)
            return None

    def _memo_put(self, key: tuple[str, str], now: float, value: dict) -> None:
        with self._lock:
            if len(self._memo) > 256:
                self._memo.clear()
            self._memo[key] = (now, value)

    def chain(self, ticker: str, mode: str, consumer: str, yahoo: Callable[[], dict]) -> dict:
        """get_options_chain's dict for `mode` from MarketData, else Yahoo's (`yahoo()`), tagged either way."""
        ticker = ticker.upper()
        now = self._clock()
        today = et_day(now)
        memo = self._memo_get((ticker, mode), now)
        if memo is not None:
            self._note(consumer, ticker, "marketdata", None, 0, now)
            return memo
        with self._lock:
            self._roll(now)
            reason = self._gate(now)
        cost = [0]
        result: dict | None = None
        if reason is None:
            try:
                got = self._cached(ticker, consumer, now, cost)
                if got is not None:
                    chains, spot, newest, how = got
                    received = self._clock()
                    age = self._fresh(newest, received)
                    exps = sorted(e for e in chains if e >= today.isoformat())
                    picked = select_expiries(exps, mode, today)
                    chains = {e: chains[e] for e in picked if e in chains}
                    if not chains:
                        raise _Fail("no_data")
                else:
                    if consumer in self.p["cached_only"]:
                        raise _Fail("cache_miss")
                    with self._lock:
                        why = self._gate(now, live=True)
                    if why:
                        raise _Fail(f"cache_miss+{why}")
                    chains, spot, newest, exps = self._live(ticker, mode, consumer, today, cost)
                    received = self._clock()
                    age, how = self._fresh(newest, received), "live"
                result = {"ticker": ticker, "current_price": spot, "expirations": exps, "chains": chains,
                          "quote_source": {"source": "marketdata", "mode": how,
                                           "delayed": age is None or age > float(self.p["delayed_after_s"]),
                                           "quote_age_s": None if age is None else int(age),
                                           "as_of": _iso(newest), "read_at": _iso(received),
                                           "fallback": False, "fallback_reason": None,
                                           "credits": cost[0]}}
            except _Fail as f:
                reason = f.reason
            except Exception as e:  # noqa: BLE001 - a translation bug must not cost the user the analysis
                logger.warning("marketdata on-demand %s: %s", ticker, mask(f"{type(e).__name__}: {e}", self._tok))
                reason = "error"
        if result is not None:
            self._memo_put((ticker, mode), now, result)
            self._note(consumer, ticker, "marketdata", None, cost[0], now)
            self._save()
            return result
        self._note(consumer, ticker, "yahoo", reason, cost[0], now)
        if cost[0] or reason in ("unauthorized", "plan", "ip_blocked", "rate_limited"):
            self._save()
        res = yahoo() or {}
        return {**res, "quote_source": yahoo_tag(now, fallback=True, reason=reason)}

    # ------------------------------------------------------------ one contract (positions)
    def contract_quote(self, ticker: str, expiry: date, side: str, strike: float,
                       consumer: str) -> tuple[dict | None, str | None]:
        """(mark, None) from the exact contract's quote, or (None, why): the caller then uses Yahoo."""
        now = self._clock()
        sym = occ_symbol(ticker, expiry, side, strike)
        if sym is None:
            self._note(consumer, ticker, "yahoo", "symbol", 0, now)
            return None, "symbol"
        with self._lock:
            self._roll(now)
            reason = self._gate(now)
        cost = [0]
        mark = None
        if reason is None:
            try:
                status, body = self._request(f"options/quotes/{sym}/", {}, consumer, cost)
                rows = (body or {}).get("optionSymbol") if isinstance(body, dict) else None
                if status in (204, 404) or not rows or body.get("s") != "ok":
                    raise _Fail("no_data")
                row = {k: (v[0] if isinstance(v, list) and v else None) for k, v in body.items() if k != "s"}
                mark, reason = mark_from_quote(row, self._clock(), self.p)      # against the receipt time
            except _Fail as f:
                reason = f.reason
            except Exception as e:  # noqa: BLE001
                logger.warning("marketdata on-demand %s: %s", sym, mask(f"{type(e).__name__}: {e}", self._tok))
                reason = "error"
        self._note(consumer, ticker, "marketdata" if mark else "yahoo", reason, cost[0], now)
        if cost[0] or reason in ("unauthorized", "plan", "ip_blocked", "rate_limited"):
            self._save()
        return mark, reason


# ---------------------------------------------------------------- the process-wide feed

_feed: OnDemandFeed | None = None
_feed_tok: str | None = None
_feed_lock = threading.Lock()


def get_feed() -> OnDemandFeed | None:
    """The backend's feed, or None without MARKETDATA_TOKEN (then nothing here runs)."""
    global _feed, _feed_tok
    tok = token()
    if not tok:
        return None
    with _feed_lock:
        if _feed is None or _feed_tok != tok:
            _feed, _feed_tok = OnDemandFeed(tok, store=_DbStore()), tok
        return _feed


def set_feed(feed: OnDemandFeed | None, tok: str | None = None) -> None:
    """Tests: install a feed built on fakes (or clear it)."""
    global _feed, _feed_tok
    with _feed_lock:
        _feed, _feed_tok = feed, tok


def on_demand_chain(ticker: str, mode: str, consumer: str, yahoo: Callable[[], dict]) -> dict:
    """Entry point of DataSourceClient.get_options_chain(source="marketdata")."""
    feed = get_feed()
    if feed is None:                                 # no token: Yahoo exactly as before, plus the tag
        res = yahoo() or {}
        return {**res, "quote_source": yahoo_tag(time.time(), fallback=False)}
    return feed.chain(ticker, mode, consumer, yahoo)


def usage() -> dict | None:
    """The on-demand usage for the radar page's Scanner health; None without a token."""
    feed = get_feed()
    return feed.usage() if feed is not None else None
