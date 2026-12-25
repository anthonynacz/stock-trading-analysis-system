"""Are Vela's data sources right, complete and on time? (read-only)

    python -m services.source_audit

Step 2 of the options review: stored rows (SELECTs only) and, for the SAMPLE names recommended most often lately, live
GET requests to Yahoo, Finnhub and FMP compared with each other. News and quote delay are measured elsewhere
(finbert_review, news_link_retest, radar.source_compare). Bars fixed on 2026-12-25 before any result was seen; a check
with fewer than MIN_N cases says NOT ENOUGH DATA:

EARNINGS  E1 the date the engine would use (EarningsCalendarService.get_catalyst_window: the earliest stored date from ten
             days ago on) against the date at least two of FMP, Yahoo and Finnhub agree on (+-1 day): within a day, 95%.
          E2 stored past dates (10-400 days ago) without a reported EPS although the name has one within 45 days: dates that
             moved and were never removed. At most 2% of past rows.
          E3 the last report's timing (before / after the market) stored and equal to Yahoo's: 90%.
RATINGS   R1 Yahoo's upgrades and downgrades of the last 90 days that are stored (same firm, +-3 days): 80%.
          R2 stored ratings of the last 90 days that carry a price target: 50% (Yahoo publishes them).
          R3 ratings with a real publication date: no blank firm and not dated at the second they were detected: 98%.
          R4 upgrades and downgrades that some recommendation run (10:00, 16:30 ET, weekdays) could still see inside its
             window (analyst_tracker.is_recent) once detected: 95%.
INSIDER   I1 FMP's open-market purchases and sales of the last 30 days that the engine's test ("P" / "S" exactly)
             recognises: 95%.
PRICES    P1 the price stored with a recommendation lies inside that day's range (+-0.5%): 98%.
          P2 stored daily closes against Yahoo's, last 20 sessions, within 0.2%: 99%.
OPTIONS   V1 implied vol captured at 15:00 against the chain snapshot at 15:40 the same day, within 10%: 90%.
          V2 names recommended on a day that have an implied vol reading that day, last 20 sessions: 90%.
          F1 option volumes read at 09:35 that are NOT the previous close's numbers again (within 2%): 90%.
Prints counts and percentages only, never a key or an error's address: the deploy log is public.
"""
from __future__ import annotations

import argparse
import logging
import re
import signal as _signal
import sys
import time as _time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sqlalchemy import select

from radar import calendar_nyse as nyse
from services import signal_report as sr
from services.analyst_tracker import is_recent
from utils.data_sources import insider_side

SAMPLE = 40
MIN_N = 30
DAYS = 90
TIME_LIMIT_S = 600
ET = ZoneInfo("America/New_York")
RUNS = (time(10, 0), time(16, 30))
BARS = {"E1": .95, "E2": .98, "E3": .90, "R1": .80, "R2": .50, "R3": .98, "R4": .95, "I1": .95, "P1": .98, "P2": .99,
        "V1": .90, "V2": .90, "F1": .90}
TEXT = {
    "E1": "next earnings date the engine would use is right", "E2": "past earnings dates that really happened",
    "E3": "before / after the market known and right", "R1": "upgrades and downgrades we have",
    "R2": "ratings with a price target", "R3": "ratings with a real firm and date",
    "R4": "upgrades and downgrades seen by a recommendation run", "I1": "insider purchases and sales recognised",
    "P1": "recommendation price inside the day's range", "P2": "daily closes equal to Yahoo's",
    "V1": "implied vol at 15:00 agrees with 15:40", "V2": "recommended names with an implied vol that day",
    "F1": "morning option volumes that are new"}


class Tally:
    def __init__(self) -> None:
        self.n: Counter = Counter()
        self.ok: Counter = Counter()

    def add(self, key: str, ok: bool) -> None:
        self.n[key] += 1
        self.ok[key] += bool(ok)

    def result(self, key: str) -> dict[str, Any]:
        n, ok = self.n[key], self.ok[key]
        share = ok / n if n else None
        return {"n": n, "ok": ok, "share": share,
                "verdict": "NOT ENOUGH DATA" if n < MIN_N else "OK" if share >= BARS[key] else "PROBLEM"}


# ── Pure rules ───────────────────────────────────────────────────────────────

_FIRM_NOISE = re.compile(r"\b(securities|capital|markets?|research|partners|group|bank|co|inc|llc|and|the|of|company)\b|[^a-z0-9 ]")


