"""MarketData vs Yahoo at the same moment: the "shadow" Yahoo reads of the full option refresh (config.SOURCE_STUDY).

Called by radar.options.refresh after the real work is stored, only with MarketData on (a token, not the
extended-hours scan) and in the regular session. For a sample of the tickers MarketData served in this refresh
(radar names first, then movers, up to `per_refresh`) the same metrics are read from Yahoo and the pair
(MarketData reading as stored, Yahoo reading) goes to radar_option_shadow for radar/source_compare.py.

What it never touches: the ticker's row in radar_option_metrics (the page keeps the MarketData reading), its
`iv_first`, radar_option_history (option_lag keeps pairing real Yahoo-served rows only), MarketData itself (no
request, no credit) and the feed's counters and fallback statistics. Its own counters live in
option_feed.source_study. It runs on daemon threads against a deadline counted from the refresh's start, so it
can neither delay the refresh past OPTIONS.timeout_s nor fail it: a read still running at the deadline is
abandoned. A failed read (429, network, no chain) or one without a two-sided quote (Yahoo before ~09:46 ET) is
not recorded, only counted.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Callable

from . import calendar_nyse as cal
from .config import OPTIONS, SOURCE_STUDY

logger = logging.getLogger(__name__)

DAY_KEYS = ("refreshes", "tried", "recorded", "failed", "no_quotes", "not_started", "cut_short", "yahoo_requests")


def _today(now: float) -> date:
    return datetime.fromtimestamp(now, timezone.utc).astimezone(cal.ET).date()


def end_day(started: date, cfg: dict = SOURCE_STUDY) -> date:
    """The study's last day: `end_date` when set, else the trading_days-th session from `started` (inclusive)."""
    if cfg.get("end_date"):
        return date.fromisoformat(str(cfg["end_date"]))
    return cal.next_sessions(started, max(int(cfg.get("trading_days") or 1), 1))[-1].day


def study_doc(prev: Any, now: float, cfg: dict = SOURCE_STUDY) -> dict:
    """option_feed.source_study before this refresh's reads: started / ends / state, today's counters (a new ET
    day starts them over), the running totals. `state`: off (switched off), running, ended."""
    p = prev if isinstance(prev, dict) else {}
    today = _today(now)
    started = p.get("started")
    out: dict = {"enabled": bool(cfg.get("enabled")), "started": started, "ends": p.get("ends"),
                 "per_refresh": int(cfg.get("per_refresh") or 0),
                 "pairs": int(p.get("pairs") or 0), "sessions": int(p.get("sessions") or 0),
                 "last_session": p.get("last_session"), "last": p.get("last")}
    day = p.get("day") if isinstance(p.get("day"), dict) and p["day"].get("date") == today.isoformat() else {}
    out["day"] = {"date": today.isoformat(), **{k: int(day.get(k) or 0) for k in DAY_KEYS}}
    if not cfg.get("enabled"):
        out["state"] = "off"
        return out
    start = date.fromisoformat(started) if started else today
    ends = end_day(start, cfg)
    out["ends"] = ends.isoformat()
    out["state"] = "ended" if today > ends else "running"
    return out


def _quoted(doc: dict) -> bool:
    """A two-sided at-the-money quote on at least one side (Yahoo has none before ~09:46 ET and after hours)."""
    for s in ((doc.get("sides") or {}).get("call"), (doc.get("sides") or {}).get("put")):
        a = (s or {}).get("atm") or {}
        if a.get("bid") and a.get("ask"):
            return True
    return False


