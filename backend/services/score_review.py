"""Does the recommendation score rank stocks, which parts of it help, and what is news good for? (read-only; not advice)

    python -m services.score_review [--days 180]

The conviction score is the sum of fixed points of about 67 rules. For every stored recommendation this rebuilds that
sum from the stored signals, splits it into FAMILIES, and scores the parts with services/signal_report.py's machinery:
return from the next session's open to the close of the k-th session (k = 1, 5, 20), minus SPY; IC = per-date Spearman
rank correlation over the names of that date, averaged over dates, Newey-West t with lag k-1. Halves = first / second
half of the rec dates.

Everything below was fixed on 2026-12-24 before any result of this report was seen. The main horizon is T+5.
  PASS for an IC   t >= 2 over the whole sample and the right sign in both halves.

Score
  S1  the total score ranks names: PASS rule above.
  S2  each family's own points: PASS rule; and what it adds: IC(total) - IC(total without the family), per date.
      HELPS: difference t >= 2 and positive in both halves; HURTS: t <= -2 and negative in both; else NO MEASURABLE EFFECT.
  S3  news and resolution: pairs of names on one date whose order the news tone points decide (tied without them) or
      reverse. News orders them RIGHT if the name news favours did better in more than half of the pairs: 95% interval
      of the daily share (block bootstrap over dates) above 50% and both halves above 50%.
  S4  "one vote per family": every directional family clipped to +-15 points and scaled to +-1, then added; option cost
      and `other` left out. Compared with the total score per date. A candidate, not a proposal to switch: a better IC here must be
      confirmed on recommendations made after this date.
News (links corrected by today's matching rule, services/news_link_retest.py; articles naming the company, 48 h, detected
before the recommendation)
  N1  size, not direction: does the amount of news relative to the name's own previous 28 days (`unusual`), or the
      strength of its tone, rank the SIZE of the coming move (absolute return over the name's own 20-session average
      daily move)? Partial rank correlation, holding fixed how large the move of the rec day already was, because large
      moves follow large moves without any news. PASS rule.
  N2  already moved: names with positive / negative average tone (beyond +-0.3) against the same day's others, over the
      two sessions and the night BEFORE the entry, and after it. ALREADY PRICED if the 95% interval before the entry is
      above zero (in the tone's direction) and the one after it (T+5) is not.
  N3  does unusual news rank direction (`unusual` against the return), and does tone work when news is unusual (at least
      3 articles and twice the usual)? PASS rule each.
  N4  sector news points and geopolitical points: S2's verdicts, all horizons shown.
About 20 verdicts are read at |t| >= 2: one can pass by chance, so a PASS is a lead for new data, not a rule.
Prints aggregates only: the deploy log is public.
"""
from __future__ import annotations

import argparse
import bisect
import signal as _signal
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Callable

import numpy as np
from sqlalchemy import select

from services import news_link_retest as rt
from services import signal_report as sr

K = 5
T_BAR = 2.0
VOTE_CAP = 15.0
BASE_DAYS = 28                 # "usual" news volume: the 28 days before the 48 h window
VOL_DAYS = 20
MIN_VOL_DAYS = 15
UNUSUAL_RATIO, UNUSUAL_MIN = 2.0, 3
PARTS = ("whole", "first", "second")
FAMILIES = ("trend", "reversal", "analyst", "earnings", "options_flow", "option_cost", "news_tone", "news_sector",
            "geopolitical", "insider", "other")
DIRECTIONAL = tuple(f for f in FAMILIES if f not in ("option_cost", "other"))
_BY_NAME = {
    "Rich IV": "option_cost", "High IV Rank": "option_cost", "Term Backwardation": "option_cost",
    "Positive News Sentiment": "news_tone", "Negative News Sentiment": "news_tone",
    "Sector Tailwind": "news_sector", "Sector Headwind": "news_sector",
    "RSI Oversold": "reversal", "RSI Overbought": "reversal", "Short Squeeze Setup": "reversal",
    "Deep Pullback from 52w High": "reversal", "High Short Interest": "other"}
_BY_GROUP = {"technical": "trend", "relative_strength": "trend", "drawdown": "trend", "ohlc": "trend", "value": "trend",
             "greeks": "option_cost", "reversal": "reversal", "analyst": "analyst", "earnings": "earnings",
             "options_flow": "options_flow", "geopolitical": "geopolitical", "insider": "insider"}

