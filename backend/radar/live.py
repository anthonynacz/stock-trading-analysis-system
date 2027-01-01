"""Fast stock prices between scans (config.LIVE): display only.

Right after each scan and in the fast slots between scans (boundary + 2:50 and + 4:50, the worker's
fast_option_slot), the worker calls `refresh`: ONE FMP batch /quote (two above LIVE.batch symbols) for the radar's
names (members, warming up, trending, today's exits) and the listed movers. The prices go to
radar_runtime.fast_quotes with a short ring of recent prices per ticker:

    {"schema": 1, "at": "<ISO Z of the refresh>", "source": "fmp",
     "tickers": {"NVDA": {"prev_close": 180.1, "pts": [[epoch, price], ...]}, ...}}

GET /api/radar serves `overlay(doc, state, now)`: per ticker the latest price, today's move, the move since entry
(members) and the 2 / 4 minute moves (LIVE.windows). It never touches the snapshot, the engine, the verdicts or
the filters: entries and exits are still decided by the 5-minute scan only. A quote older than LIVE.max_age_s,
or not newer than the scan, is not served, so after the close or a failed refresh the overlay simply ages out.

Without FMP_API_KEY (or with LIVE.enabled off) nothing is requested or written. The key travels in the
`apikey` header only and is never logged.
"""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Callable

from . import fmp_usage
from .config import LIVE

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)      # INFO lines carry full URLs
logging.getLogger("httpcore").setLevel(logging.WARNING)

SCHEMA = 1
FMP_QUOTE_URL = "https://financialmodelingprep.com/api/v3/quote/{}"
# (url, timeout) -> (HTTP status, JSON body or None)
Get = Callable[[str, float], tuple[int, Any]]


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) and f > 0 else None


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(value: Any) -> float | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def live_tickers(state: dict, limit: int) -> list[str]:
    """The radar's names first (members, heating, trending, today's exits), then the listed movers."""
    names: list[Any] = []
    for key in ("members", "heating", "trending", "recent_exits", "movers"):
        names += [r.get("ticker") for r in state.get(key) or [] if isinstance(r, dict)]
    return list(dict.fromkeys(t for t in names if isinstance(t, str) and t))[:max(limit, 0)]


# ---------------------------------------------------------------- the ring and the moves (pure)

def update(doc: dict | None, quotes: dict[str, dict], now: float, params: dict = LIVE) -> dict:
    """The stored document after a refresh at `now`: a point (now, price) per quoted ticker, points older than
    ring_s dropped, at most max_points kept; tickers with no point left are dropped."""
    old = (doc or {}).get("tickers") if isinstance(doc, dict) and doc.get("schema") == SCHEMA else None
    old = old if isinstance(old, dict) else {}
    out: dict[str, dict] = {}
    for sym in set(old) | set(quotes):
        rec = old.get(sym) if isinstance(old.get(sym), dict) else {}
        pts = [p for p in rec.get("pts") or [] if isinstance(p, list) and len(p) == 2
               and isinstance(p[0], (int, float)) and _num(p[1]) and now - p[0] <= float(params["ring_s"])
               and p[0] < now]
        q = quotes.get(sym)
        prev_close = rec.get("prev_close")
        if q:
            pts.append([int(now), round(float(q["price"]), 4)])
            prev_close = q.get("prev_close") or prev_close
        pts = pts[-int(params["max_points"]):]
        if pts:
            out[sym] = {"prev_close": prev_close, "pts": pts}
    return {"schema": SCHEMA, "at": iso(now), "source": "fmp", "tickers": out}


def move(pts: list, window: dict) -> float | None:
    """The latest price against the point whose age (seconds before the latest point) is inside
    [min_s, max_s], the one nearest target_s; None when there is none."""
    if not pts:
        return None
    t1, p1 = pts[-1]
    best = None
    for t, p in pts[:-1]:
        age = t1 - t
        if window["min_s"] <= age <= window["max_s"] and (best is None or abs(age - window["target_s"])
                                                          < abs(t1 - best[0] - window["target_s"])):
            best = (t, p)
    return round((p1 / best[1] - 1.0) * 100.0, 2) if best and best[1] else None


