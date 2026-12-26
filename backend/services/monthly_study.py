"""Which monthly option trades made money, single options or two-contract spreads, and does choosing the name help?
(measured on real past prices; not advice)

    python -m services.monthly_study plan | run [--log] | status | report

Reads the stored daily bars (read-only) and MarketData's end-of-day option history (one quote a session, 16:00 ET). Quotes
are kept as files on the radar backup volume, never in the database; `run` resumes. It spends at most MAX_CREDITS of the
plan's daily credits, leaves the account's last cr.ACCOUNT_RESERVE and never runs in market hours. Rules fixed on 2026-12-26,
before any result was seen:

WHEN      every standard monthly expiry from January 2018 to December 2026 (108 months): bought at the close five weeks before
          it, sold at the close one week before it. Buys pay the ask and sales get the bid on every contract. Fees (the owner's
          broker, set before any result): ORDER_FEE for each order, a spread being one order, plus VALUE_FEE of what every
          contract is worth. One contract a trade. A second figure charges the order fee on each contract of a spread.
NAMES     FUNDS (still listed whatever happened) and, each month, the STOCKS stocks with the highest median dollar volume of
          the 63 sessions before, among the stocks Vela stores today. Those are survivors, which flatters bullish trades.
TRADES    contracts nearest a delta of 0.70 / 0.50 / 0.30 / 0.15 (at most 0.10 away, 0.05 for the last), each with a bid-ask gap of
          at most 15% of its price or $0.10. Returns are on the most the trade can lose.
          call, put: buy the 0.50            deep: buy the 0.70 call
          call_spread, put_spread: buy the 0.50, sell the 0.30        (pays a debit)
          bull_put, bear_call: sell the 0.30, buy the 0.15            (receives a credit)
SIGNALS   from closes up to the session before: up = above the 200-day average and in the month's top third by 12-month return
          without the last month; down = below it and in the bottom third. Price of the option = the 0.50 contracts' implied
          vol over the realised vol of 60 sessions: cheap / rich = the month's lowest / highest third.
TESTS     averaged per month, then over months; block bootstrap (blocks of 3 months):
  M1 each of the seven trades makes money
  M2 a spread beats the single option on the same name (calls, puts)
  M3 calls on up names beat calls on all names; puts on down names beat puts on all names
  M4 buying (call and put) cheap names beats buying all; selling (bull_put and bear_call) rich names beats selling all
  M5 two recipes that fit the owner (at most $1,200 at risk) make money: call_spread on up names priced at or below the
     month's median; bull_put on up names priced above it
  M6 a 20% trailing stop (closing prices) minus none, on call and put; closing credit spreads at half the credit minus not
  YES: 95% interval above zero and both halves of the period positive; NO: the mirror image; else NOT SHOWN; under 60 months
  NOT ENOUGH DATA. Seventeen tests are run, so only a "strict" YES (99.5%) counts as found. A YES of M1 or M5 that is not
  also positive on the funds alone is marked: it may only be the survivors.
GAP       added on 2026-12-26 AFTER the result was seen, to explain it: the same trades when only half, or nothing, of each
          contract's buy/sell gap is paid (fees stay). It has no verdict and cannot turn a failed test into a pass; the
          middle price is a best case, because such orders fill least often when the trade is about to win.
A contract without an ask at the exit counts as its value if exercised. A trade without any row at its exit or the session
before is left out and counted. No results are printed before the download
is complete, and aggregates only: the deploy log is public.
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import signal as _signal
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable

import numpy as np
from sqlalchemy import select

from radar import calendar_nyse as nyse
from radar.marketdata import mask, token
from services import contract_replay as cr
from services import news_event_study as ne
from services import signal_report as sr
from services.contract_audit import trail
from services.daytrade_study import _p

FUNDS = ("SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "XLE", "XLV", "XLI", "XLU", "XLP", "SMH")
STOCKS = 48
FIRST, LAST = (2018, 1), (2026, 12)
RENAMED = {"META": ("FB", date(2022, 6, 9))}        # the option history keeps the ticker of the time
LEGS = {"C70": ("C", 0.70), "C50": ("C", 0.50), "C30": ("C", 0.30), "C15": ("C", 0.15),
        "P50": ("P", 0.50), "P30": ("P", 0.30), "P15": ("P", 0.15)}
TRADES = {"call": ("C50", None), "put": ("P50", None), "deep": ("C70", None), "call_spread": ("C50", "C30"),
          "put_spread": ("P50", "P30"), "bull_put": ("P15", "P30"), "bear_call": ("C15", "C30")}      # (bought, sold)
CREDIT = ("bull_put", "bear_call")
ORDER_FEE, VALUE_FEE = 1.99, 0.0007
MAX_RISK, SMALL_RISK, STOP, BLOCK = 1200, 400, 0.20, 3
MAX_CREDITS, WORKERS = 60_000, 10
TIME_LIMIT_S = 840                 # report only
DEFAULT_DIR = os.path.join(ne.BACKUP_DIR, "monthly-study")


# ── Which names and days (pure) ──────────────────────────────────────────────

@dataclass
class Bars:
    day: list[date]
    close: np.ndarray               # split-adjusted
    total: np.ndarray               # with dividends
    dollars: np.ndarray


def months(days: list[date]) -> list[tuple[date, date, date]]:
    """(entry, exit, expiry) of every monthly expiry; a holiday moves each to the session before."""
    out = []
    y, m = FIRST
    while (y, m) <= LAST:
        third = date(y, m, 1) + timedelta(days=(4 - date(y, m, 1).weekday()) % 7 + 14)
        at = [days[i - 1] if (i := bisect_right(days, third - timedelta(days=n))) else None for n in (35, 7, 0)]
        if None not in at and at[2] >= third - timedelta(days=3):
            out.append(tuple(at))
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
    return out


def facts(b: Bars, entry: date) -> dict[str, float] | None:
    """What was known at the close before the entry."""
    i = bisect_left(b.day, entry)
    if i < 253 or i >= len(b.day) or b.day[i] != entry:
        return None
    r = np.diff(np.log(b.total[i - 61:i]))
    f = {"dollars": float(np.median(b.dollars[i - 63:i])), "mom": float(b.total[i - 22] / b.total[i - 253] - 1),
         "above": float(b.close[i - 1] > b.close[i - 200:i].mean()), "rv": float(np.std(r, ddof=1) * math.sqrt(252))}
    return f if all(math.isfinite(x) for x in f.values()) and f["rv"] > 0 else None


def entries(bars: dict[str, Bars], etf: set[str]) -> list[dict]:
    """The names of every month, with their facts: the funds and the most traded stocks."""
    out = []
    for entry, end, exp in months(bars["SPY"].day):
        got = {t: f for t, b in bars.items() if (f := facts(b, entry))}
        stocks = sorted((t for t in got if t not in etf), key=lambda t: (-got[t]["dollars"], t))[:STOCKS]
        out += [{"t": t, "entry": entry, "exit": end, "exp": exp, "fund": t in FUNDS, **got[t]}
                for t in [*(f for f in FUNDS if f in got), *stocks]]
    return out


def load_bars(engine) -> tuple[dict[str, Bars], set[str]]:
    import csv

    from db.models import QuantDailyBar
    from quant.config import CORE_ETFS
    from radar.tools.phase_study import META_CSV
    B = QuantDailyBar.__table__.c
    with open(META_CSV, newline="", encoding="utf-8") as fh:
        etf = {r["symbol"] for r in csv.DictReader(fh) if r["is_etf"].strip().lower() == "true"} | set(CORE_ETFS) | set(FUNDS)
    out = {}
    with engine.connect() as c:
        for t in c.execute(select(B.ticker).distinct()).scalars().all():
            rows = c.execute(select(B.bar_date, B.close, B.adj_close, B.volume).where(B.ticker == t).order_by(B.bar_date)).all()
            rows = [r for r in rows if r[1] and r[1] > 0]
            if len(rows) > 253:
                close = np.array([r[1] for r in rows], float)
                out[t] = Bars([r[0] for r in rows], close, np.array([r[2] or r[1] for r in rows], float),
                              close * np.array([r[3] or 0 for r in rows], float))
    if "SPY" not in out:
        raise ne.Stop("no stored daily bars for SPY")
    return out, etf


# ── Download ─────────────────────────────────────────────────────────────────

def chain_key(e: dict) -> str:
    return f"{e['t']}|{e['entry']}"


def chain_jobs(ents: list[dict]) -> dict[str, tuple[str, dict]]:
    out = {}
    for e in ents:
        old = RENAMED.get(e["t"])
        t = old[0] if old and e["entry"] < old[1] else e["t"]
        out[chain_key(e)] = (f"chain/{t}/", {"date": e["entry"].isoformat(), "expiration": e["exp"].isoformat(),
                                            "columns": "optionSymbol,side,strike,bid,ask,delta,iv"})
    return out


def parse_chain(body: dict) -> dict[str, dict] | None:
    """{leg: contract}: the usable contract nearest each delta."""
    n = len(body.get("optionSymbol") or [])
    best: dict[str, tuple[float, dict]] = {}
    for s, side, k, bid, ask, d, iv in zip(*(cr._col(body, c, n) for c in ("optionSymbol", "side", "strike", "bid", "ask", "delta", "iv"))):
        if not s or not k or not bid or not ask or d is None or ask < bid or ask - bid > max(0.10, 0.15 * (ask + bid) / 2) + 1e-9:
            continue
        for leg, (x, want) in LEGS.items():
            off = abs(abs(d) - want)
            if side == ("call" if x == "C" else "put") and off <= (0.05 if want == 0.15 else 0.10) and (leg not in best or off < best[leg][0]):
                best[leg] = (off, {"sym": s, "s": x, "k": float(k), "bid": float(bid), "ask": float(ask), "iv": iv})
    return {leg: c for leg, (_, c) in best.items()} or None


def parse_series(body: dict) -> list[list]:
    """[days as ordinals, bids, asks, stock prices]; no bid / no ask = 0."""
    n = len(body.get("updated") or [])
    rows = [(datetime.fromtimestamp(u, nyse.ET).date().toordinal(), b or 0.0, a or 0.0, p)
            for u, b, a, p in zip(*(cr._col(body, c, n) for c in ("updated", "bid", "ask", "underlyingPrice"))) if u]
    return [list(x) for x in zip(*sorted(rows, key=lambda x: x[0]))]


def series_jobs(ents: list[dict], chains: dict[str, Any]) -> dict[str, tuple[str, dict]]:
    return {c["sym"]: (f"quotes/{c['sym']}/", {"from": e["entry"].isoformat(), "to": (e["exit"] + timedelta(days=1)).isoformat(),
                                               "columns": "updated,bid,ask,underlyingPrice"})
            for e in ents for c in (chains.get(chain_key(e)) or {}).values()}


def plan(url: str | None) -> list[dict]:
    engine = sr.make_engine(url)
    try:
        bars, etf = load_bars(engine)
    finally:
        engine.dispose()
    return entries(bars, etf)


def stage_run(store: cr.Store, url: str | None, fetch: Callable | None = None, **kw: Any) -> None:
    ents = plan(url)
    dl = cr.Downloader(store, token(), fetch, max_credits=MAX_CREDITS, workers=WORKERS, **kw)
    try:
        dl.run("chains", chain_jobs(ents), parse_chain)
        dl.run("series", series_jobs(ents, store.read("chains")), parse_series)
    finally:
        dl.save()


def progress(ents: list[dict], chains: dict, series: dict) -> tuple[bool, str]:
    cj = chain_jobs(ents)
    left = sum(k not in chains for k in cj)
    line = f"  chains {len(cj) - left:,}/{len(cj):,} ({sum(1 for k in cj if chains.get(k) is None and k in chains):,} without data)"
    if left > 0.02 * len(cj):
        return False, line + "; contract histories come after the chains"
    sj = series_jobs(ents, chains)
    left = sum(k not in series for k in sj)
    return bool(sj) and left <= 0.02 * len(sj), f"{line}, contract histories {len(sj) - left:,}/{len(sj):,}"


# ── One trade (pure) ─────────────────────────────────────────────────────────

def toward_mid(bid: float, ask: float, gap: float) -> tuple[float, float]:
    """The bid and ask when only the share `gap` of the distance to the middle is paid."""
    mid = (bid + ask) / 2
    return mid - gap * (mid - bid), mid + gap * (ask - mid)


def quotes(series: dict, c: dict, gap: float = 1.0) -> dict[int, tuple[float, float]]:
    """{session: (bid, ask)}. Without an ask (mostly worthless contracts) both are the value if exercised: leaving such
    trades out would drop the buyers' losers and the sellers' winners."""
    out = {}
    for d, bid, ask, spot in zip(*(series.get(c["sym"]) or [])):
        if ask:
            out[d] = (bid, ask) if gap == 1 else toward_mid(bid, ask, gap)
        elif spot:
            v = max(0.0, spot - c["k"] if c["s"] == "C" else c["k"] - spot)
            out[d] = (v, v)
    return out


def trade(name: str, legs: dict[str, dict], series: dict, entry: date, end: date, before: date,
          gap: float = 1.0) -> dict | str:
    """Return on the most that can be lost, held to `end` and with the early exit, or why it is left out."""
    long, short = (legs.get(x) if x else None for x in TRADES[name])
    if long is None or (TRADES[name][1] and short is None):
        return "no usable contract"
    if gap != 1:
        long, short = ({**c, **dict(zip(("bid", "ask"), toward_mid(c["bid"], c["ask"], gap)))} if c else None for c in (long, short))
    width = abs(long["k"] - short["k"]) if short else None
    paid = long["ask"] - (short["bid"] if short else 0.0)               # negative: a credit
    if short and (width == 0 or (paid <= 0) != (name in CREDIT)):
        return "no usable contract"
    risk = paid + (width if name in CREDIT else 0.0)
    if risk <= 0:
        return "no usable contract"
    ql, qs = quotes(series, long, gap), quotes(series, short, gap) if short else None

    def value(d: int) -> tuple[float, float] | None:
        """(what closing brings at session d, the fee on it); a spread is never worth less than nothing or more than its width."""
        if d not in ql or (qs is not None and d not in qs):
            return None
        fee = ORDER_FEE / 100 + VALUE_FEE * (ql[d][0] + (qs[d][1] if qs is not None else 0.0))
        v = ql[d][0] - (qs[d][1] if qs is not None else 0.0)
        if short is not None:
            v = min(max(v, -width), 0.0) if name in CREDIT else min(max(v, 0.0), width)
        return v, fee
    last = next((v for d in (end, before) if (v := value(d.toordinal())) is not None), None)
    if last is None:
        return "no quote at the exit"
    path = [v for d in sorted(ql) if entry.toordinal() < d <= end.toordinal() and (v := value(d)) is not None]
    if name in CREDIT:
        early = next((v for v in path if v[0] >= paid / 2), last)       # half of the credit is kept
    else:
        out, hit = trail([v for v, _ in path], paid, STOP) if path else (0.0, False)
        early = next(v for v in path if v[0] == out) if hit else last
    start = ORDER_FEE / 100 + VALUE_FEE * (long["ask"] + (short["bid"] if short else 0.0))
    ret = (last[0] - last[1] - paid - start) / risk
    return {"ret": ret, "early": (early[0] - early[1] - paid - start) / risk, "risk": 100 * risk,
            "per_leg": ret - (2 * ORDER_FEE / 100 / risk if short else 0.0)}


def thirds(rows: list[dict], key: str) -> tuple[float, float, float]:
    """(lower third, median, upper third) of a month's values."""
    return tuple(float(x) for x in np.percentile([r[key] for r in rows], [100 / 3, 50, 200 / 3]))