Series = dict[date, float]


def family(name: str) -> str:
    from services.preferences import signal_name_to_group
    return _BY_NAME.get(name) or _BY_GROUP.get(signal_name_to_group(name) or "", "other")


def points_by_family(raw: Any) -> dict[str, float]:
    """Every stored signal counts, repeated names too (two upgrades on one day), as in the engine's sum."""
    out = dict.fromkeys(FAMILIES, 0.0)
    if isinstance(raw, dict):
        raw = raw.get("signals")
    for s in raw if isinstance(raw, list) else []:
        for name, (p, _) in sr.parse_signals([s]).items():
            out[family(name)] += p
    return out


def clamp(x: float) -> float:
    return max(-100.0, min(100.0, x))


def one_vote(p: dict[str, float]) -> float:
    return sum(max(-1.0, min(1.0, p[f] / VOTE_CAP)) for f in DIRECTIONAL)


# ── Per-date series ──────────────────────────────────────────────────────────

def ic_series(recs: list[sr.Rec], x: dict[int, float | None], y: Callable[[sr.Rec], float | None],
              z: Callable[[sr.Rec], float | None] | None = None) -> Series:
    """Per-date rank correlation of x with y; with z, the partial one that holds z fixed."""
    by: dict[date, list[tuple[float, ...]]] = defaultdict(list)
    for r in recs:
        row = (x.get(r.id), y(r)) + ((z(r),) if z else ())
        if all(v is not None for v in row):
            by[r.date].append(row)
    out: Series = {}
    for d, rows in sorted(by.items()):
        if len(rows) < sr.MIN_NAMES_PER_DATE:
            continue
        cols = list(zip(*rows))
        c = sr.spearman(cols[0], cols[1])
        if c is not None and z:
            a, b = sr.spearman(cols[0], cols[2]), sr.spearman(cols[1], cols[2])
            if a is not None and b is not None:
                den = (1 - a * a) * (1 - b * b)
                c = (c - a * b) / den ** 0.5 if den > 1e-12 else None
        if c is not None:
            out[d] = c
    return out


def summary(s: Series, halves: tuple[set[date], set[date]], k: int) -> dict[str, Any]:
    v = {"whole": list(s.values()), "first": [x for d, x in s.items() if d in halves[0]],
         "second": [x for d, x in s.items() if d in halves[1]]}
    return {"dates": len(s), "t": sr.newey_west_t(v["whole"], k - 1),
            **{p: float(np.mean(v[p])) if v[p] else None for p in PARTS}}


def grade(m: dict[str, Any], good: str = "PASS", bad: str = "FAIL", two_sided: str | None = None,
          bar: float = T_BAR) -> str:
    if m["dates"] < sr.MIN_DATES or any(m[p] is None for p in PARTS):
        return "NOT ENOUGH DATA"
    t = m["t"] or 0.0
    if t >= bar and m["first"] > 0 and m["second"] > 0:
        return good
    if two_sided and t <= -bar and m["first"] < 0 and m["second"] < 0:
        return two_sided
    return bad


def minus(a: Series, b: Series) -> Series:
    return {d: a[d] - b[d] for d in a if d in b}


# ── S3: what the news points do to the order of names ────────────────────────

def pair_test(recs: list[sr.Rec], base: dict[int, float], full: dict[int, float], k: int) -> dict[str, Any]:
    """Pairs whose order `full` decides or reverses relative to `base`: share where the favoured name did better."""
    by: dict[date, list[tuple[float, float, float]]] = defaultdict(list)
    for r in recs:
        y = sr._val(r, "open", k, "spy")
        if y is not None:
            by[r.date].append((base[r.id], full[r.id], y))
    share: dict[str, Series] = {"tie": {}, "swap": {}, "all": {}}
    n: Counter = Counter()
    for d, rows in sorted(by.items()):
        b, f, y = (np.array(c) for c in zip(*rows))
        i, j = np.triu_indices(len(b), 1)
        sb, sf, sy = np.sign(b[i] - b[j]), np.sign(f[i] - f[j]), np.sign(y[i] - y[j])
        n["pairs"] += len(i)
        n["base_ties"] += int((sb == 0).sum())
        n["full_ties"] += int((sf == 0).sum())
        kinds = {"tie": (sb == 0) & (sf != 0), "swap": sb * sf < 0}
        kinds["all"] = kinds["tie"] | kinds["swap"]
        for name, m in kinds.items():
            m = m & (sy != 0)
            n[name] += int(m.sum())
            if m.any():
                share[name][d] = float((sf[m] == sy[m]).mean())
    return {"share": share, "n": n}