def same_firm(a: str, b: str) -> bool:
    """"RBC Capital" = "RBC Capital Markets", "B of A Securities" = "BofA"."""
    def norm(x: str) -> str:
        x = x.lower().replace("b of a", "bofa").replace("bank of america", "bofa").replace(".", "")
        return _FIRM_NOISE.sub(" ", x).strip()
    x, y = norm(a), norm(b)
    if not x or not y:
        return a.strip().lower() == b.strip().lower() and bool(a.strip())
    return x.split()[0] == y.split()[0]


def agreed_date(dates: list[date | None]) -> date | None:
    """The date two independent sources share within a day (the earlier of the pair)."""
    have = sorted(d for d in dates if d)
    return next((a for a, b in zip(have, have[1:]) if (b - a).days <= 1), None)


def engine_pick(stored: list[date], today: date) -> date | None:
    return min((d for d in stored if d >= today - timedelta(days=10)), default=None)


def session_of(at: datetime) -> str | None:
    t = at.time()
    return "BMO" if time(0, 0) < t < time(9, 30) else "AMC" if t >= time(16, 0) else None


def seen_by_a_run(published: datetime, detected: datetime) -> bool:
    d = detected.astimezone(ET).date()
    for i in range(8):
        day = d + timedelta(days=i)
        if day.weekday() < 5:
            for t in RUNS:
                run = datetime.combine(day, t, ET)
                if run >= detected:
                    return is_recent(published, detected, run)         # later runs see less
    return False


# ── Stored rows ──────────────────────────────────────────────────────────────

def stored_checks(engine, today: date, T: Tally, info: dict) -> dict[str, Any]:
    from db.models import (AnalystRating, EarningsCalendar, IvDaily, OptionsSnapshot, QuantChainSnapshot, QuantDailyBar,
                           Recommendation)
    from quant.iv import cm30_from_snapshots
    E, A, V = EarningsCalendar.__table__.c, AnalystRating.__table__.c, IvDaily.__table__.c
    B, R, O, Q = QuantDailyBar.__table__.c, Recommendation.__table__.c, OptionsSnapshot.__table__.c, QuantChainSnapshot.__table__.c
    since = today - timedelta(days=DAYS)
    start = datetime.combine(since, time(0), timezone.utc)
    with engine.connect() as c:
        earn: dict[str, list] = defaultdict(list)
        for t, d, tm, act in c.execute(select(E.ticker, E.earnings_date, E.earnings_time, E.actual_eps)):
            earn[t].append((d, tm, act is not None))
        ratings = [(t, f or "", k if src != "yahoo" else "SHOWN", sr._utc(p), sr._utc(dt), pt is not None)
                   for t, f, k, p, dt, pt, src in c.execute(
            select(A.ticker, A.analyst_firm, A.rating_type, A.published_at, A.detected_at, A.new_pt, A.source)
            .where(A.published_at >= start))]
        recs = [(t, d, float(p) if p else None, s) for t, d, p, s in c.execute(
            select(R.ticker, R.recommendation_date, R.current_price, R.signals).where(R.recommendation_date >= since))]
        bars = {(t, d): (h, l, x) for t, d, h, l, x in c.execute(
            select(B.ticker, B.bar_date, B.high, B.low, B.close).where(B.bar_date >= since))}
        iv = {(t, d): float(x) for t, d, x in c.execute(select(V.ticker, V.day, V.iv30).where(V.day >= since, V.iv30.is_not(None)))}
        snaps: dict[tuple, list[dict]] = defaultdict(list)
        for t, d, at, exp, x in c.execute(select(Q.ticker, Q.snapshot_date, Q.snapshot_at, Q.expiry, Q.atm_iv)
                                          .where(Q.snapshot_date >= since)):
            snaps[(t, d)].append({"snapshot_at": sr._utc(at), "expiry": exp, "atm_iv": x})
        vols: dict[str, list] = defaultdict(list)
        for t, at, cv, pv in c.execute(select(O.ticker, O.snapshot_time, O.total_call_volume, O.total_put_volume)
                                       .where(O.snapshot_time >= start).order_by(O.snapshot_time)):
            vols[t].append((sr._utc(at).astimezone(ET), (cv or 0) + (pv or 0)))

    for t, rows in earn.items():
        real = [d for d, _, done in rows if done]
        for d, _, done in rows:
            if 10 <= (today - d).days <= 400:
                if done:
                    T.add("E2", True)
                elif any(abs((x - d).days) <= 45 for x in real):
                    T.add("E2", False)
                else:
                    info["past earnings dates with no result at all"] += 1
    for t, f, kind, p, dt, has_pt in ratings:
        T.add("R2", has_pt)
        fake = not f.strip() or abs((dt - p).total_seconds()) < 5
        T.add("R3", not fake)
        if kind == "TIER_CHANGE" and not fake and (dt - p).days < 7:          # older ones came with a name's first fetch
            T.add("R4", seen_by_a_run(p, dt))
            info[f"upgrades and downgrades first seen {min(5, (dt.astimezone(ET).date() - p.date()).days)} day(s) after their date"] += 1
    names = Counter()
    for t, d, px, signals in recs:
        names[t] += 1
        for name in {s for s in sr.parse_signals(signals if isinstance(signals, list) else (signals or {}).get("signals"))}:
            if name.startswith("Insider"):
                info[f"recommendations with '{name}'"] += 1
        b = bars.get((t, d))
        if b and px and 0.5 < px / b[2] < 2:                                   # a later split rescales the bars
            T.add("P1", b[1] * 0.995 <= px <= b[0] * 1.005)
    for key, x in iv.items():
        cm = cm30_from_snapshots(snaps[key], 0.045) if key in snaps else None
        if cm and cm.get("iv"):
            T.add("V1", abs(x / cm["iv"] - 1) <= 0.10)
    last20 = sorted({d for t, d in bars})[-20:]
    for t, d, _, _ in recs:
        if d in last20:
            T.add("V2", (t, d) in iv)
            if (t, d) not in iv:
                info["no implied vol: " + ("half day" if d in nyse.EARLY_CLOSES else "other day")] += 1
    for t, rows in vols.items():
        for (a0, v0), (a1, v1) in zip(rows, rows[1:]):
            if a0.time() >= time(16, 0) and time(9, 30) <= a1.time() <= time(10, 0) and 0 < (a1.date() - a0.date()).days <= 4 and v0:
                T.add("F1", abs(v1 / v0 - 1) > 0.02)
    return {"names": [t for t, _ in names.most_common(SAMPLE)], "earn": earn, "ratings": ratings, "bars": bars, "last20": last20}


