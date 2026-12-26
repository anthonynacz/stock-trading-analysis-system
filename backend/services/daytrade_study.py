"""Does any same-day setup make money with options, after what the options cost to trade? (measured; not advice)

    python -m services.daytrade_study [--cache DIR]

Read-only: SELECTs in a read-only session plus the phase study's cached FMP 1-minute bars (radar/tools/phase_study.py:
~520 stocks, 80 sessions from 2026-08-18). No download, no credits. Rules fixed on 2026-12-26, before any result was seen:

TIMING    a signal uses finished 1-minute bars only; the trade is done at the close of the NEXT minute (one minute to act),
          and so is every exit. Everything is closed by 15:55 ET. Half days are left out. RVOL = volume since the open
          against the average of the same minutes in the up to 14 earlier sessions (at least 10).
SETUPS    each trades in the direction of the move unless it says otherwise; at most TOP names a day per setup, highest RVOL:
  open5     first 5 minutes: the TOP names by RVOL (> 1), side of the first 5-minute candle, entered when price passes that
            candle's high / low before 12:00. Exit: 10% of the 14-day average daily range against the entry.
  open30    RVOL >= 1.5 at 10:00, first 1-minute close beyond the first 30 minutes' range before 12:00. Exit: a close back
            past the middle of that range.
  gap_go    opened 3%+ away from yesterday's close, RVOL >= 1.5 and still beyond the open at 10:00. Exit: a close back
            through the open.
  gap_fade  opened 3%+ away, but at 10:00 back on the other side of the open: trade toward yesterday's close. Exit: there, or
            a new extreme beyond the first 30 minutes' range.
  trend     at 11:30: 2%+ from the open, RVOL >= 1.5, on the right side of VWAP in 90% of the minutes since 10:00. Exit:
            a close across VWAP.
  late      at 15:00: 3%+ from yesterday's close. Exit: 15:55 only.
  radar     the Momentum Radar's own entries (replayed, 5-minute grid; from 2026-09-16). Exit: the radar's exit.
OPTION    one at-the-money call (up) or put (down), first Friday at least 7 days away, priced by Black-Scholes at an implied
          vol that stays constant during the trade. IV = the name's stored reading of the last 7 days before the session, else
          its median stored reading times sqrt(20-day realised vol then / its median realised vol of the stored days).
          Bought at the ask, sold at the bid: the name's median spread in the 15:40 chain snapshots, times a factor for the
          time of day measured on the radar's option readings; COMMISSION a contract and side. Left out: names whose typical
          spread is above 10%, contracts above $1,200, names without a stored spread or IV.
CHECK     the pricing against real quotes: the same contract read again 20 to 40 minutes later (radar_option_history).
TESTS     average return per day, then over days; block bootstrap (blocks of 5 days):
  D1 each setup makes money: 95% interval above zero and both halves of the period positive = YES; the mirror image = NO;
     else NOT SHOWN; under MIN_DAYS days NOT ENOUGH DATA. Seven setups are tried, so only a "strict" YES (99.5%) counts as
     found; a plain YES is a candidate for a test on new days.
  D2 a 20% trailing stop on the option (from the best bid since entry) minus the setup's own exit, all setups together.
Shown without a verdict: the stock's move alone, the opposite side, and the result at 20% lower / higher IV.
Prints aggregates only (the deploy log is public).
"""
from __future__ import annotations

import argparse
import logging
import math
import signal as _signal
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import numpy as np
from sqlalchemy import select

from radar.calendar_nyse import EARLY_CLOSES
from radar.tools import phase_study as ps
from services import signal_report as sr
from services.contract_replay import judge
from utils.greeks import RISK_FREE_RATE

ET = ZoneInfo("America/New_York")
SETUPS = ("open5", "open30", "gap_go", "gap_fade", "trend", "late", "radar")
TOP, GAP, RVOL, MOVE, LATE = 20, 0.03, 1.5, 0.02, 0.03
SEED, MIN_SEED = 14, 10
MINUTES, NOON, END = 390, 150, 384              # bar 384 closes at 15:55
M30, M1130, M1500 = 29, 119, 329                # the bars that close at 10:00, 11:30 and 15:00
MAX_SPREAD, MAX_COST, COMMISSION, STOP, BLOCK = 0.10, 1200, 0.65, 0.20, 5
YEAR = 365 * 24 * 60                            # minutes
TIME_LIMIT_S = 840


