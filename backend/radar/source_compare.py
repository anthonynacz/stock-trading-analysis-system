"""Did MarketData give fresher option quotes than Yahoo? Compares each MarketData reading of the full option
refresh with the Yahoo "shadow" reading of the same ticker taken right after it (radar/shadow.py,
config.SOURCE_STUDY), and runs a lag test against the earlier MarketData readings.

    python -m radar.source_compare [--days 15] [--json]

Read-only: radar_option_shadow (the pairs) and radar_option_history (MarketData readings of the radar names, for
the lag test and the 15-minute move). Prints tickers and aggregate numbers only (the deploy request
`radar-compare` puts it in a public Actions log).

Definitions (shared with radar/option_lag.py, so the numbers compare with its 26% Yahoo-lag figure):
- option verdict = option_lag.option_class of the traded side (calls for up moves, puts for down; no direction:
  calls): avoid (thin / no liquidity, no quote, spread > 15%), caution (spread > 10%), ok. It is the first block
  of the frontend verdict (verdict.ts).
- option-side verdict = the worst of that and the IV / earnings / expiry block (caution when the IV cost label is
  pricey or expensive, earnings fall before the expiry or were just reported, or the expiry is 3 days or less
  out). The frontend verdict adds momentum and timing (radar state, exit watch, last hour, extended): those do
  not depend on the quote source, so they are left out.
- IV cost label = option_lag.iv_class (the IV cost score's label).
- MarketData quote age = the time its answer arrived minus the chain's newest `updated` (md.quote_stamp, stored
  from 2026-12-05). Pairs stored before carry an age against the refresh's start, clamped at 0 (always 0): they
  count as "not measured", never as 0 s.
- signed differences = MarketData minus Yahoo, same contract only (IV in points, mid in % of MarketData's mid).
Pairs within one ticker and session are not independent: every section shows ticker-sessions next to pairs, and
no significance is claimed.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from . import option_lag

ET = ZoneInfo("America/New_York")

LAGS_MIN = (0, 5, 10, 15, 20)        # the lag test: MarketData readings this many minutes before the Yahoo one
MATCH_TOL_MIN = 2.5                  # a MarketData reading counts for lag L when within this of t - L
FAST_MOVE_PCT = 1.0                  # "fast" names: the stock moved more than this in the 15 minutes before
FAST_WINDOW_MIN = 15
YAHOO_NOMINAL_DELAY_S = 900          # Yahoo gives no quote time for bid / ask: its delay is nominal
MIN_PAIRS = 200                      # below these, the report says "not enough data yet"
MIN_TICKER_SESSIONS = 20
MIN_SECTION_PAIRS = 30               # a split (radar / movers, time of day, fast) with fewer pairs: counts only
MIN_LAG_PAIRS = 50
COLLAPSE_S = 2                       # every measured age at or under this: the stamp follows the request time
RANK = {"ok": 0, "caution": 1, "avoid": 2}


# ---------------------------------------------------------------- per reading

def side(m: dict | None, direction: str | None) -> dict:
    """The traded side's at-the-money quote: {strike, bid, ask, mid, iv, spread, liquidity, oi, volume}."""
    kind = "put" if direction == "down" else "call"
    s = ((m or {}).get("sides") or {}).get(kind) or {}
    a = s.get("atm") or {}
    return {"strike": a.get("strike"), "bid": a.get("bid"), "ask": a.get("ask"), "mid": a.get("mid"),
            "iv": a.get("iv_pct"), "spread": a.get("spread_pct"), "liquidity": s.get("liquidity"),
            "oi": s.get("ntm_oi"), "volume": s.get("ntm_volume")}


def spread_bucket(sp: float | None) -> str:
    if sp is None:
        return "none"
    return "<=10%" if sp <= option_lag.SPREAD_OK else "10-15%" if sp <= option_lag.SPREAD_MAX else ">15%"


def option_verdict(m: dict | None, direction: str | None) -> str | None:
    return option_lag.option_class(option_lag.side_of(m or {}, direction))


