"""MarketData.app option chains for the radar's option refresh (radar/options.py), with Yahoo as the fallback.

Only used when MARKETDATA_TOKEN is set; radar/options.py does not even import this module without it. Extended
hours (radar/extended.py) stay on Yahoo. Nothing here feeds the engine: the option metrics are display only.

Request pattern per ticker and refresh (config.MARKETDATA):
- mode "cached" (default): ONE chain request, mode=cached&maxage=5min, every expiry 0..window_dte days out, the
  strikes within ntm_band of the latest radar price (else the strike_limit nearest the money). 1 credit whatever
  its size. The per-expiry calls of radar.options.ticker_metrics are then served from that response.
- a cache miss (204, free) of a radar name, or mode "live": the expiry list (1 credit), the front expiry live with
  the same strikes, and the ~30-day / swing expiries with only the at-the-money pair (1 credit per contract).
- a fast refresh between scans (MarketDataFeed(fast=True), radar.options.refresh_fast): the cached request only,
  maxage=fast_maxage_min; a miss is never read live; it stops first as credits shrink (its movers at
  fast_movers_floor, its radar names at fast_floor).
Any failure (HTTP error, 401/402/403/429, no data, a stale chain, an open breaker, the budget spent) returns None:
the routing in radar/options.py then reads that ticker from Yahoo.

The response is translated into Yahoo's optionChain.result[0] shape (radar.options.Chains), so every metric
function is unchanged. The provider's Greeks are not used: delta / theta / vega stay the radar's own
Black-Scholes values (utils/greeks.RISK_FREE_RATE), the same for both sources, so a source switch never moves them.

The token travels in the Authorization header only, never in a URL, a log line or an error text (mask()).
"""
from __future__ import annotations

import calendar
import email.utils
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from . import calendar_nyse as cal
from .config import MARKETDATA, OPTIONS
from .options import pick_expiry

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)      # INFO lines carry full URLs
logging.getLogger("httpcore").setLevel(logging.WARNING)

TOKEN_ENV = "MARKETDATA_TOKEN"
SCHEMA = 1
# (url, params, timeout) -> (HTTP status, response headers with lower-case names, JSON body or None).
MdFetch = Callable[[str, dict, float], tuple[int, dict, Any]]
Chains = Callable[[str, int | None], dict | None]
ENDPOINTS = ("chain", "expirations")
# Blocks of radar_runtime.option_feed this class does not compute but must not drop when it rewrites the document
# (each keeps its own day): the quote-age histogram (radar/quote_ages.py) and the source study (radar/shadow.py).
CARRIED = ("quote_ages", "source_study")


def token() -> str:
    return os.environ.get(TOKEN_ENV, "").strip()


def mask(text: Any, tok: str | None = None) -> str:
    """`text` with the token (given, or from the environment) replaced by ***."""
    tok = token() if tok is None else tok
    s = str(text)
    return s.replace(tok, "***") if tok else s


