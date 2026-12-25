"""Does buying options that the Volatility page calls "cheap" make money? (read-only; measured, not advice)

    python -m quant.cheap_test

"Cheap" = implied vol / forecast vol in the lowest fifth of its reference (quant/reading.py). The page only claims that
such options cost less than usual for the expected swing; this measures what buying them did. The trade is an
at-the-money straddle (a call and a put on the same strike), because the reading says how much, never which way.

Fixed on 2026-12-25 before any result was seen. No look-ahead: the reading is known after the close of day t, the trade
is opened on session t+1.

A. MODEL PRICES, long history (`iv_daily`). Forecasts rebuilt walk-forward (only data known then), readings by the live
   rule (own history of 60+, else that day's cross-section; earnings inside the horizon and pinned prices left out).
   Premium of a 30-day at-the-money straddle at the 30-day implied vol of t+1; held to expiry 21 sessions later, worth
   the absolute move. Cost: the median half spread measured in B on each entry, else DEFAULT_COST.
B. REAL QUOTES (`quant_chain_snapshots`, 15:40 ET) with the readings the page really showed. Buy at the ask on t+1 the
   expiry nearest 30 days (20-45) and the strike nearest the forward; sell the same contracts at the bid HOLD_B sessions
   later. A contract no longer quoted counts at its intrinsic value (a big move leaves the stored strike band, so
   dropping it would hide winners).

For each part:
  T1 MAKES MONEY: average return on premium after costs of the cheap straddles, day by day; the 95% interval (moving-block
     bootstrap over days, block = holding period) is above zero and both halves are positive.
  T2 CHEAP BEATS THE REST: the same for cheap minus the other comparable names of the same day.
Fewer days than MIN_DAYS_A / MIN_DAYS_B: NOT ENOUGH DATA, whatever the averages say. Everything else is context.
Prints aggregates only: the deploy log is public.
"""
from __future__ import annotations

import argparse
import math
import signal as _signal
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from typing import Any

import numpy as np
from sqlalchemy import select

from services import signal_report as sr

from . import reading
from .config import EVAL, HAR, IV, READING, TRADING_DAYS
from .evaluate import panel_from_rows, walk_forward

HOLD_A = 21
HOLD_B = 10
DTE_B = (20, 45)
DEFAULT_COST = 0.05              # half spread / mid when B has no entries
MIN_DAYS_A, MIN_DAYS_B = 120, 60  # about six holding periods that do not overlap
PIN_BAND, PIN_DAYS = 0.03, 21    # closes within +-3% for 21 sessions: pinned (config.ESTIMATOR["shell"])
GROUPS = (reading.CHEAP, reading.FAIR, reading.RICH)
TIME_LIMIT_S = 900


def straddle_premium(iv: float, days: float) -> float:
    """At-the-money-forward straddle as a share of the price: 2 x (2 N(sd / 2) - 1)."""
    return 2 * math.erf(iv * math.sqrt(days / 365) / 2 / math.sqrt(2))


# ── A: model prices ──────────────────────────────────────────────────────────

def pinned(closes: np.ndarray, i: int) -> bool:
    w = closes[max(0, i - PIN_DAYS + 1):i + 1]
    w = w[np.isfinite(w)]
    return len(w) >= PIN_DAYS and w.max() / w.min() <= (1 + PIN_BAND) / (1 - PIN_BAND)


def readings_a(fc: dict[tuple[str, date], float], iv: dict[tuple[str, date], float],
               earnings: dict[str, list[tuple[date, str | None]]], closes: dict[str, tuple[dict, np.ndarray]]
               ) -> tuple[dict[tuple[str, date], str], Counter]:
    """The live reading rule replayed day by day; the own reference holds earlier comparable ratios only."""
    from .forecast import earnings_in_window, horizon_end
    by_day: dict[date, dict[str, float]] = defaultdict(dict)
    for key, f in fc.items():
        if key in iv and f > 0:
            by_day[key[1]][key[0]] = iv[key] / f
    own: dict[str, list[tuple[date, float]]] = defaultdict(list)
    out, why = {}, Counter()
    for d in sorted(by_day):
        end = horizon_end(d, int(HAR["horizon"]), int(IV["target_days"]))
        ok = {}
        for t, ratio in by_day[d].items():
            pos, px = closes[t]
            if earnings_in_window(d, end, earnings.get(t, [])):
                why["earnings"] += 1
            elif pinned(px, pos[d]):
                why["pinned"] += 1
            else:
                ok[t] = ratio
        for t, ratio in ok.items():
            ref = [r for x, r in own[t] if (d - x).days <= int(READING["own_window_days"])]
            rd, basis, _ = reading.classify(ratio, own_ref=ref, xs_ref=list(ok.values()), earnings_in_horizon=False)
            why[basis] += 1
            if rd in GROUPS:
                out[(t, d)] = rd
        for t, ratio in ok.items():
            own[t].append((d, ratio))
    return out, why