@dataclass
class Trade:
    day: str
    setup: str
    sym: str
    d: int          # +1 up, -1 down
    a: int          # entry bar
    b: int          # exit bar


# ── Bars ─────────────────────────────────────────────────────────────────────

@dataclass
class Day:
    """One session on its full minute grid: rows = symbols; a minute without a trade repeats the last close."""
    syms: list[str]
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray


def grid(md: Any, op: int) -> Day:
    row = np.repeat(np.arange(len(md.symbols)), np.diff(md.starts))
    col = (md.ts - op) // 60
    ok = (col >= 0) & (col < MINUTES)
    row, col = row[ok], col[ok]
    shape = (len(md.symbols), MINUTES)

    def fill(x: np.ndarray, empty: float) -> np.ndarray:
        out = np.full(shape, empty)
        out[row, col] = x[ok]
        return out
    c, v = fill(md.c, np.nan), fill(md.v, 0.0)
    idx = np.where(np.isfinite(c), np.arange(MINUTES), 0)
    np.maximum.accumulate(idx, axis=1, out=idx)
    filled = c[np.arange(shape[0])[:, None], idx]
    o, h, l = (np.where(np.isfinite(c), fill(x, np.nan), filled) for x in (md.o, md.h, md.l))
    keep = np.isfinite(filled).all(axis=1)      # traded in the first minute
    return Day([str(s) for s, k in zip(md.symbols, keep) if k], o[keep], h[keep], l[keep], filled[keep], v[keep])


def daily_facts(b: Any, d: str) -> tuple[float, float, float, float] | None:
    """(yesterday's close, average daily range of 14 sessions, today's official open, 20-day realised vol before d)."""
    if b is None:
        return None
    i = int(np.searchsorted(b.day, np.datetime64(d)))
    if i < 22 or i >= len(b.day) or b.day[i] != np.datetime64(d):
        return None
    pc = b.c[i - 15:i - 1]
    tr = np.maximum(b.h[i - 14:i], pc) - np.minimum(b.l[i - 14:i], pc)
    hv = float(np.std(np.diff(np.log(b.c[i - 21:i])), ddof=1) * math.sqrt(252))
    out = (float(b.c[i - 1]), float(np.mean(tr)), float(b.o[i]), hv)
    return out if all(math.isfinite(x) and x > 0 for x in out) else None


# ── Setups (pure) ────────────────────────────────────────────────────────────

def first(cond: np.ndarray, lo: int, hi: int) -> int | None:
    """The first True bar in [lo, hi)."""
    w = np.flatnonzero(cond[lo:hi])
    return lo + int(w[0]) if len(w) else None


def closed(cond: np.ndarray, a: int) -> int:
    """The bar an exit is done at: the one after the first True after the entry, END at the latest."""
    j = first(cond, a + 1, END)
    return END if j is None else min(j + 1, END)