def measure(ents: list[dict], chains: dict, series: dict, sessions: list[date]) -> dict[str, Any]:
    rows: list[dict] = []
    left: dict[str, Counter] = {k: Counter() for k in TRADES}
    by: dict[date, list[dict]] = defaultdict(list)
    for e in ents:
        legs = chains.get(chain_key(e)) or {}
        ivs = [legs[x]["iv"] for x in ("C50", "P50") if x in legs and legs[x]["iv"]]
        x = {**e, "price": float(np.mean(ivs)) / e["rv"] if ivs else None}
        before = sessions[bisect_left(sessions, e["exit"]) - 1]
        for name in TRADES:
            t = trade(name, legs, series, e["entry"], e["exit"], before)
            if isinstance(t, str):
                left[name][t] += 1
            else:
                for key, gap in (("half", 0.5), ("mid", 0.0)):
                    g = trade(name, legs, series, e["entry"], e["exit"], before, gap)
                    t[key] = g["ret"] if isinstance(g, dict) else None
                x[name] = t
        x["gaps"] = {k: 2 * (c["ask"] - c["bid"]) / (c["ask"] + c["bid"]) for k, c in legs.items()}
        by[e["entry"]].append(x)
    for month in by.values():
        lo, _, hi = thirds(month, "mom")
        priced = [r for r in month if r["price"] is not None]
        cheap, mid, rich = thirds(priced, "price") if priced else (0.0, 0.0, 0.0)
        for r in month:
            p = r["price"]
            r["up"], r["down"] = bool(r["above"]) and r["mom"] >= hi, not r["above"] and r["mom"] <= lo
            r["cheap"], r["rich"] = p is not None and p <= cheap, p is not None and p >= rich
            r["fair"] = None if p is None else p <= mid
            rows.append(r)
    return {"rows": rows, "left": left}