# ── News features ────────────────────────────────────────────────────────────

def news_features(arts: sr.Articles | None, as_of: datetime) -> dict[str, float | None]:
    """At `as_of`: articles in the last 48 h, their mean tone (0 without news), and log ratio to the usual 48 h."""
    if arts is None:
        return {"n": 0.0, "tone": None, "strength": 0.0, "unusual": 0.0, "ratio": 0.0}
    t = as_of.timestamp()
    lo, hi = (bisect.bisect_left(arts.ts, t - h * 3600) for h in (sr.WINDOW_H, 0))
    idx = [i for i in range(lo, hi) if arts.detected[i] <= t]
    start = bisect.bisect_left(arts.ts, t - (sr.WINDOW_H + BASE_DAYS * 24) * 3600)
    usual = (lo - start) * sr.WINDOW_H / (BASE_DAYS * 24)
    tone = float(np.mean([arts.sent[i] for i in idx])) if idx else None
    return {"n": float(len(idx)), "tone": tone, "strength": abs(tone or 0.0),
            "unusual": float(np.log((len(idx) + 1) / (usual + 1))), "ratio": len(idx) / max(usual, 0.5)}


class Moves:
    """SPY-adjusted moves around a rec, from the report's own bars."""

    def __init__(self, bars: sr.Bars):
        self.b = bars
        self.i = {d: n for n, d in enumerate(bars.cal)}
        self._daily: dict[str, list[float | None]] = {}

    def daily(self, t: str) -> list[float | None]:
        if t not in self._daily:
            cal, out = self.b.cal, [None]
            for a, b in zip(cal, cal[1:]):
                x, m = self.b.ret(t, a, "close", b), self.b.ret("SPY", a, "close", b)
                out.append(None if x is None or m is None else x - m)
            self._daily[t] = out
        return self._daily[t]

    def usual(self, r: sr.Rec) -> float | None:
        i = self.i.get(r.date)
        if i is None:
            return None
        v = [abs(x) for x in self.daily(r.ticker)[max(0, i - VOL_DAYS):i] if x is not None]
        m = float(np.mean(v)) if len(v) >= MIN_VOL_DAYS else 0.0
        return m or None

    def today(self, r: sr.Rec) -> float | None:
        u = self.usual(r)
        x = self.daily(r.ticker)[self.i[r.date]] if u else None
        return None if x is None else abs(x) / u

    def size(self, r: sr.Rec, k: int) -> float | None:
        u, x = self.usual(r), sr._val(r, "open", k, "spy")
        return None if u is None or x is None else abs(x) / u

    def before(self, r: sr.Rec) -> float | None:
        """Close two sessions before the rec date -> open of the session after it, minus SPY."""
        i = self.i.get(r.date)
        if i is None or i < 2 or i + 1 >= len(self.b.cal):
            return None
        d0, d1, v = self.b.cal[i - 2], self.b.cal[i + 1], []
        for t in (r.ticker, "SPY"):
            p0, p1 = self.b._px(t, d0, "close"), self.b._px(t, d1, "open")
            if not p0 or not p1:
                return None
            v.append(p1 / p0 - 1)
        return v[0] - v[1]


def tone_gap(recs: list[sr.Rec], tone: dict[int, float | None], y: Callable[[sr.Rec], float | None], sign: int,
             halves: tuple[set[date], set[date]], block: int) -> dict[str, Any]:
    """Per date: names whose tone passes the bar in `sign`'s direction minus the day's others, signed by `sign`."""
    by: dict[date, tuple[list[float], list[float]]] = defaultdict(lambda: ([], []))
    n = 0
    for r in recs:
        v = y(r)
        if v is None:
            continue
        hit = sign * (tone[r.id] or 0.0) > rt.THRESHOLD
        n += hit
        by[r.date][0 if hit else 1].append(v)
    s = {d: sign * (float(np.mean(a)) - float(np.mean(b))) for d, (a, b) in sorted(by.items()) if a and b}
    return {**summary(s, halves, block), "n": n, "ci": sr.block_bootstrap_ci(s.values(), block)}