def trades_a(reads: dict[tuple[str, date], str], iv: dict[tuple[str, date], float],
             closes: dict[str, tuple[dict, np.ndarray]], cal: list[date], cost: float) -> list[dict]:
    at = {d: i for i, d in enumerate(cal)}
    out = []
    for (t, d), rd in reads.items():
        i = at.get(d)
        if i is None or i + 1 + HOLD_A >= len(cal):
            continue
        d1, d2 = cal[i + 1], cal[i + 1 + HOLD_A]
        pos, px = closes[t]
        if (t, d1) not in iv or d1 not in pos or d2 not in pos:
            continue
        p1, p2 = px[pos[d1]], px[pos[d2]]
        if not (math.isfinite(p1) and math.isfinite(p2) and p1 > 0):
            continue
        prem = straddle_premium(iv[(t, d1)], int(IV["target_days"]))
        move = p2 / p1 - 1
        out.append({"day": d1, "ticker": t, "reading": rd, "ret": abs(move) / (prem * (1 + cost)) - 1,
                    "gross": abs(move) / prem - 1, "call": None, "put": None})
    return out


# ── B: real quotes ───────────────────────────────────────────────────────────

def _quotes(contracts: dict) -> dict[tuple[float, str], tuple[float | None, float | None]]:
    return {(float(k), s): (b, a) for k, s, b, a in
            zip(contracts["strike"], contracts["side"], contracts["bid"], contracts["ask"])}


def pick_entry(contracts: dict, center: float) -> dict | None:
    """The strike nearest `center` with two-sided quotes on both the call and the put."""
    q = _quotes(contracts)
    for k in sorted({k for k, _ in q}, key=lambda k: abs(k - center))[:3]:
        c, p = q.get((k, "C")), q.get((k, "P"))
        if c and p and all(x and x > 0 for x in (*c, *p)) and abs(k / center - 1) <= 0.05:
            mid = (sum(c) + sum(p)) / 2
            return {"strike": k, "call_ask": c[1], "put_ask": p[1], "half_spread": (c[1] + p[1]) / mid - 1}
    return None


def exit_value(contracts: dict, strike: float, side: str, spot: float) -> tuple[float, bool]:
    """(what the contract sells for, whether it was quoted); unquoted: intrinsic value."""
    q = _quotes(contracts).get((strike, side))
    if q is not None and q[0] is not None:
        return float(q[0]), True
    return max(0.0, spot - strike if side == "C" else strike - spot), False


def trades_b(engine, reads: dict[tuple[str, date], str], cal: list[date]) -> tuple[list[dict], Counter]:
    from db.models import QuantChainSnapshot
    S = QuantChainSnapshot.__table__.c
    at = {d: i for i, d in enumerate(cal)}
    signal_for = {}                                    # entry (ticker, session) -> reading of the session before
    for (t, d), rd in reads.items():
        if d in at and at[d] + 1 < len(cal):
            signal_for[(t, cal[at[d] + 1])] = rd
    entries: dict[tuple[str, date], dict] = {}
    n: Counter = Counter()
    if not signal_for:
        return [], n
    cols = (S.ticker, S.snapshot_date, S.expiry, S.dte, S.underlying_price, S.forward, S.contracts)
    first = min(d for _, d in signal_for)
    with engine.connect() as conn:
        def stream(q):
            return conn.execution_options(stream_results=True, yield_per=200).execute(q)
        for t, d, exp, dte, spot, fwd, contracts in stream(
                select(*cols).where(S.snapshot_date >= first, S.dte.between(*DTE_B))):
            if (t, d) not in signal_for or not spot:
                continue
            best = entries.get((t, d))
            if best and abs(best["dte"] - 30) <= abs(dte - 30):
                continue
            e = pick_entry(contracts, float(fwd or spot))
            if e:
                entries[(t, d)] = {**e, "expiry": exp, "dte": dte, "spot": float(spot)}
        n["entries"] = len(entries)
        exits: dict[tuple[str, date, date], list[tuple[str, date]]] = defaultdict(list)
        for (t, d), e in entries.items():
            if at[d] + HOLD_B < len(cal):
                exits[(t, cal[at[d] + HOLD_B], e["expiry"])].append((t, d))
            else:
                n["still open"] += 1
        out = []
        if exits:
            days = sorted({d for _, d, _ in exits})
            for t, d, exp, _, spot, _, contracts in stream(
                    select(*cols).where(S.snapshot_date >= days[0], S.snapshot_date <= days[-1],
                                        S.expiry.in_(sorted({e for _, _, e in exits})))):
                for key in exits.pop((t, d, exp), []):
                    e = entries[key]
                    if not spot or not 0.2 < float(spot) / e["spot"] < 5:      # a split: the strike means nothing now
                        n["split or no price"] += 1
                        continue
                    c, qc = exit_value(contracts, e["strike"], "C", float(spot))
                    p, qp = exit_value(contracts, e["strike"], "P", float(spot))
                    n["unquoted at exit"] += not (qc and qp)
                    out.append({"day": key[1], "ticker": t, "reading": signal_for[key],
                                "ret": (c + p) / (e["call_ask"] + e["put_ask"]) - 1, "gross": None,
                                "call": c / e["call_ask"] - 1, "put": p / e["put_ask"] - 1})
        n["no exit snapshot"] = sum(len(v) for v in exits.values())
    n["half_spread_bp"] = int(1e4 * float(np.median([e["half_spread"] for e in entries.values()]))) if entries else 0
    return out, n