def _mean(v: list[float]) -> float | None:
    return float(np.mean(v)) if v else None


def series_of(rows: list[dict], value: Callable[[dict], float | None], group: Callable[[dict], bool] | None = None) -> dict[date, float]:
    """Per month: the average value, or the group's average minus everybody's."""
    by: dict[date, list[tuple[float, bool]]] = defaultdict(list)
    for r in rows:
        v = value(r)
        if v is not None:
            by[r["entry"]].append((v, group(r) if group else True))
    out = {}
    for d, x in sorted(by.items()):
        g = [v for v, k in x if k]
        if g:
            out[d] = float(np.mean(g)) - (float(np.mean([v for v, _ in x])) if group else 0.0)
    return out


def _get(name: str, k: str = "ret") -> Callable[[dict], float | None]:
    return lambda r: r[name][k] if name in r else None


def _both(a: str, b: str) -> Callable[[dict], float | None]:
    return lambda r: (r[a]["ret"] + r[b]["ret"]) / 2 if a in r and b in r else None


def _minus(a: str, b: str) -> Callable[[dict], float | None]:
    return lambda r: r[a]["ret"] - r[b]["ret"] if a in r and b in r else None


def _early(names: tuple[str, ...]) -> Callable[[dict], float | None]:
    return lambda r: _mean([r[n]["early"] - r[n]["ret"] for n in names if n in r])