def overlay(doc: dict | None, state: dict, now: float, params: dict = LIVE) -> dict | None:
    """What GET /api/radar serves as `fast_quotes`: {at, age_s, source, max_age_s, rows: {ticker: {price, at,
    chg_day_pct, since_entry_pct, chg_2m_pct, chg_4m_pct}}}. A row only when its latest price is at most
    max_age_s old and newer than the scan (state.generated_at). None when nothing qualifies."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("tickers"), dict):
        return None
    scan_at = epoch(state.get("generated_at")) or 0.0
    entries = {m.get("ticker"): _num(m.get("entry_price")) for m in state.get("members") or [] if isinstance(m, dict)}
    mover_prev = {m.get("ticker"): _num(m.get("prev_close")) for m in state.get("movers") or [] if isinstance(m, dict)}
    rows: dict[str, dict] = {}
    for sym, rec in doc["tickers"].items():
        pts = rec.get("pts") if isinstance(rec, dict) else None
        if not pts:
            continue
        t, price = pts[-1]
        if now - t > float(params["max_age_s"]) or t < scan_at:
            continue
        # Today's move against the scan's own previous close for a mover (its list is ranked on it), else FMP's.
        prev = mover_prev.get(sym) or _num(rec.get("prev_close"))
        entry = entries.get(sym)
        rows[sym] = {
            "price": price, "at": iso(t),
            "chg_day_pct": round((price / prev - 1.0) * 100.0, 2) if prev else None,
            "since_entry_pct": round((price / entry - 1.0) * 100.0, 2) if entry else None,
            "chg_2m_pct": move(pts, params["windows"]["2m"]),
            "chg_4m_pct": move(pts, params["windows"]["4m"]),
        }
    if not rows:
        return None
    at = epoch(doc.get("at"))
    return {"at": doc.get("at"), "age_s": int(now - at) if at else None, "source": doc.get("source"),
            "max_age_s": int(params["max_age_s"]), "rows": rows}


# ---------------------------------------------------------------- fetching

def _key() -> str:
    return os.environ.get("FMP_API_KEY", "").strip()


def http_get(client: Any) -> Get:
    """A Get over an httpx.Client that carries the key in its `apikey` header."""
    import httpx

    def get(url: str, timeout: float) -> tuple[int, Any]:
        try:
            r = client.get(url, timeout=timeout)
            fmp_usage.count("fast prices", r)
        except httpx.HTTPError as e:
            logger.info("fast prices: %s", type(e).__name__)
            return 0, None
        try:
            return r.status_code, r.json() if r.content else None
        except ValueError:
            return r.status_code, None
    return get


def fmp_quotes(symbols: list[str], get: Get, params: dict = LIVE) -> dict[str, dict] | None:
    """{symbol: {price, prev_close}} from FMP's batch /quote (LIVE.batch symbols per request); None when a
    request failed (nothing is stored then)."""
    out: dict[str, dict] = {}
    n = int(params["batch"])
    for i in range(0, len(symbols), n):
        status, body = get(FMP_QUOTE_URL.format(",".join(symbols[i:i + n])), float(params["timeout_s"]))
        if status != 200 or not isinstance(body, list):
            logger.info("fast prices: FMP /quote answered %s", status)
            return None
        for row in body:
            if not isinstance(row, dict):
                continue
            px = _num(row.get("price"))
            if isinstance(row.get("symbol"), str) and px:
                out[row["symbol"]] = {"price": px, "prev_close": _num(row.get("previousClose"))}
    return out


def refresh(store: Any, *, clock: Callable[[], float] = time.time, get: Get | None = None,
            params: dict = LIVE) -> dict:
    """One fast price refresh: read the snapshot's names, one FMP batch quote, store the ring. {"status": "off"}
    without a key or with LIVE.enabled off (nothing requested, nothing written)."""
    if not params.get("enabled"):
        return {"status": "off", "reason": "disabled"}
    key = _key()
    if not key:
        return {"status": "off", "reason": "no_key"}
    t0 = time.monotonic()
    names = live_tickers(store.load_state() or {}, int(params["max_tickers"]))
    if not names:
        return {"status": "ok", "tickers": 0, "quoted": 0, "duration_ms": 0}
    now = clock()
    client = None
    if get is None:
        import httpx
        client = httpx.Client(headers={"apikey": key, "Accept": "application/json", "User-Agent": "radar-live/1"})
        get = http_get(client)
    try:
        quotes = fmp_quotes(names, get, params)
    finally:
        if client is not None:
            client.close()
    if quotes is None:
        return {"status": "error", "tickers": len(names), "duration_ms": int((time.monotonic() - t0) * 1000)}
    store.put_fast_quotes(update(store.get_fast_quotes(), quotes, now, params))
    return {"status": "ok", "tickers": len(names), "quoted": len(quotes),
            "duration_ms": int((time.monotonic() - t0) * 1000)}