# ── The review ───────────────────────────────────────────────────────────────

def review(recs: list[sr.Rec], bars: sr.Bars, pts: dict[int, dict[str, float]], conviction: dict[int, float | None],
           arts: dict[str, sr.Articles]) -> dict[str, Any]:
    """recs must already carry their forward returns."""
    halves = rt.split(recs)
    out: dict[str, Any] = {"recs": len(recs), "dates": len({r.date for r in recs})}
    fwd = {k: (lambda r, k=k: sr._val(r, "open", k, "spy")) for k in sr.HORIZONS}
    total = {i: clamp(sum(p.values())) for i, p in pts.items()}
    known = [i for i, c in conviction.items() if c is not None]
    out["rebuilt"] = (sum(1 for i in known if abs(total[i] - conviction[i]) <= 1), len(known))

    tot = {k: ic_series(recs, total, fwd[k]) for k in sr.HORIZONS}
    out["S1"] = {k: summary(tot[k], halves, k) for k in sr.HORIZONS}
    bands = ((60, 101, "60 and over (strong buy)"), (30, 60, "30 to 59 (buy)"), (-15, 30, "-15 to 29 (hold)"),
             (-30, -15, "-30 to -16 (sell)"), (-101, -30, "below -30 (strong sell)"))
    day: dict[int, dict[date, list[float]]] = {k: defaultdict(list) for k in sr.HORIZONS}
    for r in recs:
        for k in sr.HORIZONS:
            if (y := fwd[k](r)) is not None:
                day[k][r.date].append(y)
    out["bands"] = []
    for lo, hi, label in bands:
        sel = [r for r in recs if lo <= total[r.id] < hi]
        v = {k: [y - float(np.mean(day[k][r.date])) for r in sel if (y := fwd[k](r)) is not None] for k in sr.HORIZONS}
        out["bands"].append((label, len(sel), {k: float(np.mean(x)) if x else None for k, x in v.items()}))

    out["S2"] = {}
    for f in FAMILIES:
        own = {i: p[f] for i, p in pts.items()}
        without = {i: clamp(sum(p.values()) - p[f]) for i, p in pts.items()}
        o = {"n": sum(1 for v in own.values() if v), "mean_abs": float(np.mean([abs(v) for v in own.values()])),
             "own": {k: summary(ic_series(recs, own, fwd[k]), halves, k) for k in sr.HORIZONS},
             "adds": {k: summary(minus(tot[k], ic_series(recs, without, fwd[k])), halves, k) for k in sr.HORIZONS}}
        o["own_verdict"] = grade(o["own"][K])
        o["adds_verdict"] = grade(o["adds"][K], "HELPS", "NO MEASURABLE EFFECT", "HURTS")
        out["S2"][f] = o

    no_news = {i: clamp(sum(p.values()) - p["news_tone"]) for i, p in pts.items()}
    out["S3"] = {}
    for k in sr.HORIZONS:
        p = pair_test(recs, no_news, total, k)
        out["S3"][k] = {"n": p["n"], **{name: {**summary(s, halves, k), "ci": sr.block_bootstrap_ci(s.values(), k)}
                                        for name, s in p["share"].items()}}
    a = out["S3"][K]["all"]
    out["S3_verdict"] = ("NOT ENOUGH DATA" if a["dates"] < sr.MIN_DATES or any(a[p] is None for p in PARTS) else
                         "RIGHT" if a["ci"][0] > 0.5 and a["first"] > 0.5 and a["second"] > 0.5 else
                         "NO BETTER THAN A COIN")

    vote = {i: one_vote(p) for i, p in pts.items()}
    vs = {k: ic_series(recs, vote, fwd[k]) for k in sr.HORIZONS}
    out["S4"] = {"ic": {k: summary(vs[k], halves, k) for k in sr.HORIZONS},
                 "vs": {k: summary(minus(vs[k], tot[k]), halves, k) for k in sr.HORIZONS}}
    out["S4_verdict"] = grade(out["S4"]["ic"][K]), grade(out["S4"]["vs"][K], "BETTER", "NO MEASURABLE DIFFERENCE", "WORSE")

    mv = Moves(bars)
    feat = {r.id: news_features(arts.get(r.ticker), r.gen) for r in recs}
    col = {c: {i: f[c] for i, f in feat.items()} for c in ("tone", "strength", "unusual")}
    out["news_days"] = sum(1 for f in feat.values() if f["n"])
    out["N1"] = {c: {k: summary(ic_series(recs, col[c], lambda r, k=k: mv.size(r, k), mv.today), halves, k)
                     for k in sr.HORIZONS} for c in ("unusual", "strength")}
    out["N2"] = {}
    for sign, label in ((1, "positive"), (-1, "negative")):
        b = tone_gap(recs, col["tone"], mv.before, sign, halves, 3)
        af = {k: tone_gap(recs, col["tone"], fwd[k], sign, halves, k) for k in sr.HORIZONS}
        ok = b["ci"] and af[K]["ci"] and min(b["dates"], af[K]["dates"]) >= sr.MIN_DATES
        out["N2"][label] = {"before": b, "after": af, "verdict": "NOT ENOUGH DATA" if not ok else
                            "ALREADY PRICED" if b["ci"][0] > 0 and af[K]["ci"][0] <= 0 else "NOT SHOWN"}
    busy = {i: (f["tone"] if f["n"] >= UNUSUAL_MIN and f["ratio"] >= UNUSUAL_RATIO else None) for i, f in feat.items()}
    out["busy"] = sum(1 for v in busy.values() if v is not None)
    out["N3"] = {"unusual": {k: summary(ic_series(recs, col["unusual"], fwd[k]), halves, k) for k in sr.HORIZONS},
                 "tone_busy": {k: summary(ic_series(recs, busy, fwd[k]), halves, k) for k in sr.HORIZONS}}
    return out


