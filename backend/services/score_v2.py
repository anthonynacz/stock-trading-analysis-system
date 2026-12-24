"""A new score, written down before its data exists, tested only on recommendations dated after 2026-12-24.

    python -m services.score_v2

The live conviction score did not rank stocks (services/score_review.py). Three leads came out of that sample; this
module fixes them as a rule and judges them on new recommendations only. Pre-registration: docs/score-v2-test.md. The
inputs are already stored with every recommendation, so nothing runs live and no recommendation changes. Read-only.

Direction score, -2 to +1 (`direction_score`), one vote per lead:
  flow    the stored options-flow points / 15, clipped to +-1
  drag    -1 when "High Short Interest" or "Stock Already Moved" fired, else 0
Big-move reading (`unusual`): log of (articles naming the company in 48 h + 1) over (the name's usual 48 h + 1).

Tests, all at T+5 from the next session's open, daily rank correlation (IC):
  D   the direction score ranks returns minus SPY, and does so better on average than the live score
  M1  `unusual` ranks the size of the move relative to the name's own usual move, given the size of the rec day's move
  M2  the same against the option market: size of the move over the name's 30-day implied vol of that day. Without M2 a
      bigger move is already in the option price.
Two looks and no others: at the first 60 matured rec dates (t >= 2.8) and, for a test that has not passed, at the first
120 (t >= 2.0), each with the right sign in both halves. Until a look is due the report prints progress and no result,
and a look always uses exactly its first 60 / 120 dates, so running it again cannot change the answer.
Prints aggregates only: the deploy log is public. Measured patterns, not advice.
"""
from __future__ import annotations

import argparse
import signal as _signal
import sys
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select

from services import news_link_retest as rt
from services import score_review as sv
from services import signal_report as sr

START = date(2026, 12, 28)          # the first session after the sample the leads came from; never move it back
K = 5
LOOKS = ((60, 2.8), (120, 2.0))     # (matured rec dates, t bar)
FLOW_CAP = 15.0
DRAGS = ("High Short Interest", "Stock Already Moved")
LOOKBACK_DAYS = 45                  # bars and news before START for the "usual" move and news volume
TESTS = {"D": "direction score ranks returns", "M1": "unusual news ranks the size of the move",
         "M2": "unusual news ranks the size against implied vol"}


def direction_score(families: dict[str, float], names: set[str]) -> float:
    flow = max(-1.0, min(1.0, families["options_flow"] / FLOW_CAP))
    return flow - (1.0 if any(d in names for d in DRAGS) else 0.0)


def matured_dates(recs: list[sr.Rec], bars: sr.Bars) -> list[date]:
    """Session days with recommendations whose T+5 exit exists, in order."""
    cal = set(bars.cal)
    return [d for d in sorted({r.date for r in recs}) if d >= START and d in cal and bars.entry_exit(d, "open", K)]


def evaluate(recs: list[sr.Rec], bars: sr.Bars, pts: dict[int, dict[str, float]], arts: dict[str, sr.Articles],
             iv: dict[tuple[str, date], float], bar: float) -> dict[str, Any]:
    halves = rt.split(recs)
    mv = sv.Moves(bars)

    def ret(r: sr.Rec) -> float | None:
        return sr._val(r, "open", K, "spy")

    def against_iv(r: sr.Rec) -> float | None:
        x, v = sr._val(r, "open", K, "raw"), iv.get((r.ticker, r.date))
        return None if x is None or not v else abs(x) / v

    new = {r.id: direction_score(pts[r.id], set(r.signals)) for r in recs}
    live = {r.id: sv.clamp(sum(pts[r.id].values())) for r in recs}
    unusual = {r.id: sv.news_features(arts.get(r.ticker), r.gen)["unusual"] for r in recs}
    d, base = sv.ic_series(recs, new, ret), sv.ic_series(recs, live, ret)
    m = {"D": sv.summary(d, halves, K), "live": sv.summary(base, halves, K),
         "gap": sv.summary(sv.minus(d, base), halves, K),
         "M1": sv.summary(sv.ic_series(recs, unusual, lambda r: mv.size(r, K), mv.today), halves, K),
         "M2": sv.summary(sv.ic_series(recs, unusual, against_iv, mv.today), halves, K)}
    v = {t: sv.grade(m[t], bar=bar) for t in TESTS}
    if v["D"] == "PASS" and not (m["gap"]["whole"] or 0) > 0:
        v["D"] = "FAIL"
    return {"dates": len({r.date for r in recs}), "recs": len(recs), "bar": bar, "measures": m, "verdicts": v}


