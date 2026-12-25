"""Are the option contracts attached to recommendations tradable, fairly priced and worth it? (read-only; not advice)

    python -m services.contract_audit

Step 1 of the options review. Recommendations are scored on the stock only (`recommendation_outcomes`); this audits the
`suggested_options` rows against the real quotes of `quant_chain_snapshots` (15:40 ET). Fixed on 2026-12-25 before any
result was seen:

COVERAGE  share of BUY / SELL recommendations with a contract, per month. For those without one, the engine's filters
          (services/options_analyzer.select_optimal_contracts) are replayed in order on that day's snapshot: the first
          filter nothing survives is the reason. If a contract survives them all, the engine never looked at it: it reads
          only the next 4 expiries, and the snapshot holds up to 120 days.
TIMING    share of stored contracts picked outside 09:30-16:00 ET (the 16:30 run replaces the day's morning row).
PRICE     the stored premium against the same contract's quote that day; the spread; one contract's cost against BUDGET.
STOP      the owner's rule: a trailing stop STOP below the best value since entry. How much of it the spread alone uses,
          and how far the stock must move for the rest, in ordinary days (one day's standard deviation at the contract's
          IV). The chance of touching it within one day is 2 N(-x), with no drift.
OUTCOME   the first stored contract, bought at the ask on the NEXT session's snapshot, sold at the bid 5 and HOLD sessions
          later, or by the trailing stop, seen only once a day at 15:40 (so a real stop triggers more often than here). A
          contract missing from an expiry that was stored counts at intrinsic value; an expiry not stored that day is a
          missed look, and a trade without a quote within a session of its exit is left out.
  R1 MAKES MONEY: mean return per entry day after the spread, held HOLD sessions: 95% block-bootstrap interval above zero
     and both halves positive.
  R2 DIRECTION HELPS: the same for the return minus that of the opposite side (put for a call) of the same strike and
     expiry, bought the same way.
  R3 THE STOP HELPS: the same for the return with the stop minus the return without it.
  Fewer than MIN_DAYS entry days: NOT ENOUGH DATA, whatever the averages say.
Prints aggregates only: the deploy log is public.
"""
from __future__ import annotations

import argparse
import math
import signal as _signal
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from sqlalchemy import select

from quant.cheap_test import _quotes, exit_value, judge
from services import signal_report as sr
from services.options_analyzer import OptionsAnalyzer

BULL, BEAR = ("BUY", "STRONG_BUY"), ("SELL", "STRONG_SELL")
BUDGET = (500, 1200)             # USD per trade
STOP = 0.20
HOLD, SHORT_HOLD = 10, 5
MIN_DAYS = 60
MAX_PREMIUM, MIN_OI, MAX_ASK_BID = 10, 500, 1.15   # select_optimal_contracts' filters up to 2026-12-25 (then $12 to buy)
GATES = ("no expiry in the window", "no strike near the price", "premium above $10", "open interest below 500",
         "spread too wide", "passed every filter: outside the next 4 expiries")
TIME_LIMIT_S = 600
ET = ZoneInfo("America/New_York")


def dte_window(catalyst: str | None, earnings: date | None, day: date) -> tuple[int, int]:
    if catalyst == "EARNINGS" and earnings is not None and earnings >= day:
        lo = max((earnings - day).days + 14, 1)
        return lo, max((earnings - day).days + 28, lo + 1)
    return OptionsAnalyzer._dte_range(None if catalyst == "EARNINGS" else catalyst, None)


def gate_depth(contracts: dict, side: str, spot: float) -> int:
    """How many of the engine's filters some contract of this in-window expiry survives (1 = the expiry only)."""
    best = 1
    n = len(contracts["strike"])
    last, oi = contracts.get("last") or [None] * n, contracts.get("oi") or [None] * n
    for k, s, bid, ask, lp, o in zip(contracts["strike"], contracts["side"], contracts["bid"], contracts["ask"], last, oi):
        if s != side:
            continue
        off = (k - spot) / spot * (1 if side == "C" else -1)
        if not -0.02 <= off <= 0.03:
            continue
        bid, ask = bid or 0, ask or 0
        premium = lp or ((bid + ask) / 2 if bid and ask else 0)
        depth = 2
        if premium <= MAX_PREMIUM:
            depth = 3
            if (o or 0) >= MIN_OI:
                depth = 5 if not (bid > 0 and ask > 0 and ask / bid > MAX_ASK_BID) else 4
        best = max(best, depth)
    return best


def stop_room(ask: float, bid: float, delta: float, iv: float, spot: float, stop: float = STOP) -> dict[str, float]:
    """The stop is measured from what was paid; the position is worth the bid at once."""
    used = (ask - bid) / ask
    left = max(0.0, stop - used)
    move = left * ask / abs(delta) / spot                     # stock move that costs the rest (delta only)
    days = move / (iv / math.sqrt(252))
    return {"used": used / stop, "move": move, "days": days, "touch": math.erfc(days / math.sqrt(2))}