def recipe(name: str, fair: bool, k: str = "ret") -> Callable[[dict], float | None]:
    return lambda r: r[name][k] if name in r and r["up"] and r["fair"] is fair and r[name]["risk"] <= MAX_RISK else None


def tests(rows: list[dict]) -> list[tuple[str, dict, dict | None]]:
    """(name, months, the same on the funds alone where a YES needs it)."""
    funds = [r for r in rows if r["fund"]]
    out = [(f"M1 {n} makes money", series_of(rows, _get(n)), series_of(funds, _get(n))) for n in TRADES]
    out += [(f"M2 {a} minus {b}", series_of(rows, _minus(a, b)), None) for a, b in (("call_spread", "call"), ("put_spread", "put"))]
    out += [("M3 call on up names minus all", series_of(rows, _get("call"), lambda r: r["up"]), None),
            ("M3 put on down names minus all", series_of(rows, _get("put"), lambda r: r["down"]), None),
            ("M4 buying cheap names minus all", series_of(rows, _both("call", "put"), lambda r: r["cheap"]), None),
            ("M4 selling rich names minus all", series_of(rows, _both(*CREDIT), lambda r: r["rich"]), None)]
    out += [(f"M5 {n} on up names, option {w}", series_of(rows, recipe(n, f)), series_of(funds, recipe(n, f)))
            for n, w, f in (("call_spread", "not pricey", True), ("bull_put", "pricey", False))]
    out += [("M6 20% trailing stop minus none (call, put)", series_of(rows, _early(("call", "put"))), None),
            ("M6 closing at half the credit minus not", series_of(rows, _early(CREDIT)), None)]
    return out