def judge(recs: list[sr.Rec], bars: sr.Bars, pts: dict[int, dict[str, float]], arts: dict[str, sr.Articles],
          iv: dict[tuple[str, date], float]) -> dict[str, Any]:
    dates = matured_dates(recs, bars)
    out: dict[str, Any] = {"matured": len(dates), "recs": sum(1 for r in recs if r.date >= START), "looks": []}
    for n, bar in LOOKS:
        if len(dates) >= n:
            keep = set(dates[:n])
            out["looks"].append(evaluate([r for r in recs if r.date in keep], bars, pts, arts, iv, bar))
    if out["looks"]:
        out["final"] = {t: "PASS" if any(x["verdicts"][t] == "PASS" for x in out["looks"]) else
                        "FAIL" if len(out["looks"]) == len(LOOKS) and out["looks"][-1]["verdicts"][t] == "FAIL" else
                        "NOT ENOUGH DATA" if len(out["looks"]) == len(LOOKS) else "OPEN" for t in TESTS}
    return out


def format_report(r: dict[str, Any]) -> list[str]:
    L = ["New score test (services/score_v2.py; docs/score-v2-test.md; read-only; not advice)",
         f"  recommendations from {START}: {r['recs']}; rec dates with a finished 5-day return: {r['matured']}"]
    nxt = next((n for n, _ in LOOKS if r["matured"] < n), None)
    for x in r["looks"]:
        m = x["measures"]
        L.append(f"LOOK AT {x['dates']} DATES ({x['recs']} recs; bar t >= {x['bar']})")
        last = x["dates"] == LOOKS[-1][0]
        for t, label in TESTS.items():
            verdict = x["verdicts"][t] if last or x["verdicts"][t] == "PASS" else "NOT YET"
            L.append(f"  {t:<2} {label}: IC {sv._m(m[t])} on {m[t]['dates']} dates -> {verdict}")
        L.append(f"     live score {sv._m(m['live'])}; new minus live {sv._m(m['gap'])}")
    if r["looks"]:
        L.append("SO FAR: " + "; ".join(f"{t} {v}" for t, v in r["final"].items()))
    if nxt:
        L.append(f"  Next look at {nxt} dates, {nxt - r['matured']} to go. No result is shown before it, on purpose.")
    return L


def run(url: str | None = None, today: date | None = None) -> dict[str, Any]:
    from db.models import IvDaily, Recommendation
    today = today or datetime.now(sr.ET).date()
    since = START - timedelta(days=LOOKBACK_DAYS)
    R, V = Recommendation.__table__, IvDaily.__table__
    engine = sr.make_engine(url)
    try:
        recs, bars, outcomes, _ = sr.load(engine, (today - since).days, today)
        if not bars.cal:
            raise RuntimeError("no SPY bars")
        recs = [r for r in recs if r.date >= START]
        if len(matured_dates(recs, bars)) < LOOKS[0][0]:      # nothing is computed before the first look
            return judge(recs, bars, {}, {}, {})
        with engine.connect() as conn:
            pts = {i: sv.points_by_family(s) for i, s in conn.execute(
                select(R.c.id, R.c.signals).where(R.c.recommendation_date >= START))}
            iv = {(t, date.fromisoformat(d) if isinstance(d, str) else d): float(x) for t, d, x in conn.execute(
                select(V.c.ticker, V.c.day, V.c.iv30).where(V.c.day >= START, V.c.iv30.isnot(None)))}
        recs = [r for r in recs if r.id in pts]
        links, _ = rt.load_links(engine, {r.ticker for r in recs}, since, today)
    finally:
        engine.dispose()
    sr.forward_returns(recs, bars, outcomes)
    return judge(recs, bars, pts, links["named"], iv)


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"new score test: stopped at the {sr.TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None, today: date | None = None) -> int:
    argparse.ArgumentParser(prog="python -m services.score_v2", description=__doc__.splitlines()[0]).parse_args(argv)
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(sr.TIME_LIMIT_S)
    try:
        print("\n".join(format_report(run(url, today))), flush=True)
        return 0
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - one masked line for the public log
        print(f"new score test failed: {type(exc).__name__}: {sr._mask(str(exc))}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
