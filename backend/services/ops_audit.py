"""Do the scheduled jobs run on time, and is the server healthy enough? (read-only)

    python -m services.ops_audit

Steps 3 and 7 of the options review. SELECTs on the run logs of the last SESSIONS trading days, the host's memory, disk and
load, and GET requests to this backend's own pages. Pass marks fixed on 2026-12-29 before any result was seen; a check with
fewer than MIN_N cases says NOT ENOUGH DATA:

JOBS    J1 scheduled phases (services/scheduler.py) that started within 2 minutes of their time and succeeded: 98%.
        J2 days on which the 10:00 signals were finished by 10:20: 95%.
        J3 days on which the 09:35 options and 09:45 news runs had finished when the 10:00 signals started: 95%.
RADAR   R1 five-minute scans (first one at open + 10 minutes, through the close) that exist and did not fail: 98%.
        R2 those scans whose result was saved within 170 s of the bar's end, when the fast refresh starts: 95%.
ALERTS  A1 alerts of the last 30 days that reached Discord (the other channel only writes a log line): 95%.
PAGES   P1 the data behind each page answered without an error in under 2 s, second request of two: 95%.
Prints counts, times and sizes only, never a name, a ticker, an address or an error's text: the deploy log is public.
"""
from __future__ import annotations

import argparse
import logging
import shutil
import sys
import time as _time
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, Callable

from sqlalchemy import func, select, text

from radar import calendar_nyse as nyse
from services import signal_report as sr

SESSIONS = 20
MIN_N = 10
ALERT_DAYS = 30
EARLY_S, LATE_S = 5, 120
READY_BY = time(10, 20)
SCAN_SAVED_S = 170
SLOW_S = 2.0
STUCK_AFTER = timedelta(hours=3)
ET = nyse.ET
# (phase, ET start) of every weekday job in services/scheduler.py that runs through run_pipeline_phase
SLOTS = [("watchlist", time(5, 30)), ("ratings", time(6, 0)), ("news", time(6, 30)), ("earnings", time(7, 0)),
         ("options", time(9, 35)), ("news", time(9, 45)), ("recommendations", time(10, 0)), ("industries", time(10, 45)),
         ("ratings", time(11, 0)), ("ratings", time(14, 0)), ("options", time(16, 15)), ("recommendations", time(16, 30)),
         ("news", time(16, 45)), ("earnings", time(17, 0)), ("industries", time(17, 15))]
PAGES = ["/scoreboard", "/positions", "/earnings", "/analyst-changes", "/news?mode=followed&limit=200", "/news/breaking",
         "/recommendations", "/watchlist", "/radar", "/quant/vol", "/industries", "/status", "/schedule/runs"]
BARS = {"J1": .98, "J2": .95, "J3": .95, "R1": .98, "R2": .95, "A1": .95, "P1": .95}
TEXT = {"J1": "scheduled jobs that started on time and succeeded", "J2": "days the 10:00 signals were ready by 10:20",
        "J3": "days the options and news were in before the signals", "R1": "radar scans that ran",
        "R2": "radar scans saved before the fast refresh", "A1": "alerts that reached Discord",
        "P1": "page requests that answered in under 2 s"}


def _utc(t: datetime | None) -> datetime | None:
    return t.replace(tzinfo=timezone.utc) if t is not None and t.tzinfo is None else t


def _at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=ET)


def check(key: str, oks: list[bool]) -> dict[str, Any]:
    n, ok = len(oks), sum(oks)
    share = ok / n if n else None
    verdict = "NOT ENOUGH DATA" if n < MIN_N else "OK" if share >= BARS[key] else "PROBLEM"
    return {"n": n, "ok": ok, "share": share, "verdict": verdict}


def sessions(now: datetime, n: int = SESSIONS) -> list[date]:
    """The last n finished trading days, oldest first."""
    return sorted(s.day for s in nyse.previous_sessions(now.astimezone(ET).date(), n))


def job_checks(rows: list[tuple], days: list[date]) -> tuple[dict[str, dict], Counter]:
    """rows: (phase, status, started, finished) of the global runs."""
    by: dict[tuple[str, date], list[tuple]] = defaultdict(list)
    for phase, status, a, b in rows:
        by[(phase, a.astimezone(ET).date())].append((a, b, status))

    def slot(phase: str, d: date, t: time):
        lo, hi = _at(d, t) - timedelta(seconds=EARLY_S), _at(d, t) + timedelta(seconds=LATE_S)
        return next((r for r in sorted(by[(phase, d)], key=lambda r: r[0]) if lo <= r[0] <= hi), None)

    j1, j2, j3, info = [], [], [], Counter()
    for d in days:
        for phase, t in SLOTS:
            r = slot(phase, d, t)
            j1.append(bool(r and r[2] == "SUCCESS"))
            if not j1[-1]:
                info[f"{phase} {t:%H:%M} " + ("did not start on time" if r is None else "ended " + r[2].lower())] += 1
        rec, opt, news = (slot(p, d, t) for p, t in (("recommendations", time(10, 0)), ("options", time(9, 35)), ("news", time(9, 45))))
        j2.append(bool(rec and rec[1] and rec[2] == "SUCCESS" and rec[1] <= _at(d, READY_BY)))
        j3.append(bool(rec and all(r and r[1] and r[1] <= rec[0] for r in (opt, news))))
    return {"J1": check("J1", j1), "J2": check("J2", j2), "J3": check("J3", j3)}, info