# ── Live answers ─────────────────────────────────────────────────────────────

def live_fetchers() -> dict[str, Callable[[str], dict]]:
    """One function per provider, each returning plain values; run in its own thread so providers do not wait on each other."""
    import yfinance as yf
    from utils.data_sources import DataSourceClient
    logging.disable(logging.CRITICAL)                         # an HTTP error's text holds the key
    client = DataSourceClient()

    def yahoo(t: str) -> dict:
        x, out = yf.Ticker(t), {}
        _time.sleep(1.0)
        rows = x.get_earnings_dates(limit=8)
        col = "Reported EPS"
        out["earnings"] = [] if rows is None else [(i.to_pydatetime(), bool(v == v and v is not None)) for i, v in rows[col].items()]
        _time.sleep(1.0)
        g = x.upgrades_downgrades
        out["grades"] = [] if g is None else [(i.to_pydatetime().date(), str(r["Firm"]), str(r["Action"])) for i, r in g.head(60).iterrows()]
        _time.sleep(1.0)
        h = x.history(period="2mo", auto_adjust=False)
        out["closes"] = {i.date(): float(v) for i, v in h["Close"].items()}
        return out

    def finnhub(t: str) -> dict:
        _time.sleep(1.1)
        today = datetime.now(ET).date()
        r = client._finnhub_get("/api/v1/calendar/earnings", {"symbol": t, "from": today.isoformat(),
                                                              "to": (today + timedelta(days=120)).isoformat()})
        return {"next": min((date.fromisoformat(x["date"]) for x in r.get("earningsCalendar") or [] if x.get("date")), default=None)}

    def fmp(t: str) -> dict:
        today = datetime.now(ET).date()
        r = client._fmp_get(f"/api/v3/historical/earning_calendar/{t}")
        nxt = [date.fromisoformat(x["date"][:10]) for x in r if x.get("date")]
        trades = client._fmp_get("/api/v4/insider-trading", {"symbol": t, "limit": 50})
        cut = (today - timedelta(days=30)).isoformat()
        return {"next": min((d for d in nxt if d >= today), default=None),
                "insider": [str(x.get("transactionType") or "") for x in trades if (x.get("transactionDate") or "") >= cut]}
    return {"yahoo": yahoo, "finnhub": finnhub, "fmp": fmp}