def _times(captured: list[dict], doc: dict) -> dict:
    """What Yahoo itself says about time: the stock quote's regularMarketTime and the at-the-money contracts'
    lastTradeDate (the last trade, not the quote's time: Yahoo gives no per-quote time for bid / ask)."""
    out: dict = {"quote_time": None, "call_last_trade": None, "put_last_trade": None}
    for res in captured:
        t = (res.get("quote") or {}).get("regularMarketTime")
        if isinstance(t, (int, float)) and t > 0:
            out["quote_time"] = int(t) if out["quote_time"] is None else max(out["quote_time"], int(t))
    exp = doc.get("expiry")
    for res in captured:
        for ch in res.get("options") or []:
            e = ch.get("expirationDate")
            if not exp or not isinstance(e, (int, float)) or datetime.fromtimestamp(int(e), timezone.utc).date().isoformat() != exp:
                continue
            for kind in ("call", "put"):
                strike = (((doc.get("sides") or {}).get(kind) or {}).get("atm") or {}).get("strike")
                for c in ch.get(f"{kind}s") or []:
                    if strike is not None and c.get("strike") == strike and isinstance(c.get("lastTradeDate"), (int, float)):
                        out[f"{kind}_last_trade"] = int(c["lastTradeDate"])
    return out


def _directions(state: dict) -> dict[str, str]:
    from .options import radar_directions
    out = radar_directions(state)
    for m in state.get("movers") or []:
        if isinstance(m, dict) and isinstance(m.get("ticker"), str) and m.get("direction") in ("up", "down"):
            out.setdefault(m["ticker"], m["direction"])
    return out


def pick(got: dict[str, dict], radar_list: list[str], limit: int) -> list[tuple[str, str]]:
    """[(ticker, tier)]: the tickers MarketData served in this refresh, radar names in the radar's order first,
    then movers in refresh order, at most `limit`."""
    md = [s for s, d in got.items() if (d or {}).get("source") == "marketdata"]
    radar = [s for s in radar_list if s in md]
    movers = [s for s in md if s not in set(radar_list)]
    return ([(s, "radar") for s in radar] + [(s, "mover") for s in movers])[:max(limit, 0)]