def trail(values: list[float], paid: float, stop: float = STOP) -> tuple[float, bool]:
    """(exit value, stopped?) with one look per session; the peak starts at what was paid."""
    peak = paid
    for v in values:
        if v <= peak * (1 - stop):
            return v, True
        peak = max(peak, v)
    return values[-1], False


# ── Run ──────────────────────────────────────────────────────────────────────

def load_recs(engine) -> list[dict]:
    from db.models import Recommendation, SuggestedOption
    R, O = Recommendation.__table__.c, SuggestedOption.__table__.c
    with engine.connect() as conn:
        recs = [{"id": i, "day": d, "ticker": t, "side": "C" if a in BULL else "P", "catalyst": c, "at": sr._utc(rv or cr),
                 "options": []}
                for i, d, t, a, c, rv, cr in conn.execute(
                    select(R.id, R.recommendation_date, R.ticker, R.action, R.catalyst_type, R.revised_at, R.created_at)
                    .where(R.action.in_(BULL + BEAR)).order_by(R.recommendation_date))]
        by_id = {r["id"]: r for r in recs}
        for rid, side, k, exp, prem, delta, strat in conn.execute(
                select(O.recommendation_id, O.contract_type, O.strike, O.expiry, O.premium_estimate, O.delta_estimate,
                       O.strategy).order_by(O.id)):
            if rid in by_id:
                by_id[rid]["options"].append({"side": "C" if side == "CALL" else "P", "strike": float(k), "expiry": exp,
                                              "premium": float(prem or 0), "delta": float(delta or 0), "strategy": strat or ""})
    return recs


def scan_chains(engine, recs: list[dict]) -> tuple[dict, dict, dict, list[date]]:
    """One pass over the snapshots: gate depth of the recs without a contract, the quotes of the wanted contracts."""
    from db.models import QuantChainSnapshot
    S = QuantChainSnapshot.__table__.c
    missing = {(r["ticker"], r["day"]): r for r in recs if not r["options"]}
    wanted: dict[tuple[str, date], set[float]] = defaultdict(set)
    for r in recs:
        for o in r["options"][:1]:
            wanted[(r["ticker"], o["expiry"])].add(o["strike"])
    depth: dict[tuple[str, date], int] = {}
    quotes: dict[tuple, dict] = {}                    # (ticker, day, expiry, strike, side) -> quote
    spots: dict[tuple[str, date], float] = {}
    with engine.connect() as conn:
        days = [d for (d,) in conn.execute(select(S.snapshot_date).distinct().order_by(S.snapshot_date))]
        names = sorted({r["ticker"] for r in recs})
        q = select(S.ticker, S.snapshot_date, S.expiry, S.dte, S.underlying_price, S.earnings_date, S.contracts)
        for t, d, exp, dte, spot, earn, c in conn.execution_options(stream_results=True, yield_per=200).execute(
                q.where(S.ticker.in_(names))):
            if not spot:
                continue
            spots[(t, d)] = float(spot)
            r = missing.get((t, d))
            if r is not None:
                lo, hi = dte_window(r["catalyst"], earn, d)
                depth[(t, d)] = max(depth.get((t, d), 0), gate_depth(c, r["side"], float(spot)) if lo <= dte <= hi else 0)
            strikes = wanted.get((t, exp))
            if strikes:
                iv = dict(zip(zip(map(float, c["strike"]), c["side"]), c.get("iv") or []))
                have = _quotes(c)
                for k in strikes:
                    for s in "CP":
                        v, seen = exit_value(c, k, s, float(spot))
                        b, a = have.get((k, s), (None, None))
                        quotes[(t, d, exp, k, s)] = {"bid": b, "ask": a, "iv": iv.get((k, s)), "value": v, "seen": seen}
    return depth, quotes, spots, days