def ask(fetchers: dict[str, Callable], names: list[str], info: dict) -> dict[str, dict[str, dict]]:
    def loop(name: str) -> dict[str, dict]:
        out, failed = {}, 0
        for t in names:
            try:
                out[t] = fetchers[name](t)
                failed = 0
            except Exception as exc:  # noqa: BLE001 - the type only: the text can hold a key
                info[f"{name} failed: {type(exc).__name__}"] += 1
                failed += 1
                if failed >= 6:                               # blocked: stop asking
                    info[f"{name}: gave up after 6 failures in a row"] += 1
                    break
        return out
    with ThreadPoolExecutor(len(fetchers)) as ex:
        return dict(zip(fetchers, ex.map(loop, fetchers)))


def live_checks(live: dict[str, dict[str, dict]], st: dict[str, Any], today: date, T: Tally, info: dict) -> None:
    y, fh, fm = (live.get(k, {}) for k in ("yahoo", "finnhub", "fmp"))
    by_name: dict[str, list] = defaultdict(list)
    for r in st["ratings"]:
        by_name[r[0]].append(r)
    for t in st["names"]:
        reports = [(a.astimezone(ET), done) for a, done in y.get(t, {}).get("earnings", [])]
        ahead = min((a.date() for a, done in reports if not done and a.date() >= today), default=None)
        truth = agreed_date([ahead, fh.get(t, {}).get("next"), fm.get(t, {}).get("next")])
        stored = st["earn"].get(t, [])
        if truth:
            pick = engine_pick([d for d, _, _ in stored], today)
            ok = pick is not None and abs((pick - truth).days) <= 1
            T.add("E1", ok)
            if not ok:
                info["E1 wrong: " + ("no date stored" if pick is None else "a past date wins" if pick < today else
                                     "too early" if pick < truth else "too late")] += 1
        done = [a for a, d in reports if d]
        if done and session_of(max(done)):
            row = [tm for d, tm, _ in stored if abs((d - max(done).date()).days) <= 1]
            T.add("E3", bool(row) and row[0] == session_of(max(done)))
            info["E3 timing blank"] += not row or not row[0]
        for d, firm, action in y.get(t, {}).get("grades", []):
            if action in ("up", "down") and 3 < (today - d).days <= DAYS - 3:
                T.add("R1", any(same_firm(firm, r[1]) and abs((r[3].date() - d).days) <= 3 for r in by_name[t]))
        for kind in fm.get(t, {}).get("insider", []):
            if kind.upper().startswith(("P", "S")):
                T.add("I1", insider_side(kind) is not None)
                info[f"FMP insider label '{kind[:20]}'"] += 1
        for d, px in y.get(t, {}).get("closes", {}).items():
            b = st["bars"].get((t, d))
            if b and d in st["last20"] and d < today:
                T.add("P2", abs(b[2] / px - 1) <= 0.002)


# ── Report ───────────────────────────────────────────────────────────────────

def run(url: str | None = None, fetchers: dict[str, Callable] | None = None, today: date | None = None) -> dict[str, Any]:
    today = today or datetime.now(ET).date()
    T, info = Tally(), Counter()
    engine = sr.make_engine(url)
    try:
        st = stored_checks(engine, today, T, info)
    finally:
        engine.dispose()
    live = ask(fetchers if fetchers is not None else live_fetchers(), st["names"], info)
    live_checks(live, st, today, T, info)
    return {"today": today, "names": len(st["names"]), "answers": {k: len(v) for k, v in live.items()},
            "checks": {k: T.result(k) for k in BARS}, "info": {k: v for k, v in sorted(info.items()) if v}}


def format_report(r: dict[str, Any]) -> list[str]:
    L = ["Source audit (services/source_audit.py; read-only)",
         f"  {r['names']} names checked live, answers {r['answers']}; stored rows of the last {DAYS} days, as of {r['today']}"]
    for k, c in r["checks"].items():
        share = "  n/a " if c["share"] is None else f"{100 * c['share']:5.1f}%"
        L.append(f"  {k} {share} of {c['n']:>6} (bar {100 * BARS[k]:.0f}%) {c['verdict']:<16} {TEXT[k]}")
    L += ["Details:"] + [f"  {k}: {v}" for k, v in r["info"].items()]
    L.append("Caveats: Yahoo is a reference, not the truth; live checks cover the names recommended most often; "
             "firms are matched by their first word.")
    return L


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"source audit: stopped at the {TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None, fetchers: dict[str, Callable] | None = None) -> int:
    argparse.ArgumentParser(prog="python -m services.source_audit", description=__doc__.splitlines()[0]).parse_args(argv)
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(TIME_LIMIT_S)
    t0 = _time.monotonic()
    try:
        print("\n".join(format_report(run(url, fetchers))), flush=True)
        print(f"(ran in {_time.monotonic() - t0:.0f} s)", flush=True)
        return 0
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - the type only: the text can hold a key
        print(f"source audit failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