# ── Text ─────────────────────────────────────────────────────────────────────

def _f(x: float | None, fmt: str = "+.3f") -> str:
    return "n/a" if x is None else format(x, fmt)


def _m(m: dict[str, Any]) -> str:
    return f"{_f(m['whole'])} (t {_f(m['t'], '+.1f')}; halves {_f(m['first'])} / {_f(m['second'])})"


def _short(ms: dict[int, dict[str, Any]]) -> str:
    return "; ".join(f"T+{k} {_f(m['whole'])} (t {_f(m['t'], '+.1f')})" for k, m in ms.items() if k != K)


def _gap(g: dict[str, Any]) -> str:
    ci = g["ci"]
    return f"{sr._bp(g['whole']).strip()} bp " + (f"[{sr._bp(ci[0]).strip()}, {sr._bp(ci[1]).strip()}]" if ci else "[n/a]")


def format_report(r: dict[str, Any]) -> list[str]:
    ok, n = r["rebuilt"]
    L = ["Score review (services/score_review.py; read-only; measured on one period, not advice)",
         f"  {r['recs']} recs on {r['dates']} dates; the score rebuilt from its stored signals matches the stored one on "
         f"{ok} of {n}. Returns: next open to close of T+k minus SPY. IC: daily rank correlation.",
         f"S1 TOTAL SCORE: T+5 IC {_m(r['S1'][K])} -> {grade(r['S1'][K])}. {_short(r['S1'])}",
         "  by score band, return minus the day's average rec, bp at T+1 / T+5 / T+20:"]
    for label, cnt, v in r["bands"]:
        L.append(f"    {label:<26} n {cnt:>5}  " + " / ".join(sr._bp(v[k]).strip() for k in sr.HORIZONS))
    L.append("S2 FAMILIES at T+5: the family's own points; then what it adds to the total (IC with it minus without it)")
    for f, o in r["S2"].items():
        L.append(f"  {f:<13} on {o['n']:>5} recs, avg |{o['mean_abs']:.1f}| pts: own IC {_m(o['own'][K])} -> {o['own_verdict']}")
        L.append(f"  {'':<13} adds {_m(o['adds'][K])} -> {o['adds_verdict']}; own {_short(o['own'])}")
    s = r["S3"][K]
    c = s["n"]
    L.append(f"S3 NEWS AND RESOLUTION: same-day pairs with equal scores {100 * c['base_ties'] / max(1, c['pairs']):.1f}% without the news "
             f"tone points, {100 * c['full_ties'] / max(1, c['pairs']):.1f}% with them")
    for k in sr.HORIZONS:
        x = r["S3"][k]
        bits = []
        for name, tag in (("tie", "ties broken"), ("swap", "orders reversed"), ("all", "both")):
            m = x[name]
            bits.append(f"{tag} {_f(m['whole'], '.1%')}" + (f" [{m['ci'][0]:.1%}, {m['ci'][1]:.1%}]" if m["ci"] else "")
                        + f" of {x['n'][name]}")
        L.append(f"  T+{k:<2} news favours the better name: " + "; ".join(bits)
                 + f"; halves {_f(x['all']['first'], '.1%')} / {_f(x['all']['second'], '.1%')}")
    L.append(f"  -> {r['S3_verdict']}")
    L.append(f"S4 ONE VOTE PER FAMILY: T+5 IC {_m(r['S4']['ic'][K])} -> {r['S4_verdict'][0]}; minus the current score "
             f"{_m(r['S4']['vs'][K])} -> {r['S4_verdict'][1]}. {_short(r['S4']['ic'])}")
    L.append(f"N1 SIZE OF THE MOVE, given the size of the rec day's move ({r['news_days']} rec days with news naming the company)")
    for name, tag in (("unusual", "unusual amount of news"), ("strength", "strength of tone")):
        L.append(f"  {tag}: T+5 {_m(r['N1'][name][K])} -> {grade(r['N1'][name][K])}. {_short(r['N1'][name])}")
    L.append("N2 ALREADY MOVED: tone's direction, against the same day's other names")
    for label, o in r["N2"].items():
        L.append(f"  {label} tone (n {o['before']['n']}): before the entry {_gap(o['before'])}; after it "
                 + ", ".join(f"T+{k} {_gap(o['after'][k])}" for k in sr.HORIZONS) + f" -> {o['verdict']}")
    L.append("N3 UNUSUAL NEWS AND DIRECTION")
    L.append(f"  unusual amount: T+5 {_m(r['N3']['unusual'][K])} -> {grade(r['N3']['unusual'][K])}. {_short(r['N3']['unusual'])}")
    L.append(f"  tone on unusual days only (n {r['busy']}): T+5 {_m(r['N3']['tone_busy'][K])} -> "
             f"{grade(r['N3']['tone_busy'][K])}. {_short(r['N3']['tone_busy'])}")
    for f in ("news_sector", "geopolitical"):
        o = r["S2"][f]
        L.append(f"N4 {f}: own points {o['own_verdict']}, in the total {o['adds_verdict']}")
    L.append("Caveats: one period of about six months; about 20 verdicts, so one can pass by chance; returns of stocks, not "
             "of options; the names are the engine's own watchlist; a PASS must be confirmed on new data.")
    return L