def signals(o: np.ndarray, h: np.ndarray, l: np.ndarray, c: np.ndarray, v: np.ndarray, prev: float, atr: float,
            rv: dict[int, float | None]) -> dict[str, tuple[float, int, int, int]]:
    """{setup: (RVOL for ranking, direction, entry bar, exit bar)} of one name in one session."""
    out: dict[str, tuple[float, int, int, int]] = {}
    op = o[0]
    hi5, lo5, hi30, lo30 = h[:5].max(), l[:5].min(), h[:30].max(), l[:30].min()

    def add(name: str, rvol: float, d: int, sig: int | None, exit_if: Callable[[int], np.ndarray] | None) -> None:
        if sig is not None and sig + 1 < END:
            a = sig + 1
            out[name] = (rvol, d, a, END if exit_if is None else closed(exit_if(a), a))

    if rv[5] and rv[5] > 1 and c[4] != op:
        d = 1 if c[4] > op else -1
        add("open5", rv[5], d, first(h > hi5 if d > 0 else l < lo5, 5, NOON),
            lambda a: (l <= c[a] - 0.1 * atr) if d > 0 else (h >= c[a] + 0.1 * atr))
    busy = rv[30] is not None and rv[30] >= RVOL
    if busy:
        up, down = first(c > hi30, 30, NOON), first(c < lo30, 30, NOON)
        if up is not None or down is not None:
            d30 = 1 if down is None or (up is not None and up < down) else -1
            mid = (hi30 + lo30) / 2
            add("open30", rv[30], d30, up if d30 > 0 else down, lambda a: d30 * (c - mid) < 0)
    gap = op / prev - 1
    if abs(gap) >= GAP:
        g = 1 if gap > 0 else -1
        side = g * (c[M30] - op)
        if busy and side > 0:
            add("gap_go", rv[30], g, M30, lambda a: g * (c - op) < 0)
        if side < 0 and g * (c[M30] - prev) > 0:
            far = hi30 if g > 0 else lo30
            add("gap_fade", rv[30] or 0.0, -g, M30, lambda a: (g * (c - prev) <= 0) | (g * (c - far) > 0))
    if rv[120] is not None and rv[120] >= RVOL and abs(c[M1130] / op - 1) >= MOVE:
        t = 1 if c[M1130] > op else -1
        vol = np.cumsum(v)
        vwap = np.cumsum((h + l + c) / 3 * v) / np.maximum(vol, 1e-9)
        if t * (c[M1130] - vwap[M1130]) > 0 and np.mean(t * (c[30:120] - vwap[30:120]) > 0) >= 0.9:
            add("trend", rv[120], t, M1130, lambda a: t * (c - vwap) < 0)
    if abs(c[M1500] / prev - 1) >= LATE:
        add("late", rv[330] or 0.0, 1 if c[M1500] > prev else -1, M1500, None)
    return out


def radar_trades(entries: list[dict], opens: dict[str, int]) -> dict[str, list[tuple[str, int, int, int]]]:
    """The replayed radar entries as {session: [(symbol, direction, entry bar, exit bar)]}, one minute after each."""
    out: dict[str, list] = defaultdict(list)
    for e in entries:
        op = opens.get(e["session"])
        if op is None:
            continue
        a, b = (int(e["T"]) - op) // 60, (int(e["X"]) - op) // 60       # the bar after the one that ends then
        d = e["dir"] if e["dir"] in (1, -1) else (1 if e["dir"] == "up" else -1)
        if 0 < a < END:
            out[e["session"]].append((e["sym"], d, a, min(max(b, a + 1), END)))
    return out


# ── Option pricing ───────────────────────────────────────────────────────────