def http_fetch(tok: str, timeout: float | None = None) -> MdFetch:
    """httpx GET with the token in the Authorization header (none: the free AAPL sample, for the smoke test)."""
    import httpx

    headers = {"Accept": "application/json", "User-Agent": "radar-options/1"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    client = httpx.Client(headers=headers, timeout=timeout or float(MARKETDATA["timeout_s"]))

    def fetch(url: str, params: dict, t: float) -> tuple[int, dict, Any]:
        r = client.get(url, params=params, timeout=t)
        body = None
        if r.content:
            try:
                body = r.json()
            except ValueError:
                body = None
        return r.status_code, {k.lower(): v for k, v in r.headers.items()}, body

    return fetch


# ---------------------------------------------------------------- translation (pure)

def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def yahoo_epoch(d: date) -> int:
    """Yahoo stamps an expiry at 00:00 UTC of its date (radar.options.exp_date reads it that way)."""
    return calendar.timegm(d.timetuple())


def expiry_day(epoch: Any) -> date | None:
    """MarketData's `expiration` is the settlement time (16:00 ET on the expiry day): its ET date."""
    e = _num(epoch)
    if e is None:
        return None
    return datetime.fromtimestamp(e, timezone.utc).astimezone(cal.ET).date()


def translate(body: dict) -> tuple[dict[int, dict], float | None, float | None]:
    """({expiry epoch (Yahoo style): {"expirationDate", "calls", "puts"}}, spot, newest `updated`) from one columnar
    chain response (s: "ok"). Contracts keep Yahoo's field names; IVs are fractions in both."""
    syms = body.get("optionSymbol") if isinstance(body, dict) else None
    n = len(syms) if isinstance(syms, list) else 0

    def col(k: str) -> list:
        v = body.get(k)
        return v if isinstance(v, list) and len(v) == n else [None] * n

    exp, side, strike, bid, ask = col("expiration"), col("side"), col("strike"), col("bid"), col("ask")
    last, vol, oi, iv, upd, under, itm = (col("last"), col("volume"), col("openInterest"), col("iv"),
                                          col("updated"), col("underlyingPrice"), col("inTheMoney"))
    chains: dict[int, dict] = {}
    newest, spot = None, None
    for i in range(n):
        day = expiry_day(exp[i])
        k = _num(strike[i])
        if day is None or k is None or side[i] not in ("call", "put"):
            continue
        e = yahoo_epoch(day)
        ch = chains.setdefault(e, {"expirationDate": e, "calls": [], "puts": []})
        u = _num(upd[i])
        ch["calls" if side[i] == "call" else "puts"].append({
            "contractSymbol": syms[i], "strike": k, "bid": bid[i], "ask": ask[i], "lastPrice": last[i],
            "volume": vol[i], "openInterest": oi[i], "impliedVolatility": iv[i], "inTheMoney": itm[i],
            "expiration": e, "lastTradeDate": int(u) if u else None,
        })
        if u is not None and (newest is None or u >= newest):
            newest = u
            spot = _num(under[i]) or spot
        elif spot is None:
            spot = _num(under[i])
    for ch in chains.values():
        ch["calls"].sort(key=lambda c: c["strike"])
        ch["puts"].sort(key=lambda c: c["strike"])
    return chains, spot, newest


def stamp_stats(body: Any) -> dict | None:
    """The raw `updated` stamps of one chain response: {"min", "max", "distinct", "n"} (epoch seconds), None when
    it carries none. One distinct value for the whole chain = a snapshot time (or a serve time); many = per-contract
    quote times."""
    upd = body.get("updated") if isinstance(body, dict) else None
    vals = [v for v in (_num(x) for x in upd) if v is not None] if isinstance(upd, list) else []
    if not vals:
        return None
    return {"min": int(min(vals)), "max": int(max(vals)), "distinct": len(set(vals)), "n": len(vals)}


def http_date(value: Any) -> float | None:
    """The epoch of an HTTP `Date` header (the server's clock when it answered), None when absent or unreadable."""
    if not value:
        return None
    try:
        return email.utils.parsedate_to_datetime(str(value)).timestamp()
    except (TypeError, ValueError, IndexError):
        return None


def quote_stamp(received_at: float, server_date: float | None, stats: dict | None, newest: float | None,
                tol_s: float) -> dict:
    """What one MarketData reading says about time, kept with the row: our receipt time, the server's Date header,
    the chain's `updated` min / max / distinct count, the age (receipt - newest `updated`, floored at 0) and, when
    `updated` is later than the receipt by more than tol_s (clock skew or a serve-time stamp), by how much."""
    raw = None if newest is None else received_at - newest
    return {"received_at": round(received_at, 1), "server_date": None if server_date is None else int(server_date),
            "updated_min": (stats or {}).get("min"), "updated_max": None if newest is None else int(newest),
            "updated_distinct": (stats or {}).get("distinct"), "contracts": (stats or {}).get("n"),
            "age_s": None if raw is None else int(max(0.0, raw)),
            "ahead_s": round(-raw, 1) if raw is not None and raw < -tol_s else None}


def result_doc(symbol: str, expirations: list[int], chain: dict | None, spot: float | None) -> dict:
    """Yahoo's optionChain.result[0]: the expiry list, the quote block radar.options reads (regularMarketPrice;
    MarketData has no earnings dates or average volume: FMP context and the baseline pack supply those) and one
    chain."""
    strikes = sorted({c["strike"] for c in ((chain or {}).get("calls") or []) + ((chain or {}).get("puts") or [])})
    return {"underlyingSymbol": symbol, "expirationDates": sorted(set(expirations)), "strikes": strikes,
            "quote": {"symbol": symbol, "regularMarketPrice": spot}, "options": [chain] if chain else []}


def next_reset(now: float) -> float:
    """The next 09:30 ET (MarketData's daily credit counter resets then, every day)."""
    et = datetime.fromtimestamp(now, timezone.utc).astimezone(cal.ET)
    at = et.replace(hour=9, minute=30, second=0, microsecond=0)
    if et >= at:
        nxt = et.date() + timedelta(days=1)                      # ZoneInfo resolves the offset of that day
        at = datetime(nxt.year, nxt.month, nxt.day, 9, 30, tzinfo=cal.ET)
    return at.timestamp()


def in_session(now: float) -> bool:
    s = cal.session_for(datetime.fromtimestamp(now, timezone.utc).astimezone(cal.ET).date())
    return s is not None and s.open_epoch <= now <= s.close_epoch


def _iso(epoch: float | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(iso: Any) -> float | None:
    try:
        return datetime.strptime(str(iso), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- the feed (one per refresh)

class _Failure(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _fresh_breaker(raw: Any = None) -> dict:
    b = raw if isinstance(raw, dict) else {}
    return {"open": b.get("open") is True, "fails": int(b.get("fails") or 0), "calls_open": int(b.get("calls_open") or 0),
            "good_probes": int(b.get("good_probes") or 0), "opened_at": b.get("opened_at")}


class MarketDataFeed:
    """One refresh's MarketData side: the daily credit budget, the per-endpoint breakers, the per-ticker cache of
    chains already read and the counters shown on the radar page. `state` is the document persisted in
    radar_runtime.option_feed between refreshes (each refresh is its own process); `doc()` returns it updated."""

    def __init__(self, tok: str, state: dict | None, now: float, *, fetch: MdFetch | None = None,
                 params: dict = MARKETDATA, options: dict = OPTIONS, clock: Callable[[], float] = time.time,
                 fast: bool = False):
        self._tok = tok
        # A fast refresh (radar.options.refresh_fast): cached reads only (fast_maxage_min), never live, stops at
        # fast_floor; its counters go to the document's `fast` block, `last` stays the full refresh's.
        self.fast = fast
        self._fetch = fetch or http_fetch(tok, float(params["timeout_s"]))
        self.p, self.o, self.now, self._clock = params, options, now, clock
        self._lock = threading.Lock()
        st = state if isinstance(state, dict) and state.get("schema") == SCHEMA else {}
        # Carried through a new credit day too: they reset by their own ET day (quote_ages) or never (source_study).
        self.carry: dict[str, dict] = {k: st[k] for k in CARRIED if isinstance(st.get(k), dict)}
        reset = _epoch(st.get("reset_at"))
        if reset is None or now >= reset:      # a new credit day: counters and day-long stops start over
            st = {"breakers": st.get("breakers"), "blocked_until": st.get("blocked_until")}
            reset = next_reset(now)
        self.reset_at = reset
        self._prev_last = st.get("last") if isinstance(st.get("last"), dict) else None
        self._fast_state = st.get("fast") if isinstance(st.get("fast"), dict) else {}
        day = st.get("day") if isinstance(st.get("day"), dict) else {}
        self.day = {"credits_used": int(day.get("credits_used") or 0), "requests": int(day.get("requests") or 0),
                    "by_source": dict(day.get("by_source") or {}), "fallbacks": dict(day.get("fallbacks") or {}),
                    "stamp_ahead": int(day.get("stamp_ahead") or 0)}
        self.remaining = st.get("remaining") if isinstance(st.get("remaining"), int) else None
        self.limit = st.get("limit") if isinstance(st.get("limit"), int) else None
        self.disabled = st.get("disabled")             # unauthorized / plan: off until the next reset
        self.exhausted = st.get("exhausted") is True   # a 429 on credits: off until the next reset
        self.blocked_until = _epoch(st.get("blocked_until"))
        br = st.get("breakers") if isinstance(st.get("breakers"), dict) else {}
        self.breakers = {e: _fresh_breaker(br.get(e)) for e in ENDPOINTS}
        # stamp_ahead: readings whose `updated` was later than our receipt time by more than stamp_ahead_tol_s.
        self.run = {"credits_used": 0, "requests": 0, "cache_hits": 0, "cache_misses": 0, "live": 0,
                    "fallbacks": {}, "delayed": 0, "stamp_ahead": 0}
        self.meta: dict[str, dict] = {}                # symbol -> {age_s, delayed, mode, stamp}
        self.reasons: dict[str, str] = {}              # symbol -> why it fell back to Yahoo
        self._cache: dict[str, dict[int, dict]] = {}
        self._spot: dict[str, float | None] = {}       # the radar's latest price: the strike window
        self._px: dict[str, float | None] = {}         # the chain's underlying price
        self._exps: dict[str, list[int]] = {}

    # ------------------------------------------------------------ budget and gates
    def left(self) -> float:
        vals = [float(self.p["daily_cap"]) - self.day["credits_used"]]
        if self.remaining is not None and self.limit:            # limit 0: the free sample, no real counter
            vals.append(float(self.remaining))
        return min(vals)

    def _gate(self, tier: str, *, live: bool = False) -> str | None:
        """Why this ticker may not use MarketData now, else None. Called under the lock."""
        if self.disabled:
            return str(self.disabled)
        if self.blocked_until is not None and self.now < self.blocked_until:
            return "ip_blocked"
        if self.exhausted:
            return "budget"
        left = self.left()
        if left <= float(self.p["reserve"]):
            return "budget"
        if self.fast and left <= float(self.p["fast_floor"]):
            return "budget_fast"
        if self.fast and tier != "radar" and left <= float(self.p["fast_movers_floor"]):
            return "budget_fast_movers"
        if tier != "radar" and left <= float(self.p["movers_floor"]):
            return "budget_movers"
        if live and left <= float(self.p["live_floor"]):
            return "budget_live"
        return None

    def _breaker_allows(self, endpoint: str) -> bool:
        b = self.breakers[endpoint]
        if not b["open"]:
            return True
        b["calls_open"] += 1
        return b["calls_open"] % int(self.p["probe_every"]) == 0

    def _record(self, endpoint: str, ok: bool) -> None:
        b = self.breakers[endpoint]
        if ok:
            b["fails"] = 0
            if b["open"]:
                b["good_probes"] += 1
                if b["good_probes"] >= int(self.p["good_to_close"]):
                    self.breakers[endpoint] = _fresh_breaker()
            return
        b["fails"] += 1
        if b["open"]:
            b["good_probes"] = 0
        elif b["fails"] >= int(self.p["breaker_trip"]):
            b.update(open=True, opened_at=_iso(self.now), calls_open=0, good_probes=0)

    def _fallback(self, symbol: str, reason: str) -> None:
        with self._lock:
            self.reasons[symbol] = reason
            self.run["fallbacks"][reason] = self.run["fallbacks"].get(reason, 0) + 1

    # ------------------------------------------------------------ requests
    def _request(self, endpoint: str, path: str, params: dict) -> tuple[int, Any, dict]:
        """One GET under the breaker. Returns (status, body, rx) for 200 / 203 / 204, rx = {"at": our clock when
        the answer arrived, "date": the server's Date header}; raises _Failure otherwise."""
        with self._lock:
            if not self._breaker_allows(endpoint):
                raise _Failure("breaker_open")
        url = f"{self.p['base_url']}/{path}"
        try:
            status, headers, body = self._fetch(url, params, float(self.p["timeout_s"]))
        except Exception as e:  # noqa: BLE001 - network errors fail this ticker over to Yahoo
            logger.info("marketdata %s: %s", endpoint, mask(type(e).__name__, self._tok))
            with self._lock:
                self._record(endpoint, False)
            raise _Failure("network") from None
        rx = {"at": self._clock(), "date": http_date((headers or {}).get("date"))}
        with self._lock:
            self._account(headers or {}, status, body)
            if status in (200, 203, 204):
                if status != 204 and not (isinstance(body, dict) and body.get("s") in ("ok", "no_data")):
                    self._record(endpoint, False)
                    raise _Failure("bad_body")
                self._record(endpoint, True)
                return status, body, rx
            if status == 401:
                self.disabled = "unauthorized"
            elif status == 402:
                self.disabled = "plan"
            elif status == 403:
                self.blocked_until = self.now + float(self.p["ip_block_s"])
            elif status == 429:
                if self.remaining is None or self.remaining <= 0 or not self.limit:
                    self.exhausted = True                # credits spent: Yahoo until the 09:30 ET reset
                else:
                    self._record(endpoint, False)        # too many concurrent requests
            elif status == 404:
                return status, None, rx                      # no data for the symbol: not the source's fault
            else:
                self._record(endpoint, False)
        reason = {401: "unauthorized", 402: "plan", 403: "ip_blocked", 429: "rate_limited"}.get(status, f"http_{status}")
        if status in (401, 402, 403):
            logger.warning("marketdata %s: HTTP %s (%s); Yahoo serves the option refresh", endpoint, status, reason)
        else:
            logger.info("marketdata %s: HTTP %s", endpoint, status)
        raise _Failure(reason)

    def _account(self, headers: dict, status: int, body: Any) -> None:
        """Credits from the X-Api-Ratelimit-* headers (consumed by this request, remaining, limit, reset)."""
        def hdr(name: str) -> int | None:
            v = _num(headers.get(f"x-api-ratelimit-{name}"))
            return int(v) if v is not None else None
        consumed, remaining, limit, reset = hdr("consumed"), hdr("remaining"), hdr("limit"), hdr("reset")
        if consumed is None and status in (200, 203):    # no header: estimate (cached 1, live 1 per contract)
            n = len((body or {}).get("optionSymbol") or []) if isinstance(body, dict) else 0
            consumed = 1 if self.p["mode"] == "cached" else max(n, 1)
        consumed = consumed or 0
        self.day["credits_used"] += consumed
        self.run["credits_used"] += consumed
        self.day["requests"] += 1
        self.run["requests"] += 1
        if limit:                                        # the free sample answers with zeros: no counter
            self.limit, self.remaining = limit, remaining
            if reset and reset > self.now:
                self.reset_at = float(reset)

    # ------------------------------------------------------------ chains
    def _strike_params(self, symbol: str, limit: int | None = None) -> dict:
        spot = self._spot.get(symbol)
        if limit is None and spot:
            band = float(self.o["ntm_band"]) + float(self.p["strike_slack"])
            return {"strike": f"{spot * (1 - band):.2f}-{spot * (1 + band):.2f}"}
        return {"strikeLimit": int(limit or self.p["strike_limit"])}

    def _check_fresh(self, stamp: dict) -> float | None:
        """The chain's age in seconds: the time the answer arrived minus its newest `updated` (not the refresh's
        start: on 2026-12-04 that comparison, clamped at 0, gave 0 for every reading). A stamp later than the
        receipt is counted (stamp_ahead) and the age floored at 0. Raises when too old during the regular session."""
        age = stamp.get("age_s")
        if stamp.get("ahead_s") is not None:
            with self._lock:
                self.run["stamp_ahead"] += 1
                self.day["stamp_ahead"] += 1
        if in_session(self.now) and (age is None or age > float(self.p["max_age_s"])):
            raise _Failure("stale")
        return age

    def _chain(self, symbol: str, params: dict) -> tuple[dict[int, dict], float | None, float | None, dict] | None:
        status, body, rx = self._request("chain", f"options/chain/{symbol}/", params)
        if status == 204:
            return None
        if status == 404 or not isinstance(body, dict) or body.get("s") != "ok":
            raise _Failure("no_data")
        chains, spot, newest = translate(body)
        if not chains or not spot:
            raise _Failure("no_data")
        self._px[symbol] = spot
        stamp = quote_stamp(rx["at"], rx["date"], stamp_stats(body), newest, float(self.p.get("stamp_ahead_tol_s", 2)))
        return chains, spot, newest, stamp

    def _note(self, symbol: str, age: float | None, mode: str, stamp: dict | None = None) -> None:
        delayed = age is None or age > float(self.p["delayed_after_s"])
        with self._lock:
            self.meta[symbol] = {"age_s": None if age is None else int(age), "delayed": delayed, "mode": mode,
                                 "stamp": stamp}
            if delayed:
                self.run["delayed"] += 1

    def _first(self, symbol: str, tier: str) -> dict | None:
        """The expiry-list call of ticker_metrics: cached window first, live on a miss or in live mode."""
        today = datetime.fromtimestamp(self.now, timezone.utc).astimezone(cal.ET).date()
        with self._lock:
            reason = self._gate(tier)
        if reason:
            raise _Failure(reason)
        if self.fast and self.p["mode"] != "cached":
            raise _Failure("mode")                       # fast refreshes never read live
        if self.p["mode"] == "cached":
            maxage = int(self.p["fast_maxage_min" if self.fast else "cached_maxage_min"])
            got = self._chain(symbol, {"mode": "cached", "maxage": f"{maxage}min",
                                       "dte": f"0-{int(self.p['window_dte'])}", **self._strike_params(symbol)})
            if got is not None:
                chains, spot, newest, stamp = got
                age = self._check_fresh(stamp)
                with self._lock:
                    self.run["cache_hits"] += 1
                self._cache[symbol] = chains
                self._note(symbol, age, "cached", stamp)
                exps = sorted(chains)
                chosen = pick_expiry(exps, today, int(self.o["min_dte"]))
                return result_doc(symbol, exps, chains.get(chosen), spot)
            with self._lock:
                self.run["cache_misses"] += 1
            if self.fast or tier != "radar" or not self.p.get("live_on_miss"):
                raise _Failure("cache_miss")
        with self._lock:
            reason = self._gate(tier, live=True)
        if reason:
            raise _Failure(reason if self.p["mode"] == "live" else f"cache_miss+{reason}")
        status, body, _rx = self._request("expirations", f"options/expirations/{symbol}/", {})
        if status == 404 or not isinstance(body, dict) or body.get("s") != "ok":
            raise _Failure("no_data")
        exps = []
        for s in body.get("expirations") or []:
            try:
                exps.append(yahoo_epoch(date.fromisoformat(str(s))))
            except ValueError:
                continue
        if not exps:
            raise _Failure("no_data")
        self._exps[symbol] = exps
        chosen = pick_expiry(exps, today, int(self.o["min_dte"]))
        got = self._chain(symbol, {"expiration": datetime.fromtimestamp(chosen, timezone.utc).date().isoformat(),
                                   **self._strike_params(symbol)})
        if got is None:
            raise _Failure("no_data")
        chains, spot, newest, stamp = got
        age = self._check_fresh(stamp)
        with self._lock:
            self.run["live"] += 1
        self._cache[symbol] = dict(chains)
        self._note(symbol, age, "live", stamp)
        return result_doc(symbol, exps, chains.get(chosen), spot)

    def _later(self, symbol: str, expiry: int) -> dict | None:
        """A per-expiry call: from the cached window; live mode reads the at-the-money pair of that expiry."""
        have = self._cache.get(symbol) or {}
        if expiry in have:
            return result_doc(symbol, self._exps.get(symbol) or sorted(have), have[expiry], self._px.get(symbol))
        if symbol not in self._exps:                     # cached window: an expiry outside it has no chain
            return result_doc(symbol, sorted(have), None, self._px.get(symbol))
        try:
            got = self._chain(symbol, {"expiration": datetime.fromtimestamp(expiry, timezone.utc).date().isoformat(),
                                       "strikeLimit": int(self.p["term_strike_limit"])})
        except _Failure:
            got = None
        chain = (got[0] if got else {}).get(expiry)
        have[expiry] = chain
        return result_doc(symbol, self._exps[symbol], chain, self._px.get(symbol))

    def chains(self, tier_of: Callable[[str], str], spot_of: Callable[[str], float | None] | None = None) -> Chains:
        """The Chains provider: None (any failure) sends the ticker to Yahoo; the reason is kept per symbol."""
        def get_chain(symbol: str, expiry: int | None = None) -> dict | None:
            if expiry is not None:
                return self._later(symbol, int(expiry))
            self._spot[symbol] = spot_of(symbol) if spot_of else None
            try:
                return self._first(symbol, tier_of(symbol))
            except _Failure as f:
                self._cache.pop(symbol, None)
                self._fallback(symbol, f.reason)
                return None
            except Exception as e:  # noqa: BLE001 - a translation bug must not cost the ticker its Yahoo reading
                logger.warning("marketdata %s: %s", symbol, mask(f"{type(e).__name__}: {e}", self._tok))
                self._fallback(symbol, "error")
                return None
        return get_chain

    # ------------------------------------------------------------ the persisted document
    def blocked(self) -> str | None:
        """Why a fast refresh may not start at all (the feed off, blocked or short of credits), else None."""
        with self._lock:
            return self._gate("radar")

    def _fast_doc(self, result: dict | None) -> dict:
        """The `fast` block: the switch and cadence, today's totals and the last fast refresh (`result`: its
        updated / kept counts). A full refresh carries the block as it is."""
        fast = dict(self._fast_state)
        cfg = self.o.get("fast") or {}
        fast.update(enabled=bool(cfg.get("enabled")), interval_s=cfg.get("interval_s"),
                    maxage_min=int(self.p["fast_maxage_min"]), floor=int(self.p["fast_floor"]))
        if self.fast and result is not None:
            d = fast.get("day") if isinstance(fast.get("day"), dict) else {}
            fast["day"] = {"runs": int(d.get("runs") or 0) + 1,
                           "credits_used": int(d.get("credits_used") or 0) + self.run["credits_used"],
                           "updated": int(d.get("updated") or 0) + int(result.get("updated") or 0),
                           "kept": int(d.get("kept") or 0) + int(result.get("kept") or 0)}
            fast["last"] = {"at": _iso(self.now), "tickers": int(result.get("tickers") or 0),
                            "updated": int(result.get("updated") or 0), "kept": int(result.get("kept") or 0),
                            "kept_reasons": dict(result.get("kept_reasons") or {}),
                            "credits_used": self.run["credits_used"], "requests": self.run["requests"],
                            "cache_hits": self.run["cache_hits"], "cache_misses": self.run["cache_misses"],
                            "stamp_ahead": self.run["stamp_ahead"], "duration_ms": result.get("duration_ms")}
        return fast

    def doc(self, sources: dict[str, str], fast_result: dict | None = None) -> dict:
        """radar_runtime.option_feed after this refresh: today's totals, the budget, the breakers, `last` (the
        last full refresh) and `fast` (the fast refreshes; `fast_result` after one)."""
        by_source: dict[str, int] = {}
        for s in sources.values():
            by_source[s] = by_source.get(s, 0) + 1
        if not self.fast:                    # a fast refresh's names are counted in its own block
            for k, v in by_source.items():
                self.day["by_source"][k] = self.day["by_source"].get(k, 0) + v
            for k, v in self.run["fallbacks"].items():
                self.day["fallbacks"][k] = self.day["fallbacks"].get(k, 0) + v
        return {
            "schema": SCHEMA, "enabled": True, "mode": self.p["mode"], "reset_at": _iso(self.reset_at),
            "daily_cap": int(self.p["daily_cap"]), "remaining": self.remaining, "limit": self.limit,
            "left": int(self.left()), "disabled": self.disabled, "exhausted": self.exhausted,
            "blocked_until": _iso(self.blocked_until) if self.blocked_until and self.blocked_until > self.now else None,
            "breakers": self.breakers, "day": self.day,
            "last": self._prev_last if self.fast else
            {"at": _iso(self.now), "tickers": len(sources), "by_source": by_source, **self.run},
            "fast": self._fast_doc(fast_result),
            **self.carry,
        }


def marketdata_chains(fetch: MdFetch | None, tok: str, *, now: float | None = None, state: dict | None = None,
                      tier_of: Callable[[str], str] = lambda s: "radar",
                      spot_of: Callable[[str], float | None] | None = None,
                      params: dict = MARKETDATA) -> Chains:
    """A stand-alone MarketData Chains provider (one feed, no persisted state): for the smoke test and tools.
    radar.options.refresh builds a MarketDataFeed itself to persist the budget between refreshes."""
    clock = time.time if now is None else (lambda: now)       # a given `now` pins receipt times too (tests, replays)
    feed = MarketDataFeed(tok, state, clock(), fetch=fetch, params=params, clock=clock)
    return feed.chains(tier_of, spot_of)