def outcomes(recs: list[dict], quotes: dict, spots: dict, days: list[date]) -> tuple[list[dict], Counter]:
    at = {d: i for i, d in enumerate(days)}
    out, n = [], Counter()
    for r in recs:
        if not r["options"] or r["day"] not in at:
            continue
        o, i = r["options"][0], at[r["day"]] + 1
        n["with a contract"] += 1
        if i >= len(days):
            n["too new"] += 1
            continue
        key = (o["expiry"], o["strike"])
        other = "P" if o["side"] == "C" else "C"
        q0 = quotes.get((r["ticker"], days[i], *key, o["side"]))
        if not q0 or not q0["ask"] or not q0["bid"]:
            n["not quoted next session"] += 1
            continue
        path = days[i + 1:i + 1 + HOLD]

        def values(side: str) -> dict[int, float] | None:
            """Session number since entry -> value. An expiry not photographed that day is a missed look, not a zero."""
            v = {}
            for j, d in enumerate(path, 1):
                x, sp = quotes.get((r["ticker"], d, *key, side)), spots.get((r["ticker"], d))
                if d > o["expiry"]:
                    break
                if sp is None or (x is None and d != o["expiry"]):
                    continue
                if not 0.2 < sp / spots[(r["ticker"], days[i])] < 5:
                    return None                               # a split
                v[j] = x["value"] if x else max(0.0, sp - o["strike"] if side == "C" else o["strike"] - sp)
            return v
        looks = values(o["side"])
        if len(path) < HOLD:
            n["still open"] += 1
            continue
        due = sum(d <= o["expiry"] for d in path)             # the exit session, or the last one before expiry
        if not looks or max(looks) < due - 1:
            n["no quote at the exit"] += 1
            continue
        v = list(looks.values())
        early = [x for j, x in looks.items() if j <= SHORT_HOLD]
        paid = q0["ask"]
        stopped_at, stopped = trail(v, paid)
        qo, vo = quotes.get((r["ticker"], days[i], *key, other)), values(other)
        n["measured"] += 1
        out.append({"day": days[i], "side": o["side"], "ret": v[-1] / paid - 1, "ret5": early[-1] / paid - 1 if early else None,
                    "stop": stopped_at / paid - 1, "stopped": stopped,
                    "regret": stopped and max(v[v.index(stopped_at):]) > paid,
                    "opp": list(vo.values())[-1] / qo["ask"] - 1 if qo and qo["ask"] and vo else None})
    return out, n


def by_day(rows: list[dict], f) -> dict[date, float]:
    d: dict[date, list[float]] = defaultdict(list)
    for x in rows:
        v = f(x)
        if v is not None:
            d[x["day"]].append(v)
    return {k: float(np.mean(v)) for k, v in sorted(d.items())}


def _med(v: list[float]) -> float | None:
    return float(np.median(v)) if v else None


def _share(v: list) -> float | None:
    return float(np.mean([bool(x) for x in v])) if v else None


def run(url: str | None = None) -> dict[str, Any]:
    engine = sr.make_engine(url)
    try:
        recs = load_recs(engine)
        depth, quotes, spots, days = scan_chains(engine, recs)
    finally:
        engine.dispose()
    months: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in recs:
        months[f"{r['day']:%Y-%m}"][0] += 1
        months[f"{r['day']:%Y-%m}"][1] += bool(r["options"])
    have = [r for r in recs if r["options"]]
    open_, close = time(9, 30), time(16, 0)
    after = [not open_ <= r["at"].astimezone(ET).time() < close for r in have if r["at"]]
    price, room, cost = [], [], []
    for r in have:
        o = r["options"][0]
        q = quotes.get((r["ticker"], r["day"], o["expiry"], o["strike"], o["side"]))
        if not q or not q["bid"] or not q["ask"]:
            continue
        mid = (q["bid"] + q["ask"]) / 2
        price.append({"off": abs(o["premium"] / mid - 1), "below": o["premium"] < q["bid"], "above": o["premium"] > q["ask"],
                      "spread": (q["ask"] - q["bid"]) / mid})
        cost.append(100 * q["ask"])
        if q["iv"] and o["delta"]:
            room.append(stop_room(q["ask"], q["bid"], o["delta"], q["iv"], spots[(r["ticker"], r["day"])]))
    trades, counts = outcomes(recs, quotes, spots, days)
    strat = [o["strategy"] for r in have for o in r["options"][:1]]
    return {
        "recs": len(recs), "with": len(have), "months": {k: tuple(v) for k, v in sorted(months.items())},
        "sides": dict(Counter(r["side"] for r in recs)), "days": (len(days), days[0] if days else None, days[-1] if days else None),
        "gates": dict(Counter(GATES[g] for g in depth.values())), "unseen": sum(1 for r in recs if not r["options"]) - len(depth),
        "after_hours": _share(after), "spread_label": _share(["SPREAD" in s for s in strat]),
        "price": {"n": len(price), "off": _med([p["off"] for p in price]), "off10": _share([p["off"] > 0.10 for p in price]),
                  "below": _share([p["below"] for p in price]), "above": _share([p["above"] for p in price]),
                  "spread": _med([p["spread"] for p in price]), "wide": _share([p["spread"] > 0.10 for p in price])},
        "cost": {"median": _med(cost), "under": _share([c < BUDGET[0] for c in cost]), "over": _share([c > BUDGET[1] for c in cost])},
        "room": {"n": len(room), **{k: _med([x[k] for x in room]) for k in ("used", "move", "days", "touch")},
                 "gone": _share([x["used"] >= 1 for x in room])},
        "counts": dict(counts), "n": len(trades),
        "avg": {k: float(np.mean(w)) if (w := [x[k] for x in trades if x[k] is not None]) else None
                for k in ("ret5", "ret", "stop")},
        "median": _med([x["ret"] for x in trades]), "win": _share([x["ret"] > 0 for x in trades]),
        "stopped": _share([x["stopped"] for x in trades]), "regret": _share([x["regret"] for x in trades if x["stopped"]]),
        "R1": judge(by_day(trades, lambda x: x["ret"]), HOLD, MIN_DAYS),
        "R2": judge(by_day(trades, lambda x: None if x["opp"] is None else x["ret"] - x["opp"]), HOLD, MIN_DAYS),
        "R3": judge(by_day(trades, lambda x: x["stop"] - x["ret"]), HOLD, MIN_DAYS)}