def radar_checks(rows: list[tuple], days: list[date]) -> tuple[dict[str, dict], list[float], Counter]:
    """rows: (tick, status, written) of the scan log."""
    saved: dict[datetime, float] = {}
    for tick, status, written in rows:
        if status in ("error", "closed") or written is None:
            continue
        lag = (written - tick).total_seconds()
        saved[tick] = min(lag, saved.get(tick, lag))
    ran, quick, lags, info = [], [], [], Counter()
    for d in days:
        s = nyse.session_for(d)
        t, end = _at(d, time(9, 40)), _at(d, time(13, 0) if d in nyse.EARLY_CLOSES else time(16, 0))
        if s is None:
            continue
        missed = 0
        while t <= end:
            lag = saved.get(t.astimezone(timezone.utc))
            ran.append(lag is not None)
            missed += lag is None
            if lag is not None:
                lags.append(lag)
                quick.append(lag <= SCAN_SAVED_S)
            t += timedelta(minutes=5)
        if missed:
            info["days with a missed radar scan"] += 1
    return {"R1": check("R1", ran), "R2": check("R2", quick)}, lags, info


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def durations(rows: list[tuple]) -> list[tuple[str, int, float, float, float]]:
    by: dict[str, list[float]] = defaultdict(list)
    for phase, status, a, b in rows:
        if status == "SUCCESS" and b is not None:
            by[phase].append((b - a).total_seconds())
    return sorted(((p, len(v), median(v), pct(v, .95), max(v)) for p, v in by.items()), key=lambda r: -r[4])


def http_get(path: str) -> tuple[int, float, int]:
    t0 = _time.monotonic()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:8000/api{path}", timeout=30) as r:
            size = len(r.read())
            return r.status, _time.monotonic() - t0, size
    except Exception as exc:  # noqa: BLE001 - the code only
        return int(getattr(exc, "code", 0) or 0), _time.monotonic() - t0, 0


def page_checks(get: Callable[[str], tuple[int, float, int]]) -> tuple[dict, list[tuple]]:
    out, oks = [], []
    for p in PAGES:
        first, again = get(p), get(p)
        out.append((p.split("?")[0], again[0], first[1], again[1], again[2]))
        oks.append(again[0] == 200 and again[1] < SLOW_S)
    return check("P1", oks), out


def host() -> dict[str, Any]:
    out: dict[str, Any] = {}
    try:
        mem = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines()) if v.split()}
        out["memory"] = (mem["MemTotal"] / 2**20, mem["MemAvailable"] / 2**20)
        out["swap used"] = (mem["SwapTotal"] - mem["SwapFree"]) / 2**20
        out["load"] = Path("/proc/loadavg").read_text().split()[:3]
        out["processors"] = Path("/proc/cpuinfo").read_text().count("processor\t")
    except (OSError, KeyError, ValueError):
        pass
    d = shutil.disk_usage("/")
    out["disk"] = (d.total / 2**30, d.free / 2**30)
    return out


def database(conn) -> dict[str, Any]:  # noqa: ANN001
    if conn.dialect.name != "postgresql":
        return {}
    size = conn.execute(text("SELECT pg_database_size(current_database())")).scalar()
    tables = conn.execute(text("SELECT relname, pg_total_relation_size(relid), n_live_tup FROM pg_stat_user_tables "
                               "ORDER BY 2 DESC LIMIT 12")).all()
    version = str(conn.execute(text("SELECT current_setting('server_version')")).scalar()).split()[0]
    return {"size": size, "tables": [tuple(t) for t in tables], "version": version}