def gap_lines(rows: list[dict]) -> list[str]:
    """What the buy/sell gap costs. Explains the result; no verdicts."""
    funds = [r for r in rows if r["fund"]]

    def line(name: str, value: Callable[[str], Callable[[dict], float | None]]) -> str:
        full, half, mid = (series_of(rows, value(k)) for k in ("ret", "half", "mid"))
        ci = cr.judge(mid, BLOCK)["ci"]
        return (f"  {name}: whole gap {_p(_mean(list(full.values())))}, half {_p(_mean(list(half.values())))}, none"
                f" {_p(_mean(list(mid.values())))}" + (f" [{_p(ci[0])}, {_p(ci[1])}]" if ci else "")
                + "; funds " + " / ".join(_p(_mean(list(series_of(funds, value(k)).values()))) for k in ("ret", "half", "mid")))
    out = ["GAP  (per month, after fees; added after the result was seen: it explains the loss and passes nothing)",
           "  median gap at the purchase, share of the price: " + ", ".join(
               f"{k} {100 * float(np.median(v)):.1f}%" for k in LEGS if (v := [r["gaps"][k] for r in rows if k in r.get("gaps", {})]))]
    out += [line(n, lambda k, n=n: _get(n, k)) for n in TRADES]
    out += [line(f"recipe {n}", lambda k, n=n, f=f: recipe(n, f, k)) for n, f in (("call_spread", True), ("bull_put", False))]
    return out