def collect(store: Any, *, state: dict, got: dict[str, dict], radar_list: list[str], now: float, t0: float,
            fetch: Any, base: dict[str, dict], histories: dict[str, list[float]], prev_study: Any,
            cfg: dict = SOURCE_STUDY, params: dict = OPTIONS, mono: Callable[[], float] = time.monotonic,
            wall: Callable[[], float] = time.time) -> tuple[dict, dict] | None:
    """Shadow-read a sample of `got` from Yahoo and store the pairs. Returns (option_feed.source_study, a result
    for the refresh's JSON line), or None when nothing applies (outside the regular session)."""
    from .marketdata import in_session
    if not in_session(now):
        return None
    doc = study_doc(prev_study, now, cfg)
    if doc["state"] != "running":
        return doc, {"status": doc["state"]}
    day = doc["day"]
    day["refreshes"] += 1
    targets = pick(got, radar_list, int(cfg.get("per_refresh") or 0))
    t_start = mono()
    if not targets:
        return doc, {"status": "nothing_to_read"}
    if t_start - t0 > float(cfg["start_by_s"]):
        day["not_started"] += 1
        return doc, {"status": "no_time", "elapsed_s": round(t_start - t0, 1)}
    from .options import (CONTEXT_KEYS, _get, history_doc, iv_risk, score_iv, tag_source, ticker_metrics)

    deadline = t0 + float(cfg["deadline_s"])
    timeout = float(cfg["fetch_timeout_s"])
    lock = threading.Lock()
    closed = threading.Event()
    requests = [0]
    captured: dict[str, list[dict]] = {}
    out: dict[str, dict | str] = {}          # ticker -> yahoo doc, or "failed" / "no_quotes"

    def counted(url: str, p: dict, t: float) -> Any:
        with lock:
            requests[0] += 1
        return fetch(url, p, t)

    def get_chain(symbol: str, expiry: int | None = None) -> dict | None:
        left = deadline - mono()
        if left < 1.0 or closed.is_set():
            return None
        res = _get(counted, symbol, {} if expiry is None else {"date": expiry}, min(timeout, left))
        if res:
            with lock:
                captured.setdefault(symbol, []).append(res)
        return res

    queue = list(targets)

    def work() -> None:
        while not closed.is_set():
            with lock:
                if not queue:
                    return
                sym, _tier = queue.pop(0)
            try:
                d = ticker_metrics(get_chain, sym, now, base.get(sym), params, swing=False)
                read_at = wall()
                if d is not None:
                    tag_source(d, "yahoo")
                    d["read_at"] = datetime.fromtimestamp(read_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    d["read_after_s"] = round(read_at - now, 1)
                    with lock:
                        d["yahoo_times"] = _times(list(captured.get(sym) or []), d)
            except Exception:  # noqa: BLE001 - one bad chain costs that ticker only
                logger.info("shadow %s: unreadable", sym, exc_info=True)
                d = None
            with lock:
                if not closed.is_set():
                    out[sym] = d if d is not None and _quoted(d) else ("failed" if d is None else "no_quotes")

    threads = [threading.Thread(target=work, name=f"radar-shadow-{i}", daemon=True)
               for i in range(max(1, min(int(cfg.get("workers") or 1), len(targets))))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(max(0.0, deadline - mono()))
    with lock:
        closed.set()
        results = dict(out)
        n_requests = requests[0]
    cut = sum(1 for s, _ in targets if s not in results)

    dirs = _directions(state)
    rows = []
    for sym, tier in targets:
        y = results.get(sym)
        if not isinstance(y, dict):
            continue
        md = got[sym]
        for k in CONTEXT_KEYS:              # FMP's earnings dates and catalysts, as on the MarketData row
            if k in md and k not in ("earnings_before_expiry",):
                y[k] = md[k]
        if y.get("earnings_date") and y.get("expiry"):
            y["earnings_before_expiry"] = date.fromisoformat(y["earnings_date"]) <= date.fromisoformat(y["expiry"])
        y["iv_first"], y["iv_change_pts"], y["iv_change_pct"] = None, None, None
        y["iv_risk"] = iv_risk(y, now)
        y["iv_score"] = score_iv(y, histories.get(sym) or [])
        yh = history_doc(y)
        yh.update(read_at=y.get("read_at"), read_after_s=y.get("read_after_s"), yahoo_times=y.get("yahoo_times"))
        rows.append({"ticker": sym, "direction": dirs.get(sym), "tier": tier, "md": history_doc(md), "yahoo": yh})
    recorded = 0
    if rows:
        try:
            store.put_option_shadow(rows, datetime.fromtimestamp(now, timezone.utc), int(cfg.get("keep_days") or 45))
            recorded = len(rows)
        except Exception:  # noqa: BLE001 - the study is a bonus: never fails the refresh
            logger.warning("shadow: pairs not written", exc_info=True)
    failed = sum(1 for v in results.values() if v == "failed")
    no_quotes = sum(1 for v in results.values() if v == "no_quotes")
    today = day["date"]
    if recorded:
        if doc["started"] is None:
            doc["started"] = today
            doc["ends"] = end_day(date.fromisoformat(today), cfg).isoformat()
        if doc["last_session"] != today:
            doc["sessions"] += 1
            doc["last_session"] = today
        doc["pairs"] += recorded
    day.update(tried=day["tried"] + len(targets), recorded=day["recorded"] + recorded, failed=day["failed"] + failed,
               no_quotes=day["no_quotes"] + no_quotes, cut_short=day["cut_short"] + cut,
               yahoo_requests=day["yahoo_requests"] + n_requests)
    dur = int((mono() - t_start) * 1000)
    doc["last"] = {"at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "tried": len(targets), "recorded": recorded, "failed": failed, "no_quotes": no_quotes,
                   "cut_short": cut, "yahoo_requests": n_requests, "duration_ms": dur}
    return doc, {"status": "ok", **{k: v for k, v in doc["last"].items() if k != "at"}}