def _cdf(x: np.ndarray) -> np.ndarray:
    s, x = np.where(x >= 0, 1.0, -1.0), np.abs(x)
    t = 1 / (1 + 0.3275911 * x / math.sqrt(2))
    p = ((((1.061405429 * t - 1.453152027) * t + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t
    return 0.5 * (1 + s * (1 - p * np.exp(-x * x / 2)))


def price(spot: np.ndarray, k: float, t: np.ndarray, iv: float, d: int) -> np.ndarray:
    spot, t = np.asarray(spot, float), np.asarray(t, float)
    s = iv * np.sqrt(t)
    d1 = (np.log(spot / k) + (RISK_FREE_RATE + iv * iv / 2) * t) / s
    disc = k * np.exp(-RISK_FREE_RATE * t)
    call = spot * _cdf(d1) - disc * _cdf(d1 - s)
    return call if d > 0 else call - spot + disc


def expiry_for(d: date) -> date:
    e = d + timedelta(days=7)
    return e + timedelta(days=(4 - e.weekday()) % 7)


def slot(bar: int) -> int:
    """0 before 10:30, 1 until 15:00, 2 after."""
    return 0 if bar < 60 else 1 if bar < 330 else 2


def option_trade(c: np.ndarray, day: date, d: int, a: int, b: int, iv: float, spread: float,
                 factor: tuple[float, float, float]) -> dict[str, float] | None:
    """Bought at bar a's close, sold at bar b's: return on what was paid, and the same with the 20% trailing stop."""
    bars = np.arange(a, b + 1)
    t = ((expiry_for(day) - day).days * 1440 + MINUTES - (bars + 1)) / YEAR
    mid = price(c[a:b + 1], float(c[a]), t, iv, d)
    half = mid[0] * spread / 2 * np.array([factor[slot(int(x))] for x in bars])      # dollars: it does not shrink with the price
    ask, bid = mid[0] + half[0], np.maximum(mid - half, 0.0)
    if not math.isfinite(ask) or ask <= 0 or ask * 100 > MAX_COST:
        return None
    fee = 2 * COMMISSION / 100
    best = np.maximum.accumulate(np.r_[ask, bid[1:]])
    hit = np.flatnonzero(bid[1:] <= best[1:] * (1 - STOP))
    j = min(int(hit[0]) + 2, len(bid) - 1) if len(hit) else len(bid) - 1             # sold one minute later
    return {"ret": (bid[-1] - ask - fee) / ask, "stop": (bid[j] - ask - fee) / ask, "stopped": float(len(hit) > 0),
            "cost": ask * 100, "mid": (mid[-1] - mid[0]) / mid[0]}


def iv_for(rows: list[tuple[date, float]], day: date, hv: float, hv_then: float | None) -> float | None:
    """The reading of the last 7 days before the session, else the median reading scaled by realised vol."""
    near = [x for d, x in rows if timedelta(0) < day - d <= timedelta(days=7)]
    if near:
        return near[-1]
    if not rows or not hv_then:
        return None
    return float(np.median([x for _, x in rows])) * math.sqrt(hv / hv_then)


# ── What Vela stored ─────────────────────────────────────────────────────────

def load_iv(engine) -> dict[str, list[tuple[date, float]]]:
    from db.models import IvDaily
    V = IvDaily.__table__.c
    out: dict[str, list] = defaultdict(list)
    with engine.connect() as c:
        for t, d, f, n, x in c.execute(select(V.ticker, V.day, V.iv_front, V.front_dte, V.iv30).order_by(V.ticker, V.day)):
            v = f if f is not None and n is not None and 5 <= n <= 21 else x
            if v is not None and 0.05 < float(v) < 4:
                out[t].append((d, float(v)))
    return dict(out)


def atm_spread(contracts: dict, spot: float) -> float | None:
    """Spread / mid of the calls and puts nearest the money, averaged."""
    got = {}
    for k, s, b, a in zip(*(contracts.get(x) or [] for x in ("strike", "side", "bid", "ask"))):
        if b and a and a >= b > 0:
            gap = abs(k - spot)
            if gap <= 0.03 * spot and (s not in got or gap < got[s][0]):
                got[s] = (gap, (a - b) / ((a + b) / 2))
    return sum(x for _, x in got.values()) / len(got) if got else None


def load_spreads(engine) -> dict[str, float]:
    from db.models import QuantChainSnapshot
    Q = QuantChainSnapshot.__table__.c
    out: dict[str, list[float]] = defaultdict(list)
    with engine.connect() as c:
        for t, spot, doc in c.execution_options(yield_per=500).execute(
                select(Q.ticker, Q.underlying_price, Q.contracts).where(Q.dte.between(5, 16))):
            x = atm_spread(doc or {}, float(spot)) if spot else None
            if x is not None:
                out[t].append(x)
    return {t: float(np.median(v)) for t, v in out.items() if len(v) >= 3}


def load_readings(engine) -> list[dict]:
    """The radar's option readings in the regular session: one dict per side with a two-sided quote."""
    from db.models import RadarOptionHistory
    H = RadarOptionHistory.__table__.c
    out = []
    with engine.connect() as c:
        for t, at, m in c.execution_options(yield_per=500).execute(select(H.ticker, H.as_of, H.metrics).order_by(H.ticker, H.as_of)):
            at = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).astimezone(ET)
            bar = (at.hour * 60 + at.minute) - 570
            if not m or m.get("source") != "marketdata" or not 0 <= bar < MINUTES or not m.get("price") or not m.get("expiry"):
                continue
            for side, d in (("call", 1), ("put", -1)):
                q = ((m.get("sides") or {}).get(side) or {}).get("atm") or {}
                if q.get("mid") and q.get("iv_pct") and q.get("spread_pct") is not None:
                    out.append({"t": t, "at": at, "bar": bar, "d": d, "exp": date.fromisoformat(str(m["expiry"])[:10]),
                                "k": float(q["strike"]), "mid": float(q["mid"]), "iv": float(q["iv_pct"]) / 100,
                                "sp": float(q["spread_pct"]) / 100, "spot": float(m["price"])})
    return out


def time_factor(readings: list[dict]) -> tuple[tuple[float, float, float], list[int]]:
    """How much wider spreads are before 10:30 and until 15:00 than after, never below 1; 1.5 / 1 / 1 without data."""
    by: dict[int, list[float]] = defaultdict(list)
    for r in readings:
        by[slot(r["bar"])].append(r["sp"])
    n = [len(by[i]) for i in range(3)]
    if min(n) < 200:
        return (1.5, 1.0, 1.0), n
    base = float(np.median(by[2])) or 1.0
    return tuple(max(1.0, float(np.median(by[i])) / base) for i in range(3)), n


def pricing_check(readings: list[dict]) -> dict[str, Any]:
    """Real against modelled change of the same contract's middle price over 20-40 minutes, first IV kept."""
    by: dict[tuple, list[dict]] = defaultdict(list)
    for r in readings:
        by[(r["t"], r["at"].date(), r["d"], r["exp"], r["k"])].append(r)
    real, model, early = [], [], []
    for rows in by.values():
        i = 0
        while i < len(rows):                                            # pairs do not overlap
            j = next((j for j in range(i + 1, len(rows)) if 20 <= rows[j]["bar"] - rows[i]["bar"] <= 40), None)
            if j is None:
                i += 1
                continue
            x, y = rows[i], rows[j]
            t = [((x["exp"] - x["at"].date()).days * 1440 + MINUTES - r["bar"]) / YEAR for r in (x, y)]
            if t[1] > 0:
                p = price(np.array([x["spot"], y["spot"]]), x["k"], np.array(t), x["iv"], x["d"])
                real.append(y["mid"] / x["mid"] - 1)
                model.append((p[1] - p[0]) / x["mid"])
                early.append(x["bar"] < 60)
            i = j
    if len(real) < 50:
        return {"n": len(real)}
    r, m, e = np.array(real), np.array(model), np.array(early)
    err = r - m
    return {"n": len(r), "corr": float(np.corrcoef(r, m)[0, 1]), "bias": float(np.median(err)), "mean": float(err.mean()),
            "abs": float(np.median(np.abs(err))), "early": float(np.median(err[e])) if e.sum() >= 30 else None}


# ── The study ────────────────────────────────────────────────────────────────

def find_trades(cache: ps.Cache, sessions: list[str], daily: dict, radar: dict[str, list], etf: set[str],
                sink: Callable[[Trade, np.ndarray, float], None]) -> Counter:
    """Walks the sessions in order and hands every trade to `sink` with that day's closes and the realised vol before it."""
    past: dict[int, list[dict[str, float]]] = {5: [], 30: [], 120: [], 330: []}
    info: Counter = Counter()
    for d in sessions:
        if date.fromisoformat(d) in EARLY_CLOSES:
            info["half days left out"] += 1
            continue
        day = grid(ps.load_minutes(cache.minute(d)), ps._session(d).open_epoch)
        cum = np.cumsum(day.v, axis=1)
        found: dict[str, list] = defaultdict(list)
        facts = {}
        for i, sym in enumerate(day.syms):
            f = daily_facts(daily.get(sym), d)
            if f is None or abs(day.o[i, 0] / f[2] - 1) > 0.02:          # a split or a bad bar: the two sources disagree
                info["stock-days without matching daily prices"] += 1
                continue
            facts[sym] = (i, f)
            if sym in etf or len(past[5]) < MIN_SEED:
                continue
            rv = {}
            for n in past:
                hist = [x[sym] for x in past[n] if sym in x]
                rv[n] = cum[i, n - 1] / np.mean(hist) if len(hist) >= MIN_SEED and np.mean(hist) > 0 else None
            for name, (r, *t) in signals(day.o[i], day.h[i], day.l[i], day.c[i], day.v[i], f[0], f[1], rv).items():
                found[name].append((r, sym, *t))
        if len(past[5]) >= MIN_SEED:
            info["sessions"] += 1
            for name, rows in found.items():
                for _, sym, side, a, b in sorted(rows, key=lambda x: (-x[0], x[1]))[:TOP]:
                    i, f = facts[sym]
                    sink(Trade(d, name, sym, side, a, b), day.c[i], f[3])
            for sym, side, a, b in radar.get(d, []):
                if sym in facts:
                    i, f = facts[sym]
                    sink(Trade(d, "radar", sym, side, a, b), day.c[i], f[3])
        for n in past:
            past[n] = [*past[n], {s: float(cum[i, n - 1]) for i, s in enumerate(day.syms)}][-SEED:]
    return info


def measure(cache: ps.Cache, engine) -> dict[str, Any]:
    inv = ps.session_inventory(cache)
    if not inv["minute"]:
        raise SystemExit("day trades: the 1-minute cache is empty")
    daily = ps.load_daily(str(cache.daily_path))
    import csv
    with open(ps.META_CSV, newline="", encoding="utf-8") as fh:
        etf = {r["symbol"] for r in csv.DictReader(fh) if r["is_etf"].strip().lower() == "true"}
    entries = (ps._read_json(cache.offset_result(0)) or {}).get("entries", [])
    radar = radar_trades(entries, {d: ps._session(d).open_epoch for d in inv["minute"]})
    ivs, spreads, readings = load_iv(engine), load_spreads(engine), load_readings(engine)
    factor, n_factor = time_factor(readings)
    hv_then: dict[str, float] = {}
    for t, rows in ivs.items():
        b = daily.get(t)
        if b is not None and len(b.c) > 21:
            r = np.diff(np.log(b.c))
            vals = [np.std(r[max(0, i - 20):i], ddof=1) * math.sqrt(252) for d, _ in rows
                    if (i := int(np.searchsorted(b.day, np.datetime64(d))) - 1) >= 20]
            if vals and np.median(vals) > 0:
                hv_then[t] = float(np.median(vals))
    rows: list[dict] = []
    left: dict[str, Counter] = defaultdict(Counter)

    def sink(t: Trade, c: np.ndarray, hv: float) -> None:
        day, sp = date.fromisoformat(t.day), spreads.get(t.sym)
        iv = iv_for(ivs.get(t.sym, []), day, hv, hv_then.get(t.sym))
        row = {"day": day, "setup": t.setup, "d": t.d, "move": t.d * (c[t.b] / c[t.a] - 1), "mins": t.b - t.a}
        why = "no stored spread or IV" if sp is None or iv is None else "spread above 10%" if sp > MAX_SPREAD else None
        o = None if why else option_trade(c, day, t.d, t.a, t.b, iv, sp, factor)
        if o is None:
            left[t.setup][why or "contract above $1,200"] += 1
            rows.append(row)
            return
        other = option_trade(c, day, -t.d, t.a, t.b, iv, sp, factor)
        lo, hi = (option_trade(c, day, t.d, t.a, t.b, iv * x, sp, factor) for x in (0.8, 1.2))
        rows.append({**row, **o, "other": other["ret"] if other else None, "lo": lo["ret"] if lo else None,
                     "hi": hi["ret"] if hi else None})
    info = find_trades(cache, inv["minute"], daily, radar, etf, sink)
    return {"rows": rows, "left": left, "info": info, "factor": factor, "n_factor": n_factor, "check": pricing_check(readings),
            "spreads": spreads, "span": (inv["minute"][0], inv["minute"][-1]), "ivs": len(ivs)}


def per_day(rows: list[dict], value: Callable[[dict], float | None]) -> dict[date, float]:
    by: dict[date, list[float]] = defaultdict(list)
    for r in rows:
        x = value(r)
        if x is not None:
            by[r["day"]].append(x)
    return {d: float(np.mean(v)) for d, v in sorted(by.items())}


def _p(x: float | None, nd: int = 1) -> str:
    return "n/a" if x is None else f"{100 * float(x):+.{nd}f}%"


def _verdict(name: str, s: dict[date, float]) -> str:
    j = judge(s, BLOCK)
    ci = f" [{_p(j['ci'][0])}, {_p(j['ci'][1])}]" if j["ci"] else ""
    return (f"  {name}: {_p(j['mean'])}{ci} over {j['days']} days; halves {_p(j['first'])} / {_p(j['second'])}"
            f" -> {j['verdict']}{' (strict)' if j['strict'] else ''}")


def _mean(rows: list[dict], k: str) -> float | None:
    v = [r[k] for r in rows if r.get(k) is not None]
    return float(np.mean(v)) if v else None


def format_report(m: dict[str, Any]) -> list[str]:
    f, ck, info = m["factor"], m["check"], m["info"]
    done = [r for r in m["rows"] if "ret" in r]
    sp = [x for x in m["spreads"].values()]
    out = ["Day trades with options (services/daytrade_study.py; read-only, measured, not advice)",
           f"  {info['sessions']} sessions measured, 1-minute bars {m['span'][0]} to {m['span'][1]}; {len(m['rows']):,} signals,"
           f" {len(done):,} with a tradable option",
           f"  spreads of {len(sp)} names, median {_p(float(np.median(sp)) if sp else None)} of the price; before 10:30 x{f[0]:.2f},"
           f" until 15:00 x{f[1]:.2f} (readings {m['n_factor']}); implied vol of {m['ivs']} names",
           "PRICING CHECK against real quotes, same contract 20-40 minutes later: " + (
               f"{ck['n']:,} pairs, correlation {ck['corr']:.2f}; real minus model: median {_p(ck['bias'])}, average {_p(ck['mean'])},"
               f" typical miss {_p(ck['abs'])}, from before 10:30 {_p(ck['early'])}" if "corr" in ck else f"not enough pairs ({ck['n']})"),
           "SETUPS (per trade; the option result is after spread and commission)"]
    for s in SETUPS:
        a, r = [x for x in m["rows"] if x["setup"] == s], [x for x in done if x["setup"] == s]
        if not a:
            out.append(f"  {s}: no signals")
            continue
        move = f"stock {_p(_mean(a, 'move'), 2)} over {np.median([x['mins'] for x in a]):.0f} min, right {_p(np.mean([x['move'] > 0 for x in a]))}"
        if not r:
            out.append(f"  {s}: {len(a)} signals, {move}; no tradable option")
            continue
        out.append(f"  {s}: {len(a)} signals, {move} | {len(r)} option trades, average {_p(_mean(r, 'ret'))}, wins"
                   f" {_p(np.mean([x['ret'] > 0 for x in r]))}, cost ${np.median([x['cost'] for x in r]):,.0f}; before costs"
                   f" {_p(_mean(r, 'mid'))}; opposite side {_p(_mean(r, 'other'))}; IV -20% / +20%: {_p(_mean(r, 'lo'))} / {_p(_mean(r, 'hi'))}")
    out.append("D1 the setup makes money")
    out += [_verdict(s, per_day([r for r in done if r["setup"] == s], lambda r: r["ret"])) for s in SETUPS]
    out += ["D2 a 20% trailing stop minus the setup's own exit",
            _verdict("all setups", per_day(done, lambda r: r["stop"] - r["ret"])),
            f"  with the stop {_p(_mean(done, 'stop'))} a trade, without {_p(_mean(done, 'ret'))}; the stop was hit in"
            f" {_p(_mean(done, 'stopped'))}"]
    out.append("LEFT OUT " + "; ".join(f"{s} {dict(m['left'][s])}" for s in SETUPS if m["left"].get(s)))
    out.append("  " + "; ".join(f"{k}: {v}" for k, v in info.items() if k != "sessions"))
    out.append("Caveats: modelled option prices (IV constant during the trade, estimated before 2026-11-30); one autumn of market;"
               " today's list of stocks; every signal taken at once, while one person can take a few.")
    return out


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit("day trades: stopped at the time limit")


def main(argv: list[str] | None = None, *, url: str | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    p.add_argument("--cache", default=ps.DEFAULT_DIR)
    a = p.parse_args(argv)
    logging.disable(logging.INFO)
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(TIME_LIMIT_S)
    began = datetime.now(timezone.utc)
    engine = sr.make_engine(url)
    try:
        print("\n".join(format_report(measure(ps.Cache(Path(a.cache)), engine))))
    finally:
        engine.dispose()
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)
    print(f"(ran in {(datetime.now(timezone.utc) - began).total_seconds():.0f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