# ── Report ───────────────────────────────────────────────────────────────────

def format_report(m: dict[str, Any]) -> list[str]:
    rows = m["rows"]
    days = sorted({r["entry"] for r in rows})
    recent = set(days[-12:])
    out = ["Monthly option trades (services/monthly_study.py; measured on real end-of-day quotes, not advice)",
           f"  {len(days)} months, entries {days[0]} to {days[-1]}; {len(rows):,} name-months, {sum(r['fund'] for r in rows):,} of them funds",
           "TRADES  (bought at the ask, sold at the bid, after fees; return on the most it can lose)"]
    for n in TRADES:
        x = [r[n] for r in rows if n in r]
        if not x:
            out.append(f"  {n}: no trades")
            continue
        ret, by = [t["ret"] for t in x], list(series_of(rows, _get(n)).values())
        now = [r[n]["risk"] for r in rows if n in r and r["entry"] in recent]
        out.append(f"  {n}: {len(x):,} trades, average {_p(_mean(ret))}, median {_p(float(np.median(ret)))}, wins {np.mean([v > 0 for v in ret]):.0%};"
                   f" good months {np.mean([v > 0 for v in by]):.0%}, worst month {_p(min(by))}; funds only"
                   f" {_p(_mean([r[n]['ret'] for r in rows if n in r and r['fund']]))}; at risk in the last 12 months: median"
                   f" ${np.median(now) if now else 0:,.0f}, {np.mean([v <= MAX_RISK for v in now]) if now else 0:.0%} within ${MAX_RISK:,},"
                   f" {np.mean([v <= SMALL_RISK for v in now]) if now else 0:.0%} within ${SMALL_RISK:,}"
                   + (f"; order fee on each contract {_p(_mean([t['per_leg'] for t in x]))}" if TRADES[n][1] else ""))
    out.append("TESTS")
    for name, s, f in tests(rows):
        j = cr.judge(s, BLOCK)
        ci = f" [{_p(j['ci'][0])}, {_p(j['ci'][1])}]" if j["ci"] else ""
        end = f"{j['verdict']}{' (strict)' if j['strict'] else ''}"
        funds = _mean(list(f.values())) if f is not None else None
        if j["verdict"] == "YES" and f is not None and not (funds or 0) > 0:
            end += ", but not on the funds alone"
        out.append(f"  {name}: {_p(j['mean'])}{ci} over {j['days']} months; halves {_p(j['first'])} / {_p(j['second'])}"
                   + (f"; funds {_p(funds)}" if f is not None else "") + f" -> {end}")
    out += gap_lines(rows)
    out.append("LEFT OUT " + "; ".join(f"{n} {dict(c)}" for n, c in m["left"].items()))
    out.append("Caveats: one quote a session; stocks are today's survivors; mostly a rising market; early assignment and dividends"
               " are not modelled; contracts re-numbered by a split are left out.")
    return out