def run(days: int = sr.DEFAULT_DAYS, url: str | None = None, today: date | None = None) -> dict[str, Any]:
    from db.models import Recommendation
    today = today or datetime.now(sr.ET).date()
    since = today - timedelta(days=days)
    R = Recommendation.__table__
    engine = sr.make_engine(url)
    try:
        recs, bars, outcomes, _ = sr.load(engine, days, today)
        if not recs or not bars.cal:
            raise RuntimeError("no recommendations or no SPY bars")
        pts: dict[int, dict[str, float]] = {}
        conviction: dict[int, float | None] = {}
        ids = {r.id for r in recs}
        with engine.connect() as conn:
            q = select(R.c.id, R.c.signals, R.c.conviction_score).where(R.c.recommendation_date >= since)
            for rid, sig, c in conn.execution_options(stream_results=True, yield_per=sr.STREAM_ROWS).execute(q):
                if rid in ids:
                    pts[rid], conviction[rid] = points_by_family(sig), None if c is None else float(c)
        recs = [r for r in recs if r.id in pts]
        links, _ = rt.load_links(engine, {r.ticker for r in recs}, since - timedelta(days=BASE_DAYS + 2), today)
    finally:
        engine.dispose()
    sr.forward_returns(recs, bars, outcomes)
    return review(recs, bars, pts, conviction, links["named"])


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"score review: stopped at the {sr.TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None, today: date | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.score_review", description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=sr.DEFAULT_DAYS)
    args = ap.parse_args(argv)
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(sr.TIME_LIMIT_S)
    try:
        print("\n".join(format_report(run(args.days, url, today))), flush=True)
        return 0
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - one masked line for the public log
        print(f"score review failed: {type(exc).__name__}: {sr._mask(str(exc))}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
