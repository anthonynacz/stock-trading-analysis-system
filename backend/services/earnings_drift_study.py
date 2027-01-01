"""Do stocks keep moving for weeks after an earnings surprise? Share prices only, vanished companies included.

    python -m services.earnings_drift_study plan | run [--log] | status | report

The step after services/earnings_data_check.py. Options come later, and only if the share move is large enough to pay for them.
Everything below was fixed on 2026-12-27 before any result was seen; do not tune it on the report.

NAMES     FMP's earnings calendar month by month since January 2018, so a company counts while it traded, whatever became of it.
          US-style tickers (up to five letters; five ending in F or Y are foreign shares traded over the counter) and reports
          with an expected revenue of at least MIN_REVENUE for the quarter, a size known before the report. Two share classes
          with the same report count once. Above MAX_SYMBOLS names, a fixed pseudo-random draw by ticker, never by success.
EVENT     A report with an expected and an actual EPS, on a stock that traded at least MIN_TRADED a day over the 20 sessions
          before. No price filter: today's split-adjusted prices would leave out the later winners.
          REACTION SESSION: the report's day when it came before the open, else the next session (also when the time is unknown).
SURPRISE  (actual - expected) / the average size of the two, which no split can distort.
REACTION  the close before to the close of the reaction session, minus SPY. It does not rely on the vendor's expectation,
          which may have been edited after the fact.
BIG       in the top or bottom fifth of the reports of the 100 days before (at least 200 of them), and of that sign.
ENTRY     the open after the reaction session: everything used is known by then. EXIT at the close of the 20th session held.
          A stock that stops trading earlier leaves at its last price. Moves beyond +200% or -95% are taken for data errors.
RETURN    dividends included; "over the others" = minus the average of all events entered that month, "over SPY" = minus SPY.
TESTS     six groups: beat, miss, up, down (reaction), beat and up, miss and down. The sign is turned for the falling ones, so a
          plus always means the move went on. One value a month (at least 5 events), months resampled in blocks of 3.
          Only "strict" (99.5% interval above zero, both halves above zero) counts, because there are six.
OPTIONS   A strict YES goes on to an option test only if the move over SPY and the plain move are both at least OPTION_BAR:
          1% on the stock is about 12% on an at-the-money option of five weeks at 35% volatility, and the monthly study
          lost 6 to 16 points to the buy/sell gap alone.
SEALED    entries from SEAL on are counted, never measured: one clean second look for a rule that passes.
Horizons of 5 and 40 sessions and the heavily traded half are printed for context and have no verdict.
The download costs nothing beyond the FMP plan: at most MAX_REQUESTS a run, 3 a second, about 1 GB, in files on the backup
volume, never the database. It refuses market hours. Aggregates only: the log is public.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import logging
import math
import os
import re
import sys
import threading
import time as _time
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Callable

import numpy as np

from quant.bars import parse_fmp
from radar import calendar_nyse as nyse
from services import contract_replay as cr
from services import news_event_study as ne
from services.earnings_data_check import num, parse_reports

FIRST, LAST, SEAL = date(2018, 1, 1), date(2026, 12, 24), date(2026, 1, 1)
PRICES_FROM = date(2017, 11, 1)
MIN_REVENUE, MIN_TRADED, BIG_TRADED = 500e6, 50e6, 200e6
MAX_SYMBOLS, MAX_REQUESTS, MAX_FAILURES, WORKERS, RPS = 1500, 2500, 40, 3, 3.0
HOLD, HORIZONS = 20, (5, 20, 40)
LOOKBACK, MIN_REPORTS, MIN_EVENTS, BLOCK = 100, 200, 5, 3
OPTION_BAR = 0.01
DEFAULT_DIR = os.path.join(ne.BACKUP_DIR, "earnings-drift")
GROUPS: dict[str, tuple[int, Callable[[dict], bool]]] = {
    "beat": (1, lambda e: e["sur"] == 1), "miss": (-1, lambda e: e["sur"] == -1),
    "up": (1, lambda e: e["rea"] == 1), "down": (-1, lambda e: e["rea"] == -1),
    "beat and up": (1, lambda e: e["sur"] == e["rea"] == 1), "miss and down": (-1, lambda e: e["sur"] == e["rea"] == -1)}


# ── Names and prices (pure) ──────────────────────────────────────────────────

def us_ticker(s: Any) -> bool:
    return bool(re.fullmatch(r"[A-Z]{1,5}", str(s or ""))) and not (len(s) == 5 and s[-1] in "FY")


def months() -> list[tuple[date, date]]:
    out, d = [], FIRST
    while d <= LAST:
        n = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        out.append((d, min(n - timedelta(days=1), LAST)))
        d = n
    return out


def parse_month(body: Any) -> dict:
    """One month of the calendar -> how much came, and the reports that qualify."""
    rows = [r for r in body if isinstance(r, dict)] if isinstance(body, list) else []
    days = sorted(str(r.get("date"))[:10] for r in rows if r.get("date"))
    keep = []
    for r in rows:
        if us_ticker(r.get("symbol")) and (rev := num(r.get("revenueEstimated"))) is not None and rev >= MIN_REVENUE:
            for p in parse_reports([r]):
                keep.append([r["symbol"], p["d"].isoformat(), p["est"], p["eps"], p["when"], rev])
    return {"n": len(rows), "from": days[0] if days else None, "to": days[-1] if days else None, "keep": keep}


def names(cal: dict[str, dict]) -> tuple[dict[str, list[dict]], int]:
    """{ticker: its reports ascending}, one ticker per identical report, and how many tickers there were before the draw."""
    seen: dict[tuple, str] = {}
    rows = sorted((r for m in cal.values() if m for r in m["keep"]), key=lambda r: (len(r[0]), r[0], r[1]))
    by: dict[str, dict[date, dict]] = defaultdict(dict)
    for s, d, est, eps, when, rev in rows:
        if est is None or eps is None or abs(est) + abs(eps) == 0:
            continue
        if seen.setdefault((d, est, eps, rev), s) != s:
            continue
        by[s][date.fromisoformat(d)] = {"d": date.fromisoformat(d), "est": est, "eps": eps, "when": when}
    order = sorted(by, key=lambda s: hashlib.sha256(s.encode()).hexdigest())
    return {s: [by[s][d] for d in sorted(by[s])] for s in sorted(order[:MAX_SYMBOLS])}, len(by)


def pack(body: Any, ticker: str) -> str | None:
    """Daily bars -> days, open and close with dividends, and dollars traded, compressed."""
    b = parse_fmp(ticker, body, PRICES_FROM, LAST)
    if not b:
        return None
    k = [(x["adj_close"] or x["close"]) / x["close"] for x in b]
    a = np.array([[x["bar_date"].toordinal() for x in b], [x["open"] * f for x, f in zip(b, k)], [x["close"] * f for x, f in zip(b, k)],
                  [x["close"] * (x["volume"] or 0) for x in b]], dtype="<f8")
    return base64.b64encode(zlib.compress(a.tobytes())).decode()


def unpack(s: str) -> np.ndarray:
    return np.frombuffer(zlib.decompress(base64.b64decode(s)), dtype="<f8").reshape(4, -1)


# ── Download ─────────────────────────────────────────────────────────────────

class Loader:
    """FMP GETs, 3 a second, capped. Answers are stored, failures are not: a second `run` retries them."""

    def __init__(self, store: cr.Store, fetch: Callable[[str, dict], tuple[int, Any]], sleep: Callable[[float], None] = _time.sleep,
                 now: Callable[[], datetime] | None = None, rps: float = RPS) -> None:
        self.store, self.fetch, self.sleep, self.now = store, fetch, sleep, now or (lambda: datetime.now(nyse.ET))
        self.lock, self.next_at, self.gap = threading.Lock(), 0.0, 1 / rps if rps else 0.0
        self.requests, self.failures, self.stop = 0, 0, None

    def _slot(self) -> bool:
        with self.lock:
            now = self.now()
            if self.requests >= MAX_REQUESTS:
                self.stop = "the request limit of one run is reached"
            elif self.failures >= MAX_FAILURES:
                self.stop = "too many failed requests"
            elif nyse.is_trading_day(now.date()) and (9, 0) <= (now.hour, now.minute) < (18, 30):
                self.stop = "market hours: start again after 18:30 ET"
            if self.stop:
                return False
            self.requests += 1
            t = _time.monotonic()
            wait, self.next_at = max(self.next_at - t, 0.0), max(self.next_at, t) + self.gap
        if wait:
            self.sleep(wait)
        return True

    def get(self, path: str, params: dict) -> tuple[bool, Any]:
        for attempt in range(3):
            if not self._slot():
                return False, None
            try:
                status, body = self.fetch(path, params)
            except Exception:  # noqa: BLE001 - network: retry, never print the text
                status, body = 0, None
            if status == 200:
                return True, body
            if status in (401, 402, 403):
                self.stop = f"FMP refuses this request (HTTP {status})"
                return False, None
            if status == 404:
                return True, None
            self.sleep(3.0 * (attempt + 1))
        with self.lock:
            self.failures += 1
        return False, None

    def run(self, name: str, jobs: dict[str, tuple[str, dict]], parse: Callable[[str, Any], Any]) -> None:
        have = self.store.read(name)
        todo = [k for k in jobs if k not in have]

        def one(k: str) -> None:
            ok, body = self.get(*jobs[k])
            if ok:
                v = parse(k, body)
                with self.lock:
                    self.store.add(name, k, v)
        with ThreadPoolExecutor(WORKERS) as ex:
            for i in range(0, len(todo), 60):
                list(ex.map(one, todo[i:i + 60]))
                print(f"{ne._iso()} {name} {min(i + 60, len(todo))}/{len(todo)}, failed {self.failures}", flush=True)
                if self.stop:
                    raise ne.Stop(self.stop)
        if self.failures:
            raise ne.Stop(f"{self.failures} requests failed: start again to retry them")


def month_jobs() -> dict[str, tuple[str, dict]]:
    return {a.isoformat(): ("/earning_calendar", {"from": a.isoformat(), "to": b.isoformat()}) for a, b in months()}


def price_jobs(tickers: list[str]) -> dict[str, tuple[str, dict]]:
    return {t: (f"/historical-price-full/{t}", {"from": PRICES_FROM.isoformat(), "to": LAST.isoformat()}) for t in ["SPY", *tickers]}


def stage_run(store: cr.Store, fetch: Callable, **kw: Any) -> None:
    dl = Loader(store, fetch, **kw)
    dl.run("calendar", month_jobs(), lambda k, b: parse_month(b))
    tickers, _ = names(store.read("calendar"))
    dl.run("prices", price_jobs(list(tickers)), lambda k, b: pack(b, k))


def progress(cal: dict, prices: dict) -> tuple[bool, str]:
    jobs = month_jobs()
    line = f"  calendar months {sum(k in cal for k in jobs)}/{len(jobs)}"
    if any(k not in cal for k in jobs):
        return False, line + "; prices come after the calendar"
    pj = price_jobs(list(names(cal)[0]))
    left = sum(k not in prices for k in pj)
    return left <= 0.01 * len(pj) and prices.get("SPY") is not None, f"{line}, price histories {len(pj) - left}/{len(pj)}"


# ── Events (pure) ────────────────────────────────────────────────────────────

def events_of(reports: list[dict], a: np.ndarray, spy: np.ndarray, left: Counter) -> list[dict]:
    """The usable reports of one stock; the forward returns are filled for unsealed entries only."""
    out, day, sday = [], a[0], spy[0]
    for r in reports:
        i = int(np.searchsorted(sday, r["d"].toordinal(), "left" if r["when"] == "bmo" else "right"))   # SPY index of the reaction
        if i < 1 or i + 1 >= len(sday):
            left["too new"] += 1
            continue
        j = int(np.searchsorted(day, sday[i]))
        if j >= len(day) or day[j] != sday[i] or j < 21 or day[j - 1] != sday[i - 1]:
            left["no price around the report"] += 1
            continue
        traded = float(a[3][j - 21:j - 1].mean())
        if traded < MIN_TRADED:
            left["too little traded"] += 1
            continue
        if j + 1 >= len(day) or day[j + 1] != sday[i + 1]:
            left["no price at the entry"] += 1
            continue
        e = {"at": int(sday[i]), "entry": date.fromordinal(int(sday[i + 1])), "traded": traded, "gone": False,
             "surprise": (r["eps"] - r["est"]) / ((abs(r["eps"]) + abs(r["est"])) / 2),
             "reaction": a[2][j] / a[2][j - 1] - spy[2][i] / spy[2][i - 1]}
        if e["entry"] < SEAL:
            for h in HORIZONS:
                end = sday[min(i + h, len(sday) - 1)]
                x = int(np.searchsorted(day, end, "right")) - 1
                e[f"r{h}"] = float(a[2][x] / a[1][j + 1] - 1)
                e[f"s{h}"] = float(spy[2][min(i + h, len(sday) - 1)] / spy[1][i + 1] - 1)
                e["gone"] |= h == HOLD and x == len(day) - 1 and day[x] < end
            if any(not -0.95 <= e[f"r{h}"] <= 2.0 for h in HORIZONS):
                left["move taken for a data error"] += 1
                continue
        out.append(e)
    return out


def mark_big(ev: list[dict]) -> None:
    """sur / rea: 1 or -1 for the top or bottom fifth of the reports of the LOOKBACK days before, 0 between, None without them."""
    ev.sort(key=lambda e: e["at"])
    at = np.array([e["at"] for e in ev])
    for src, dst in (("surprise", "sur"), ("reaction", "rea")):
        v = np.array([e[src] for e in ev])
        for e in ev:
            lo, hi = np.searchsorted(at, e["at"] - LOOKBACK), np.searchsorted(at, e["at"])      # earlier days only
            if hi - lo < MIN_REPORTS:
                e[dst] = None
                continue
            p20, p80 = np.percentile(v[lo:hi], [20, 80])
            e[dst] = 1 if e[src] >= max(p80, 1e-9) else -1 if e[src] <= min(p20, -1e-9) else 0


def monthly(ev: list[dict], pick: Callable[[dict], bool], value: Callable[[dict], float], over_others: bool) -> dict[date, float]:
    by: dict[date, list[dict]] = defaultdict(list)
    for e in ev:
        by[e["entry"].replace(day=1)].append(e)
    out = {}
    for m, x in sorted(by.items()):
        g = [value(e) for e in x if pick(e)]
        if len(g) >= MIN_EVENTS:
            out[m] = float(np.mean(g)) - (float(np.mean([value(e) for e in x])) if over_others else 0.0)
    return out


def measure(cal: dict, prices: dict) -> dict[str, Any]:
    by, before = names(cal)
    spy, left, ev, gone = unpack(prices["SPY"]), Counter(), [], 0
    for t, reports in by.items():
        if not prices.get(t):
            left["no prices at all"] += len(reports)
            continue
        a = unpack(prices[t])
        gone += a[0][-1] < spy[0][-1] - 30
        ev += events_of(reports, a, spy, left)
    mark_big(ev)
    ready = [e for e in ev if e["sur"] is not None]
    return {"events": [e for e in ready if e["entry"] < SEAL], "sealed": sum(e["entry"] >= SEAL for e in ready), "left": left,
            "names": len(by), "before": before, "gone": int(gone), "warmup": len(ev) - len(ready)}


# ── Report ───────────────────────────────────────────────────────────────────

def _p(x: float | None) -> str:
    return "n/a" if x is None or not math.isfinite(x) else f"{100 * x:+.2f}%"


def _mean(v: Any) -> float | None:
    v = list(v)
    return float(np.mean(v)) if v else None


def format_report(m: dict[str, Any]) -> list[str]:
    ev = m["events"]
    out = ["Drift after earnings surprises (services/earnings_drift_study.py; share prices only, measured, not advice)",
           f"  {m['names']:,} names of {m['before']:,} that qualify, {m['gone']:,} of them no longer trading; {len(ev):,} events measured"
           + (f", entries {min(e['entry'] for e in ev)} to {max(e['entry'] for e in ev)}" if ev else "")
           + f"; {m['sealed']:,} from {SEAL} on stay sealed",
           "  events a year: " + ", ".join(f"{y} {n:,}" for y, n in sorted(Counter(e["entry"].year for e in ev).items()))
           + f"; stopped trading while held: {sum(e['gone'] for e in ev)}",
           f"  all events, {HOLD} sessions: {_p(_mean(e[f'r{HOLD}'] for e in ev))}, over SPY {_p(_mean(e[f'r{HOLD}'] - e[f's{HOLD}'] for e in ev))}",
           f"TESTS  ({HOLD} sessions from the next open; plus = the move went on; per month, over the others)"]
    passed = []
    for name, (sign, pick) in GROUPS.items():
        g = [e for e in ev if pick(e)]
        j = cr.judge(monthly(ev, pick, lambda e: sign * e[f"r{HOLD}"], True), BLOCK)
        over = _mean(monthly(ev, pick, lambda e: sign * (e[f"r{HOLD}"] - e[f"s{HOLD}"]), False).values())
        plain = _mean(monthly(ev, pick, lambda e: sign * e[f"r{HOLD}"], False).values())
        ci = f" [{_p(j['ci'][0])}, {_p(j['ci'][1])}]" if j["ci"] else ""
        out.append(f"  {name}: {_p(j['mean'])}{ci} over {j['days']} months; halves {_p(j['first'])} / {_p(j['second'])}; over SPY {_p(over)},"
                   f" plain {_p(plain)}; {len(g):,} events, {_mean(sign * e[f'r{HOLD}'] > 0 for e in g) or 0:.0%} right"
                   f" -> {j['verdict']}{' (strict)' if j['strict'] else ''}")
        if j["verdict"] == "YES" and j["strict"]:
            big = min(over or 0, plain or 0) >= OPTION_BAR
            passed.append(f"{name}: the move goes on, and it is {'large enough to test with options' if big else 'too small to pay for options'}")
    out.append("OPTIONS  " + ("; ".join(passed) if passed else "no group passed: no option test"))
    out.append("CONTEXT  (over the others, per month; no verdicts)")
    for name, (sign, pick) in GROUPS.items():
        h = ", ".join(f"{n} sessions {_p(_mean(monthly(ev, pick, lambda e: sign * e[f'r{n}'], True).values()))}" for n in HORIZONS)  # noqa: B023
        large = [e for e in ev if e["traded"] >= BIG_TRADED]
        out.append(f"  {name}: {h}; heavily traded only {_p(_mean(monthly(large, pick, lambda e: sign * e[f'r{HOLD}'], True).values()))}"  # noqa: B023
                   f" ({sum(pick(e) for e in large):,} events)")
    out.append(f"LEFT OUT  first {LOOKBACK} days, needed to rank: {m['warmup']:,}; " + "; ".join(f"{k}: {v:,}" for k, v in m["left"].most_common()))
    out.append("Caveats: expectations are the vendor's stored ones and may have been edited later; the size limit is in reported currency;"
               " trading costs are not taken off; months with few reports weigh as much as busy ones.")
    return out


def status_lines(store: cr.Store) -> list[str]:
    st = store.state()
    status = st.get("status", "never started")
    if status == "running" and not store.locked_by_other():
        status = "interrupted: start again to resume"
    return [f"earnings drift: {status}" + (f"; {st['message']}" if st.get("message") else "")]


def http_fetch() -> Callable[[str, dict], tuple[int, Any]]:
    from radar.fetch import HttpTransport
    key = os.environ.get("FMP_API_KEY", "").strip()
    if not key:
        raise ne.Stop("FMP_API_KEY is not set in this container")
    tx = HttpTransport(fmp_key=key, use="studies")                       # the key travels in a header, never in an address
    return lambda path, params: tx.fmp(path, params, 60.0)


def main(argv: list[str] | None = None, *, fetch: Callable | None = None, **kw: Any) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.earnings_drift_study", description=(__doc__ or "").splitlines()[0])
    ap.add_argument("stage", choices=["plan", "run", "status", "report"])
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--log", action="store_true", help="run: write output to log.txt (detached)")
    a = ap.parse_args(argv)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    store = cr.Store(a.dir)
    try:
        if a.stage == "status":
            print("\n".join([*status_lines(store), progress(store.read("calendar"), store.read("prices"))[1]]))
        elif a.stage == "plan":
            if store.locked_by_other():
                raise ne.Stop("already running (earnings-drift-report shows its progress)")
            fetch or http_fetch()
            print(f"earnings drift: {len(month_jobs())} months of reports, then prices of at most {MAX_SYMBOLS:,} names; at most "
                  f"{MAX_REQUESTS:,} FMP requests, no extra cost")
        elif a.stage == "report":
            cal, prices = store.read("calendar"), store.read("prices")
            done, line = progress(cal, prices)
            print("\n".join([*status_lines(store), line]))
            if not done or store.locked_by_other():
                print("  no results before the download is complete")
            else:
                short = [k for k, v in cal.items() if not v or v["n"] < 500]
                print(f"  calendar rows a month: {min(v['n'] for v in cal.values()):,} to {max(v['n'] for v in cal.values()):,}; "
                      f"months that look cut short: {', '.join(sorted(short)) or 'none'}")
                print("\n".join(format_report(measure(cal, prices))), flush=True)
        else:
            store.init()
            if a.log:
                sys.stdout = sys.stderr = open(store.log_path, "a", buffering=1, encoding="utf-8")
            ne._be_nice()
            with store.lock():
                store.set_state(status="running", message="")
                try:
                    stage_run(store, fetch or http_fetch(), **kw)
                    store.set_state(status="finished", message="")
                except ne.Stop as e:
                    store.set_state(status="stopped", message=str(e))
                    raise
                except Exception as e:  # noqa: BLE001 - the type only
                    store.set_state(status="failed", message=type(e).__name__)
                    raise
        return 0
    except ne.Stop as e:
        print(f"earnings drift: {e}", flush=True)
        return 3
    except Exception as e:  # noqa: BLE001 - one line for the public log
        print(f"earnings drift failed: {type(e).__name__}", flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