# ── Statistics ───────────────────────────────────────────────────────────────

def series(trades: list[dict], against_rest: bool = False) -> dict[date, float]:
    by: dict[date, tuple[list[float], list[float]]] = defaultdict(lambda: ([], []))
    for x in trades:
        by[x["day"]][0 if x["reading"] == reading.CHEAP else 1].append(x["ret"])
    if against_rest:
        return {d: float(np.mean(a) - np.mean(b)) for d, (a, b) in sorted(by.items()) if a and b}
    return {d: float(np.mean(a)) for d, (a, _) in sorted(by.items()) if a}


def judge(s: dict[date, float], block: int, min_days: int) -> dict[str, Any]:
    v = list(s.values())
    h = len(v) // 2
    out = {"days": len(v), "mean": float(np.mean(v)) if v else None, "ci": sr.block_bootstrap_ci(v, block),
           "first": float(np.mean(v[:h])) if h else None, "second": float(np.mean(v[h:])) if v else None}
    out["verdict"] = ("NOT ENOUGH DATA" if len(v) < min_days else
                      "YES" if out["ci"][0] > 0 and out["first"] > 0 and out["second"] > 0 else "NOT SHOWN")
    return out


def group_stats(trades: list[dict], group: str) -> dict[str, Any]:
    v = np.array([x["ret"] for x in trades if x["reading"] == group], float)
    if not len(v):
        return {"n": 0}
    out = {"n": len(v), "mean": float(v.mean()), "median": float(np.median(v)), "win": float((v > 0).mean()),
           "trimmed": float(np.sort(v)[:max(1, int(len(v) * 0.99))].mean())}      # without the best 1% of trades
    for side in ("gross", "call", "put"):
        w = [x[side] for x in trades if x["reading"] == group and x[side] is not None]
        out[side] = float(np.mean(w)) if w else None
    return out


def summarise(trades: list[dict], block: int, min_days: int) -> dict[str, Any]:
    return {"n": len(trades), "days": len({x["day"] for x in trades}),
            "first": min((x["day"] for x in trades), default=None), "last": max((x["day"] for x in trades), default=None),
            "groups": {g: group_stats(trades, g) for g in GROUPS},
            "T1": judge(series(trades), block, min_days), "T2": judge(series(trades, True), block, min_days)}


# ── Run ──────────────────────────────────────────────────────────────────────