def _p(x: float | None, sign: bool = False) -> str:
    return "n/a" if x is None else f"{100 * x:{'+' if sign else ''}.1f}%"


def _j(j: dict[str, Any]) -> str:
    ci = f"[{_p(j['ci'][0], True)}, {_p(j['ci'][1], True)}]" if j["ci"] else "[n/a]"
    return (f"{_p(j['mean'], True)} {ci} over {j['days']} entry days; halves {_p(j['first'], True)} / {_p(j['second'], True)}"
            f" -> {j['verdict']}")


def format_report(r: dict[str, Any]) -> list[str]:
    p, c, s = r["price"], r["cost"], r["room"]
    usd = "n/a" if c["median"] is None else f"${c['median']:,.0f}"
    days = "n/a" if s["days"] is None else f"{s['days']:.2f}"
    return [
        "Contract audit (services/contract_audit.py; read-only; measured, not advice)",
        f"  chain snapshots: {r['days'][0]} days, {r['days'][1]} to {r['days'][2]}",
        "COVERAGE",
        f"  {r['recs']} BUY / SELL recommendations {r['sides']}, {r['with']} with a contract",
        "  by month (with a contract / all): " + ", ".join(f"{k} {b}/{a}" for k, (a, b) in r["months"].items()),
        f"  without one, on snapshot days: {r['gates']}; no snapshot of that name and day: {r['unseen']}",
        f"TIMING  picked outside market hours: {_p(r['after_hours'])}",
        f"LABEL   called a debit spread with no second contract stored: {_p(r['spread_label'])}",
        f"PRICE   {p['n']} contracts with a quote that day: stored premium off the mid by {_p(p['off'])} (median), by more than "
        f"10% in {_p(p['off10'])}; below the bid {_p(p['below'])}, above the ask {_p(p['above'])}",
        f"  spread {_p(p['spread'])} of the mid (median), above 10% in {_p(p['wide'])}",
        f"  one contract costs {usd} (median); under ${BUDGET[0]} {_p(c['under'])}, over ${BUDGET[1]} {_p(c['over'])}",
        f"STOP    a {_p(STOP)} stop on {s['n']} contracts: the spread alone uses {_p(s['used'])} of it (median), all of it in {_p(s['gone'])}",
        f"  the rest is gone after a {_p(s['move'])} stock move = {days} ordinary days; chance of touching it within a day {_p(s['touch'])}",
        f"OUTCOME {r['counts']}",
        f"  {r['n']} trades: after {SHORT_HOLD} sessions {_p(r['avg']['ret5'], True)}, after {HOLD} {_p(r['avg']['ret'], True)} "
        f"(median {_p(r['median'], True)}, wins {_p(r['win'])}), with the stop {_p(r['avg']['stop'], True)}",
        f"  stopped out {_p(r['stopped'])}; of those, worth more than was paid at a later look {_p(r['regret'])}",
        f"  R1 makes money: {_j(r['R1'])}", f"  R2 direction helps: {_j(r['R2'])}", f"  R3 the stop helps: {_j(r['R3'])}",
        "Caveats: only the day's last contract is stored; one look a day, so intraday stops are missed; quotes are Yahoo's at 15:40; "
        "holding periods overlap; commissions left out."]


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"contract audit: stopped at the {TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None) -> int:
    argparse.ArgumentParser(prog="python -m services.contract_audit", description=__doc__.splitlines()[0]).parse_args(argv)
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(TIME_LIMIT_S)
    t0 = datetime.now(timezone.utc)
    try:
        print("\n".join(format_report(run(url))), flush=True)
        print(f"(ran in {(datetime.now(timezone.utc) - t0).seconds} s)", flush=True)
        return 0
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - one masked line for the public log
        print(f"contract audit failed: {type(exc).__name__}: {sr._mask(str(exc))}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