def run(url: str | None = None, get: Callable | None = None, now: datetime | None = None) -> dict[str, Any]:
    from db.models import AlertLog, MarketdataBudget, PipelineRunLog, RadarRuntime, RadarScanLog, Recommendation
    now = now or datetime.now(timezone.utc)
    days = sessions(now)
    since = _at(days[0], time(0, 0)).astimezone(timezone.utc)
    P, S, A, R = PipelineRunLog.__table__, RadarScanLog.__table__, AlertLog.__table__, Recommendation.__table__
    engine = sr.make_engine(url)
    info: Counter = Counter()
    try:
        with engine.connect() as c:
            log = [(p, s, _utc(a), _utc(b), e) for p, s, a, b, e in c.execute(
                select(P.c.phase, P.c.status, P.c.started_at, P.c.finished_at, P.c.error_message).where(
                    P.c.started_at >= since, P.c.user_id.is_(None)))]
            oldest, total = c.execute(select(func.min(P.c.started_at), func.count()).select_from(P)).one()
            scans = [(_utc(t), s, _utc(w)) for t, s, w in c.execute(
                select(S.c.tick, S.c.status, S.c.written_at).where(S.c.tick >= since))]
            alerts = c.execute(select(A.c.alert_type, A.c.delivery_channel, A.c.delivered).where(
                A.c.fired_at >= now - timedelta(days=ALERT_DAYS))).all()
            rec_days = [r[0] for r in c.execute(select(R.c.recommendation_date).where(
                R.c.recommendation_date >= days[0] - timedelta(days=70)).distinct())]
            budget = c.execute(select(MarketdataBudget.__table__.c.state)).scalars().all()
            feed = c.execute(select(RadarRuntime.__table__.c.option_feed)).scalars().all()
            db = database(c)
    finally:
        engine.dispose()
    rows = [r[:4] for r in log]
    checks, more = job_checks(rows, days)
    info.update(more)
    radar, lags, more = radar_checks(scans, days)
    checks.update(radar)
    info.update(more)
    checks["A1"] = check("A1", [ch == "discord" and bool(ok) for _, ch, ok in alerts])
    for kind, ch, ok in alerts:
        info[f"alert {kind}: " + ("Discord" if ch == "discord" and ok else "Discord refused" if ch == "discord" else "log line only")] += 1
    for phase, status, a, b, err in log:
        if status == "FAILED":
            info[f"failed: {phase} ({(err or '?').split(':', 1)[0].split()[0][:40]})"] += 1
        if status == "RUNNING" and now - a > STUCK_AFTER:
            info[f"never finished: {phase}"] += 1
    for d in sorted(rec_days):
        if not nyse.is_trading_day(d):
            info["days with signals although the market was closed"] += 1
    checks["P1"], pages = page_checks(get or http_get)
    credits = [int(((s or {}).get("day") or s or {}).get("credits_used") or 0) for s in [*budget, *feed]]
    return {"days": days, "checks": checks, "info": dict(sorted(info.items())), "durations": durations(rows), "lags": lags,
            "pages": pages, "host": host(), "db": db, "log": (total, _utc(oldest)), "credits": credits}


def format_report(r: dict[str, Any]) -> list[str]:
    L = ["Operations audit (services/ops_audit.py; read-only)",
         f"  {len(r['days'])} trading days, {r['days'][0]} to {r['days'][-1]}; times are New York"]
    for k in BARS:
        c = r["checks"][k]
        share = "  n/a " if c["share"] is None else f"{100 * c['share']:5.1f}%"
        L.append(f"  {k} {share} of {c['n']:>5} (bar {100 * BARS[k]:.0f}%) {c['verdict']:<16} {TEXT[k]}")
    L.append("Seconds per finished run: job, runs, median, 95th percentile, longest")
    L += [f"  {p:<18} {n:>4} {m:>7.0f} {q:>7.0f} {x:>7.0f}" for p, n, m, q, x in r["durations"]]
    if r["lags"]:
        L.append(f"Radar scan saved after the bar's end: median {median(r['lags']):.0f} s, 95th percentile "
                 f"{pct(r['lags'], .95):.0f} s, longest {max(r['lags']):.0f} s")
    L.append("Pages: status, first request, second request, kB")
    L += [f"  {p:<18} {s} {a:>6.2f} s {b:>6.2f} s {k / 1024:>7.0f}" for p, s, a, b, k in r["pages"]]
    h = r["host"]
    if "memory" in h:
        L.append(f"Host: {h['processors']} processors, load {' '.join(h['load'])}, memory {h['memory'][1]:.1f} of "
                 f"{h['memory'][0]:.1f} GB available, swap used {h['swap used']:.1f} GB")
    L.append(f"Disk: {h['disk'][1]:.0f} of {h['disk'][0]:.0f} GB free")
    if r["db"]:
        L.append(f"Database: {r['db']['size'] / 2**20:.0f} MB, PostgreSQL {r['db']['version']}; largest tables (MB, rows):")
        L += [f"  {n:<28} {b / 2**20:>6.0f} {k:>10}" for n, b, k in r["db"]["tables"]]
    total, oldest = r["log"]
    L.append(f"Run log: {total} rows" + (f" since {oldest.date()}" if oldest else ""))
    L.append(f"MarketData credits in the last saved day, per feed: {r['credits']}")
    L += ["Details:"] + [f"  {k}: {v}" for k, v in r["info"].items()]
    L.append("Caveat: a deploy restarts the jobs' container, so a job due in that minute counts as not started on time.")
    return L


def main(argv: list[str] | None = None, *, url: str | None = None, get: Callable | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.ops_audit", description=__doc__.splitlines()[0])
    ap.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        print("\n".join(format_report(run(url, get))), flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001 - the type only: the text can hold an address
        print(f"operations audit failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