def run(url: str | None = None) -> dict[str, Any]:
    from db.models import EarningsCalendar, IvDaily, QuantVolForecast
    from .store import QuantStore
    engine = sr.make_engine(url)
    try:
        store = QuantStore(url)
        store.engine.dispose()
        store.engine = engine                          # its loaders on the read-only connection
        V, F, E = IvDaily.__table__.c, QuantVolForecast.__table__.c, EarningsCalendar.__table__.c
        iv, src, live = {}, Counter(), {}
        with engine.connect() as conn:
            for t, d, x, s in conn.execute(select(V.ticker, V.day, V.iv30, V.source).where(V.iv30.is_not(None))):
                iv[(t, d)] = float(x)
                src[s] += 1
            for t, d, rd in conn.execute(select(F.ticker, F.as_of_date, F.reading).order_by(F.updated_at)):
                if rd in GROUPS:
                    live[(t, d)] = rd
            earnings: dict[str, list] = defaultdict(list)
            for t, d, tm in conn.execute(select(E.ticker, E.earnings_date, E.earnings_time)):
                earnings[t].append((d, tm))
        rows = store.load_bars(sorted({t for t, _ in iv} | {t for t, _ in live} | {"SPY"}))
        if "SPY" not in rows:
            raise RuntimeError("no SPY bars: no session calendar")
        cal = [date.fromisoformat(d) for d in rows["SPY"]["date"]]
        b, bn = trades_b(engine, live, cal)
    finally:
        engine.dispose()
    cost = bn["half_spread_bp"] / 1e4 or DEFAULT_COST
    closes = {}
    for t, r in rows.items():
        a, c = np.array(r["adj_close"], float), np.array(r["close"], float)
        closes[t] = ({date.fromisoformat(d): i for i, d in enumerate(r["date"])}, np.where(np.isfinite(a), a, c))
    a, why = [], Counter()
    panel = panel_from_rows(rows)
    if iv and panel:
        master = np.unique(np.concatenate([s.dates for s in panel.values()]))
        start = int(np.searchsorted(master, np.datetime64(min(d for _, d in iv)), side="right")) - 1
        res = walk_forward(panel, HAR, {**EVAL, "min_train_days": max(int(EVAL["min_train_days"]), start)})
        fc = {(str(t), d if isinstance(d, date) else np.datetime64(d, "D").astype(object)): math.sqrt(v * TRADING_DAYS)
              for t, d, v in zip(res["ticker"], res["date"], res["har_pooled"].astype(float))}
        reads, why = readings_a(fc, iv, earnings, closes)
        a = trades_a(reads, iv, closes, cal, cost)
    return {"iv": {"rows": len(iv), "sources": dict(src), "days": len({d for _, d in iv}),
                   "first": min((d for _, d in iv), default=None), "last": max((d for _, d in iv), default=None)},
            "live": {"rows": len(live), "days": len({d for _, d in live}), "counts": dict(Counter(live.values()))},
            "why": dict(why), "cost": cost, "b_counts": dict(bn),
            "A": summarise(a, HOLD_A, MIN_DAYS_A), "B": summarise(b, HOLD_B, MIN_DAYS_B)}


def _p(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:+.1f}%"


def _j(j: dict[str, Any]) -> str:
    ci = f"[{_p(j['ci'][0])}, {_p(j['ci'][1])}]" if j["ci"] else "[n/a]"
    return f"{_p(j['mean'])} {ci} over {j['days']} days; halves {_p(j['first'])} / {_p(j['second'])} -> {j['verdict']}"


def format_report(r: dict[str, Any]) -> list[str]:
    i, lv = r["iv"], r["live"]
    L = ["Cheap options test (quant/cheap_test.py; read-only; measured, not advice)",
         f"  iv_daily: {i['rows']} readings on {i['days']} days, {i['first']} to {i['last']}, sources {i['sources']}",
         f"  readings shown on the page: {lv['rows']} on {lv['days']} days {lv['counts']}",
         f"  half spread used as the cost of A: {_p(r['cost'])} of the premium"]
    titles = {"A": f"A MODEL PRICES, straddle held to expiry ({HOLD_A} sessions); readings {r['why']}",
              "B": f"B REAL QUOTES, bought at the ask, sold at the bid {HOLD_B} sessions later; {r['b_counts']}"}
    for part in ("A", "B"):
        x = r[part]
        L += [titles[part], f"  {x['n']} trades opened on {x['days']} days, {x['first']} to {x['last']}"]
        for g, s in x["groups"].items():
            if s["n"]:
                extra = f", before costs {_p(s['gross'])}" if s["gross"] is not None else \
                    f"; the call alone {_p(s['call'])}, the put alone {_p(s['put'])}"
                L.append(f"  {g:<5} n {s['n']:>6}: average {_p(s['mean'])}, median {_p(s['median'])}, wins {100 * s['win']:.0f}%, "
                         f"average without the best 1% {_p(s['trimmed'])}{extra}")
        L.append(f"  T1 cheap makes money: {_j(x['T1'])}")
        L.append(f"  T2 cheap minus the rest of the day: {_j(x['T2'])}")
    L.append("Caveats: holding periods overlap, so days are far from independent; names listed today only; A uses model prices "
             "at one implied vol (no skew) and earnings dates known to the app only; commissions left out.")
    return L


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"cheap options test: stopped at the {TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None) -> int:
    argparse.ArgumentParser(prog="python -m quant.cheap_test", description=__doc__.splitlines()[0]).parse_args(argv)
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(TIME_LIMIT_S)
    t0 = datetime.now()
    try:
        print("\n".join(format_report(run(url))), flush=True)
        print(f"(ran in {(datetime.now() - t0).seconds} s)", flush=True)
        return 0
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - one masked line for the public log
        print(f"cheap options test failed: {type(exc).__name__}: {sr._mask(str(exc))}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