def option_side_verdict(m: dict | None, direction: str | None) -> str | None:
    base = option_verdict(m, direction)
    if base is None:
        return None
    m = m or {}
    label = option_lag.iv_class(m)
    dte = m.get("dte")
    iv = "caution" if (label in ("pricey", "expensive") or m.get("earnings_before_expiry")
                       or m.get("reported_earnings") or (dte is not None and dte <= 3)) else "ok"
    return max(base, iv, key=RANK.get)


def tod(at: datetime) -> str:
    t = at.astimezone(ET)
    mins = t.hour * 60 + t.minute - (9 * 60 + 30)
    return "first_30" if mins < 30 else "last_hour" if t.hour >= 15 else "midday"


def _q(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * (len(xs) - 1) + 0.5))], 2)


def _pct(n: float, d: int) -> float | None:
    return round(100.0 * n / d, 1) if d else None


def _epoch(iso: Any) -> float | None:
    try:
        return datetime.strptime(str(iso), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


# ---------------------------------------------------------------- the MarketData series (lag test, 15-min move)

def md_series(history: list[dict], shadows: list[dict]) -> dict[str, list[tuple[datetime, dict]]]:
    """{ticker: [(as_of, MarketData reading)] oldest first}: radar_option_history's MarketData rows plus the
    MarketData side of every pair (movers are not in the history table)."""
    out: dict[str, dict[datetime, dict]] = {}
    for r in history:
        m = r.get("metrics") or {}
        if m.get("source") == "marketdata":
            out.setdefault(r["ticker"], {})[r["as_of"]] = m
    for p in shadows:
        if (p.get("md") or {}).get("source") == "marketdata":
            out.setdefault(p["ticker"], {}).setdefault(p["as_of"], p["md"])
    return {t: sorted(d.items(), key=lambda x: x[0]) for t, d in out.items()}


def reading_near(series: list[tuple[datetime, dict]], at: datetime, tol_min: float = MATCH_TOL_MIN) -> dict | None:
    best, gap = None, None
    for t, m in series:
        g = abs((t - at).total_seconds()) / 60
        if g <= tol_min and (gap is None or g < gap):
            best, gap = m, g
    return best


def move_15m(series: list[tuple[datetime, dict]], at: datetime, price: float | None) -> float | None:
    """|% move| of the stock over the FAST_WINDOW_MIN minutes before `at`, from the MarketData readings."""
    before = reading_near(series, at - timedelta(minutes=FAST_WINDOW_MIN))
    p0 = (before or {}).get("price")
    if not price or not p0:
        return None
    return abs(price / p0 - 1.0) * 100.0


# ---------------------------------------------------------------- pairs

def build(shadows: list[dict], history: list[dict]) -> list[dict]:
    """One record per (MarketData, Yahoo) pair with everything the sections need."""
    series = md_series(history, shadows)
    out = []
    for p in shadows:
        md, y = p.get("md") or {}, p.get("yahoo") or {}
        if md.get("source") != "marketdata" or not y:
            continue
        d = p.get("direction")
        at = p["as_of"]
        sm, sy = side(md, d), side(y, d)
        same = sm["strike"] is not None and sm["strike"] == sy["strike"] and md.get("expiry") == y.get("expiry")
        rec: dict = {"ticker": p["ticker"], "at": at, "session": at.astimezone(ET).date().isoformat(),
                     "tier": p.get("tier") or "radar", "tod": tod(at), "direction": d, "md": md, "y": y,
                     "sm": sm, "sy": sy, "same_contract": same}
        rec["move_15m"] = move_15m(series.get(p["ticker"]) or [], at, md.get("price"))
        rec["lags"] = lag_diffs(rec, series.get(p["ticker"]) or [])
        out.append(rec)
    return out


def lag_diffs(rec: dict, series: list[tuple[datetime, dict]]) -> dict[int, tuple[float | None, float | None]]:
    """{lag: (|mid diff| in % of the Yahoo mid, |IV diff| in points)} of the Yahoo reading against the MarketData
    reading `lag` minutes earlier, same expiry and strike only (else that lag is missing)."""
    y, sy = rec["y"], rec["sy"]
    out: dict[int, tuple[float | None, float | None]] = {}
    if sy["strike"] is None:
        return out
    for lag in LAGS_MIN:
        m = rec["md"] if lag == 0 else reading_near(series, rec["at"] - timedelta(minutes=lag))
        if not m or m.get("expiry") != y.get("expiry"):
            continue
        sm = side(m, rec["direction"])
        if sm["strike"] != sy["strike"]:
            continue
        dm = abs(sy["mid"] - sm["mid"]) / sy["mid"] * 100.0 if sy["mid"] and sm["mid"] else None
        di = abs(sy["iv"] - sm["iv"]) if sy["iv"] and sm["iv"] else None
        if dm is not None or di is not None:
            out[lag] = (dm, di)
    return out


# ---------------------------------------------------------------- sections

def counts(rs: list[dict]) -> dict:
    return {"pairs": len(rs), "tickers": len({r["ticker"] for r in rs}),
            "sessions": len({r["session"] for r in rs}), "ticker_sessions": len({(r["ticker"], r["session"]) for r in rs})}


def disagreement(rs: list[dict]) -> dict:
    """How often the two readings disagree, each over the pairs where both readings have a value."""
    tests = {
        "atm_strike": lambda r: (r["sm"]["strike"], r["sy"]["strike"]),
        "liquidity": lambda r: (r["sm"]["liquidity"], r["sy"]["liquidity"]),
        "iv_label": lambda r: (option_lag.iv_class(r["md"]), option_lag.iv_class(r["y"])),
        "spread_bucket": lambda r: (spread_bucket(r["sm"]["spread"]), spread_bucket(r["sy"]["spread"])),
        "option_verdict": lambda r: (option_verdict(r["md"], r["direction"]), option_verdict(r["y"], r["direction"])),
        "option_side_verdict": lambda r: (option_side_verdict(r["md"], r["direction"]),
                                          option_side_verdict(r["y"], r["direction"])),
    }
    out = {}
    for k, f in tests.items():
        vals = [f(r) for r in rs]
        vals = [(a, b) for a, b in vals if a is not None and b is not None]
        diff = [(a, b) for a, b in vals if a != b]
        out[k] = {"compared": len(vals), "differ_pct": _pct(len(diff), len(vals))}
        if k in ("option_verdict", "option_side_verdict"):
            out[k]["yahoo_worse"] = sum(1 for a, b in diff if RANK[b] > RANK[a])
            out[k]["yahoo_better"] = sum(1 for a, b in diff if RANK[b] < RANK[a])
    return out


def sizes(rs: list[dict]) -> dict:
    """Median / p90 of |mid diff| (% of the MarketData mid, same contract only), |IV diff| and |spread diff|
    (points, same contract) and |stock price diff| (%)."""
    mid, iv, sp, px = [], [], [], []
    for r in rs:
        sm, sy = r["sm"], r["sy"]
        if r["same_contract"]:
            if sm["mid"] and sy["mid"]:
                mid.append(abs(sy["mid"] - sm["mid"]) / sm["mid"] * 100.0)
            if sm["iv"] and sy["iv"]:
                iv.append(abs(sy["iv"] - sm["iv"]))
            if sm["spread"] is not None and sy["spread"] is not None:
                sp.append(abs(sy["spread"] - sm["spread"]))
        a, b = r["md"].get("price"), r["y"].get("price")
        if a and b:
            px.append(abs(b / a - 1.0) * 100.0)
    return {k: {"n": len(v), "median": _q(v, 0.5), "p90": _q(v, 0.9)}
            for k, v in (("mid_pct", mid), ("iv_pts", iv), ("spread_pts", sp), ("stock_pct", px))}


def signed(rs: list[dict]) -> dict:
    """MarketData minus Yahoo on the same contract: IV in points and mid in % of MarketData's mid; median, p10,
    p90 and the share of pairs where MarketData's is higher (positive) or equal."""
    iv, mid = [], []
    for r in rs:
        sm, sy = r["sm"], r["sy"]
        if not r["same_contract"]:
            continue
        if sm["iv"] and sy["iv"]:
            iv.append(sm["iv"] - sy["iv"])
        if sm["mid"] and sy["mid"]:
            mid.append((sm["mid"] - sy["mid"]) / sm["mid"] * 100.0)

    def dist(v: list[float]) -> dict:
        return {"n": len(v), "median": _q(v, 0.5), "p10": _q(v, 0.1), "p90": _q(v, 0.9),
                "positive_pct": _pct(sum(1 for x in v if x > 0), len(v)),
                "zero_pct": _pct(sum(1 for x in v if x == 0), len(v))}
    return {"iv_pts": dist(iv), "mid_pct": dist(mid)}


def md_age(md: dict) -> tuple[float | None, dict | None]:
    """(age in s, the stamp) of a MarketData reading measured against its receipt time, (None, None) when the
    reading has no stamp (stored before 2026-12-05: its quote_age_s was not a measurement)."""
    st = md.get("quote_stamp")
    if not isinstance(st, dict) or st.get("received_at") is None or st.get("updated_max") is None:
        return None, None
    return max(0.0, float(st["received_at"]) - float(st["updated_max"])), st


def ages(rs: list[dict]) -> dict:
    """Quote age at the pair's time. MarketData: receipt time minus the chain's newest `updated` (quote_stamp),
    with the stamps ahead of the receipt counted, the chains carrying one `updated` value or several, and the
    server's Date header minus `updated`; pairs without a stamp counted apart. Yahoo: nominal (no quote time for
    bid / ask); its stock quote's regularMarketTime and the at-the-money contract's last trade are shown as what
    Yahoo does say."""
    md, date_gap, ahead_s = [], [], []
    one = many = 0
    for r in rs:
        age, st = md_age(r["md"])
        if st is None:
            continue
        md.append(age)
        if st.get("ahead_s") is not None:
            ahead_s.append(float(st["ahead_s"]))
        if st.get("updated_distinct") == 1:
            one += 1
        elif (st.get("updated_distinct") or 0) > 1:
            many += 1
        if st.get("server_date") is not None:
            date_gap.append(float(st["server_date"]) - float(st["updated_max"]))
    stock, trade, after = [], [], []
    for r in rs:
        y = r["y"]
        read = _epoch(y.get("read_at")) or _epoch(y.get("as_of"))
        t = y.get("yahoo_times") or {}
        if read and t.get("quote_time"):
            stock.append(max(0.0, read - t["quote_time"]))
        lt = t.get("put_last_trade" if r["direction"] == "down" else "call_last_trade")
        if read and lt:
            trade.append(max(0.0, read - lt))
        if y.get("read_after_s") is not None:
            after.append(float(y["read_after_s"]))
    return {"marketdata_s": {"n": len(md), "median": _q(md, 0.5), "p90": _q(md, 0.9), "max": max(md) if md else None,
                             "not_measured": len(rs) - len(md), "ahead": len(ahead_s),
                             "ahead_max_s": max(ahead_s) if ahead_s else None, "one_stamp": one, "many_stamps": many,
                             "within_2s": bool(md) and max(md) <= COLLAPSE_S},
            "marketdata_date_minus_updated_s": {"n": len(date_gap), "median": _q(date_gap, 0.5),
                                                "p10": _q(date_gap, 0.1), "p90": _q(date_gap, 0.9)},
            "yahoo_nominal_s": YAHOO_NOMINAL_DELAY_S,
            "yahoo_stock_quote_s": {"n": len(stock), "median": _q(stock, 0.5), "p90": _q(stock, 0.9)},
            "yahoo_last_trade_s": {"n": len(trade), "median": _q(trade, 0.5), "p90": _q(trade, 0.9)},
            "yahoo_read_after_md_s": {"n": len(after), "median": _q(after, 0.5), "p90": _q(after, 0.9)}}


def lag_test(rs: list[dict]) -> dict:
    """For each pair with a MarketData reading of the same contract at every lag: the lag whose reading the Yahoo
    quote is closest to (mid, and IV apart). Ties share the pair; a pair equally close at every lag (an unchanged
    quote) says nothing and is counted apart. Also the median distance at each lag."""
    out: dict = {}
    for i, key in ((0, "mid"), (1, "iv")):
        full = [r for r in rs if all(lag in r["lags"] and r["lags"][lag][i] is not None for lag in LAGS_MIN)]
        best = {lag: 0.0 for lag in LAGS_MIN}
        flat = 0
        for r in full:
            d = {lag: r["lags"][lag][i] for lag in LAGS_MIN}
            lo = min(d.values())
            win = [lag for lag, v in d.items() if abs(v - lo) < 1e-9]
            if len(win) == len(LAGS_MIN):
                flat += 1
                continue
            for lag in win:
                best[lag] += 1.0 / len(win)
        n = len(full) - flat
        dist = {lag: _q([r["lags"][lag][i] for r in full], 0.5) for lag in LAGS_MIN}
        both = [r for r in rs if 0 in r["lags"] and 15 in r["lags"] and r["lags"][0][i] is not None
                and r["lags"][15][i] is not None and r["lags"][0][i] != r["lags"][15][i]]
        out[key] = {"pairs_all_lags": len(full), "unchanged": flat, "informative": n,
                    "ticker_sessions": len({(r["ticker"], r["session"]) for r in full}),
                    "best_lag_pct": {lag: _pct(best[lag], n) for lag in LAGS_MIN},
                    "median_diff": dist,
                    "closer_at_15_than_0": {"pairs": len(both),
                                            "pct": _pct(sum(1 for r in both if r["lags"][15][i] < r["lags"][0][i]), len(both))}}
        mode = max(LAGS_MIN, key=lambda lag: best[lag]) if n else None
        out[key]["mode_lag"] = mode
    return out


def section(rs: list[dict]) -> dict:
    return {**counts(rs), "disagree": disagreement(rs), "sizes": sizes(rs), "signed": signed(rs)}


def report(shadows: list[dict], history: list[dict]) -> dict:
    rs = build(shadows, history)
    fast = [r for r in rs if r["move_15m"] is not None and r["move_15m"] > FAST_MOVE_PCT]
    rep = {
        "all": section(rs),
        "by_tier": {k: section([r for r in rs if r["tier"] == k]) for k in ("radar", "mover")},
        "by_time": {k: section([r for r in rs if r["tod"] == k]) for k in ("first_30", "midday", "last_hour")},
        "fast": {**section(fast), "move_unknown": sum(1 for r in rs if r["move_15m"] is None)},
        "ages": ages(rs),
        "lag_test": lag_test(rs),
        "session_list": sorted({r["session"] for r in rs}),
    }
    c = rep["all"]
    rep["enough"] = c["pairs"] >= MIN_PAIRS and c["ticker_sessions"] >= MIN_TICKER_SESSIONS
    rep["conclusions"] = conclusions(rep)
    return rep


# ---------------------------------------------------------------- words

def _f(v: Any, suffix: str = "") -> str:
    return "-" if v is None else f"{v:g}{suffix}"


def conclusions(rep: dict) -> list[str]:
    c = rep["all"]
    if c["pairs"] == 0:
        return ["No pairs yet: the study collects during the regular session while MarketData serves the radar."]
    out = []
    if not rep["enough"]:
        out.append(f"Not enough data yet: {c['pairs']} pairs over {c['ticker_sessions']} ticker-sessions "
                   f"(needs {MIN_PAIRS} and {MIN_TICKER_SESSIONS}). The lines below are provisional.")
    a = rep["ages"]["marketdata_s"]
    ahead = (f" {a['ahead']} readings carried an `updated` later than our receipt (up to {_f(a['ahead_max_s'])} s; "
             "clock skew or a serve-time stamp), their age floored at 0." if a["ahead"] else "")
    if not a["n"]:
        out.append(f"Freshness: none of the {c['pairs']} pairs has a measured MarketData age (pairs stored before "
                   "2026-12-05 compared `updated` with the refresh's start, clamped at 0: not a measurement).")
    elif a["within_2s"]:
        out.append(f"Freshness: every measured MarketData age ({a['n']} pairs) is {COLLAPSE_S} s or less: the `updated` "
                   "stamp follows the request time, so it says nothing about how old a cached quote is (MarketData "
                   "states cached data may be seconds to several minutes old). Use the lag test, not this age." + ahead)
    else:
        out.append(f"Freshness: MarketData quotes were {_f(a['median'])} s old at the median (p90 {_f(a['p90'])} s; "
                   f"{a['n']} measured pairs, {a['not_measured']} older pairs without a measurement); Yahoo's are "
                   f"nominally ~{YAHOO_NOMINAL_DELAY_S // 60} min behind (Yahoo gives no quote time)." + ahead)
    lt = rep["lag_test"]["mid"]
    if lt["informative"] >= MIN_LAG_PAIRS:
        mode, share = lt["mode_lag"], lt["best_lag_pct"].get(lt["mode_lag"])
        if mode is not None and mode >= 10:
            out.append(f"Lag test: Yahoo's mid matched MarketData's from {mode} min earlier best in {share}% of "
                       f"{lt['informative']} pairs: consistent with Yahoo running ~{mode} min behind, which MarketData removes.")
        elif mode == 0:
            out.append(f"Lag test: Yahoo's mid matched the same-moment MarketData quote best ({share}% of "
                       f"{lt['informative']} pairs): no sign of a delay in these pairs.")
        else:
            out.append(f"Lag test: best match at {mode} min ({share}% of {lt['informative']} pairs): mixed, not a clear 15-minute delay.")
    else:
        out.append(f"Lag test: {lt['informative']} usable pairs (needs {MIN_LAG_PAIRS}); not enough yet.")
    ov = c["disagree"]["option_verdict"]
    if ov["compared"]:
        out.append(f"Verdict: the option verdict (spread / liquidity, the 26% Yahoo-lag figure's definition) differed "
                   f"in {ov['differ_pct']}% of {ov['compared']} pairs ({c['ticker_sessions']} ticker-sessions); "
                   f"Yahoo's was worse {ov['yahoo_worse']} times, better {ov['yahoo_better']}.")
    iv = c["signed"]["iv_pts"]
    if iv["n"]:
        side = "higher" if (iv["median"] or 0) > 0 else "lower" if (iv["median"] or 0) < 0 else "no different"
        out.append(f"IV direction: MarketData's at-the-money IV minus Yahoo's, same contract: median {_f(iv['median'])} pts "
                   f"(p10 {_f(iv['p10'])}, p90 {_f(iv['p90'])}), MarketData higher in {_f(iv['positive_pct'])}% of "
                   f"{iv['n']} pairs: MarketData's IV is {side} at the median. The radar's IV cost score compares a "
                   "MarketData IV with a Yahoo-captured iv_daily history, so a one-sided gap shifts that score.")
    m = c["sizes"]["mid_pct"]
    if m["n"]:
        fm = rep["fast"]["sizes"]["mid_pct"]
        out.append(f"Size: the option's mid differed by {_f(m['median'])}% at the median (p90 {_f(m['p90'])}%)"
                   + (f"; on fast names (> {FAST_MOVE_PCT:g}% in 15 min) {_f(fm['median'])}% (p90 {_f(fm['p90'])}%)."
                      if fm["n"] else "."))
    return out


def _sec_lines(title: str, s: dict) -> list[str]:
    head = f"{title}: {s['pairs']} pairs, {s['tickers']} tickers, {s['ticker_sessions']} ticker-sessions"
    if s["pairs"] < MIN_SECTION_PAIRS:
        return [head + " (too few for percentages)"]
    d, z, g = s["disagree"], s["sizes"], s["signed"]
    names = (("atm_strike", "ATM strike"), ("liquidity", "liquidity"), ("iv_label", "IV label"),
             ("spread_bucket", "spread bucket"), ("option_verdict", "option verdict"),
             ("option_side_verdict", "option-side verdict"))
    return [head,
            "  differ: " + " · ".join(f"{t} {_f(d[k]['differ_pct'], '%')}" for k, t in names),
            f"  |diff| median/p90: mid {_f(z['mid_pct']['median'])}/{_f(z['mid_pct']['p90'])}% (n {z['mid_pct']['n']}) · "
            f"IV {_f(z['iv_pts']['median'])}/{_f(z['iv_pts']['p90'])} pts · spread {_f(z['spread_pts']['median'])}/"
            f"{_f(z['spread_pts']['p90'])} pts · stock {_f(z['stock_pct']['median'])}/{_f(z['stock_pct']['p90'])}%",
            f"  MarketData - Yahoo median [p10, p90], share higher: IV {_f(g['iv_pts']['median'])} "
            f"[{_f(g['iv_pts']['p10'])}, {_f(g['iv_pts']['p90'])}] pts, {_f(g['iv_pts']['positive_pct'], '%')} (n "
            f"{g['iv_pts']['n']}) · mid {_f(g['mid_pct']['median'])} [{_f(g['mid_pct']['p10'])}, "
            f"{_f(g['mid_pct']['p90'])}]%, {_f(g['mid_pct']['positive_pct'], '%')} (n {g['mid_pct']['n']})"]


def text(rep: dict) -> str:
    c = rep["all"]
    lines = ["MarketData vs Yahoo option quotes, same refresh (radar/source_compare.py)",
             f"Sessions: {', '.join(rep['session_list']) or '-'}",
             f"{c['pairs']} pairs, {c['tickers']} tickers, {c['sessions']} sessions, {c['ticker_sessions']} ticker-sessions "
             "(pairs within a ticker-session are not independent)", ""]
    lines += ["Conclusions:"] + [f"- {x}" for x in rep["conclusions"]] + [""]
    a = rep["ages"]
    m, dg = a["marketdata_s"], a["marketdata_date_minus_updated_s"]
    lines.append(f"MarketData quote age (receipt - newest `updated`): measured on {m['n']} of {c['pairs']} pairs "
                 f"({m['not_measured']} stored before the measurement existed) · median {_f(m['median'])} s, p90 "
                 f"{_f(m['p90'])} s, max {_f(m['max'])} s · `updated` ahead of the receipt {m['ahead']} "
                 f"(max {_f(m['ahead_max_s'])} s) · one `updated` per chain {m['one_stamp']}, several {m['many_stamps']} · "
                 f"server Date - `updated` median {_f(dg['median'])} s [p10 {_f(dg['p10'])}, p90 {_f(dg['p90'])}] "
                 f"(n {dg['n']})")
    lines.append(f"Yahoo: "
                 f"nominal {a['yahoo_nominal_s']} s (no quote time) · stock quote median "
                 f"{_f(a['yahoo_stock_quote_s']['median'])} s · ATM last trade median {_f(a['yahoo_last_trade_s']['median'])} s "
                 f"(a last trade, not a quote) · Yahoo read {_f(a['yahoo_read_after_md_s']['median'])} s after MarketData's")
    lines.append("")
    lines += _sec_lines("All", c)
    for k, t in (("radar", "Radar names"), ("mover", "Movers")):
        lines += _sec_lines(t, rep["by_tier"][k])
    for k, t in (("first_30", "First 30 min"), ("midday", "Midday"), ("last_hour", "Last hour")):
        lines += _sec_lines(t, rep["by_time"][k])
    lines += _sec_lines(f"Fast names (> {FAST_MOVE_PCT:g}% in {FAST_WINDOW_MIN} min; move unknown for "
                        f"{rep['fast']['move_unknown']} pairs)", rep["fast"])
    lines.append("")
    for key, unit in (("mid", "% of mid"), ("iv", "IV pts")):
        lt = rep["lag_test"][key]
        lines.append(f"Lag test ({key}): {lt['pairs_all_lags']} pairs with a same-contract MarketData reading at every lag, "
                     f"{lt['unchanged']} unchanged at every lag, {lt['informative']} informative, "
                     f"{lt['ticker_sessions']} ticker-sessions")
        lines.append("  best-matching lag: " + " · ".join(f"{lag} min {_f(lt['best_lag_pct'][lag], '%')}" for lag in LAGS_MIN))
        lines.append(f"  median distance ({unit}): " + " · ".join(f"{lag} min {_f(lt['median_diff'][lag])}" for lag in LAGS_MIN))
        cl = lt["closer_at_15_than_0"]
        lines.append(f"  closer to MarketData 15 min earlier than to the same moment: {_f(cl['pct'], '%')} of {cl['pairs']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m radar.source_compare", description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=15, help="look back this many days (default 15)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    from .store import RadarStore
    store = RadarStore()
    try:
        since = datetime.now(timezone.utc) - timedelta(days=args.days)
        shadows = store.load_option_shadow(since)
        history = store.load_option_history(since - timedelta(minutes=30)) if shadows else []
    finally:
        store.close()
    rep = report(shadows, history)
    print(json.dumps(rep, indent=2, default=str) if args.json else text(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