def status_lines(store: cr.Store) -> list[str]:
    st = store.state()
    status = st.get("status", "never started")
    if status == "running" and not store.locked_by_other():
        status = "interrupted: start again to resume"
    u = st.get("credits") or {}
    return [f"monthly study: {status}" + (f"; {st['message']}" if st.get("message") else ""),
            f"  {u.get('requests', 0):,} requests, {u.get('credits', 0):,} credits of at most {MAX_CREDITS:,}"]


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"monthly study: stopped at the {TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None, fetch: Callable | None = None, **kw: Any) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.monthly_study", description=(__doc__ or "").splitlines()[0])
    ap.add_argument("stage", choices=["plan", "run", "status", "report"])
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--log", action="store_true", help="run: write output to log.txt (detached)")
    a = ap.parse_args(argv)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    store = cr.Store(a.dir)
    try:
        if a.stage == "status":
            print("\n".join(status_lines(store)))
        elif a.stage == "plan":
            if store.locked_by_other():
                raise ne.Stop("already running (monthly-study-report shows its progress)")
            if fetch is None and not token():
                raise ne.Stop("MARKETDATA_TOKEN is not set in this container")
            ents = plan(url)
            print(f"monthly study: {len(ents):,} name-months over {len({e['entry'] for e in ents})} months; at most "
                  f"{len(ents) * (1 + len(LEGS)):,} requests, usually 1 credit each; hard limit {MAX_CREDITS:,} credits")
        elif a.stage == "report":
            if hasattr(_signal, "SIGALRM"):
                _signal.signal(_signal.SIGALRM, _on_alarm)
                _signal.alarm(TIME_LIMIT_S)
            engine = sr.make_engine(url)
            try:
                bars, etf = load_bars(engine)
            finally:
                engine.dispose()
            ents, chains, series = entries(bars, etf), store.read("chains"), store.read("series")
            done, line = progress(ents, chains, series)
            print("\n".join(status_lines(store) + [line]))
            if not done or store.locked_by_other():
                print("  no results before the download is complete")
            else:
                print("\n".join(format_report(measure(ents, chains, series, bars["SPY"].day))), flush=True)
        else:
            store.init()
            if a.log:
                sys.stdout = sys.stderr = open(store.log_path, "a", buffering=1, encoding="utf-8")
            ne._be_nice()
            with store.lock():
                store.set_state(status="running", message="")
                try:
                    stage_run(store, url, fetch, **kw)
                    store.set_state(status="finished", message="")
                except ne.Stop as e:
                    store.set_state(status="stopped", message=str(e))
                    raise
                except Exception as e:  # noqa: BLE001
                    store.set_state(status="failed", message=mask(ne.mask(f"{type(e).__name__}: {e}")))
                    raise
        return 0
    except ne.Stop as e:
        print(f"monthly study: {e}", flush=True)
        return 3
    except Exception as e:  # noqa: BLE001 - one masked line for the public log
        print(f"monthly study failed: {type(e).__name__}: {mask(ne.mask(e))}", flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
