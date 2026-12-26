"""Is the data good enough to test the drift after earnings surprises? (read-only)

    python -m services.earnings_data_check

The next idea after the monthly study (services/monthly_study.py): do stocks keep moving for weeks after a report that beats
or misses expectations? That test needs years of exact report dates, what analysts expected, and companies that no longer
trade. This asks the current FMP plan for all three, Yahoo for a second opinion, and stored daily bars for a third. It
measures the data only: no return after a report is computed or printed. Bars fixed on 2026-12-26 before any answer was
seen; a check with fewer than MIN_N cases says NOT ENOUGH DATA:

HISTORY   H1 quarterly reports since January 2018 that FMP has for 40 large companies listed all that time, against four
             a year: 95%.
          H2 those reports with both an expected and a reported EPS: 95%.
DATES     D1 FMP's report date within a day of Yahoo's: 95%.
          D2 before or after the market known: 90%. If it fails, a test can still enter one session later.
          D3 the busiest of the seven sessions around the report (stored volume) is the report day or the next one: 80%
             (2 in 7, 29%, by luck). Needs neither vendor's word.
EXPECTED  X1 beat or miss is the same at both vendors, where either puts the surprise at 2 cents or more: 90%.
             Neither vendor says when an expectation was recorded, so agreement is the best evidence available; the lag of
             FMP's `updatedFromDate` behind the report is printed without a bar.
GONE      G1 companies bought or failed since 2018 (GONE) with daily prices up to their last days: 80%.
          G2 those with at least 6 of their last 8 reports carrying both EPS figures: 80%.
Prints counts and percentages only, never a key or an error's address: the deploy log is public.
"""
from __future__ import annotations

import argparse
import logging
import signal as _signal
import sys
import time as _time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

import numpy as np
from sqlalchemy import func, select

from services import signal_report as sr
from services.source_audit import session_of

ET = ZoneInfo("America/New_York")
SINCE = date(2018, 1, 1)
MIN_N = 15
TIME_LIMIT_S = 420
NAMES = ("AAPL MSFT NVDA AMZN META GOOGL TSLA AMD INTC MU AVGO QCOM NFLX CRM ADBE ORCL JPM BAC GS WFC C V MA UNH JNJ PFE LLY "
         "MRK XOM CVX COP CAT BA GE DIS NKE WMT COST HD MCD").split()
# Ticker and last trading day (public record), chosen before asking: takeovers, and three failures.
GONE = {"TWTR": date(2022, 10, 27), "ATVI": date(2023, 10, 13), "XLNX": date(2022, 2, 11), "CERN": date(2022, 6, 7),
        "CTXS": date(2022, 9, 29), "VMW": date(2023, 11, 21), "SGEN": date(2023, 12, 13), "PXD": date(2024, 5, 2),
        "SPLK": date(2024, 3, 15), "MXIM": date(2021, 8, 25), "ALXN": date(2021, 7, 20), "CELG": date(2019, 11, 20),
        "TIF": date(2021, 1, 6), "WORK": date(2021, 7, 20), "NLSN": date(2022, 10, 11), "ETFC": date(2020, 10, 1),
        "RTN": date(2020, 4, 2), "SIVB": date(2023, 3, 9), "FRC": date(2023, 4, 28), "BBBY": date(2023, 5, 2)}
BARS = {"H1": .95, "H2": .95, "D1": .95, "D2": .90, "D3": .80, "X1": .90, "G1": .80, "G2": .80}
TEXT = {"H1": "past reports FMP has", "H2": "reports with expected and reported EPS", "D1": "report date agrees with Yahoo",
        "D2": "before / after the market known", "D3": "busiest session is the report's", "X1": "beat or miss agrees with Yahoo",
        "G1": "vanished companies with prices to the end", "G2": "vanished companies with their last reports"}


def num(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if np.isfinite(v) else None


def parse_reports(body: Any) -> list[dict]:
    """FMP historical earning_calendar -> one dict per report date, ascending."""
    out = {}
    for r in body if isinstance(body, list) else []:
        try:
            d = date.fromisoformat(str(r.get("date"))[:10])
        except (ValueError, AttributeError):
            continue
        try:
            updated = date.fromisoformat(str(r.get("updatedFromDate"))[:10])
        except ValueError:
            updated = None
        when = str(r.get("time") or "").lower()
        out[d] = {"d": d, "est": num(r.get("epsEstimated")), "eps": num(r.get("eps")),
                  "when": when if when in ("bmo", "amc") else None, "updated": updated}
    return [out[d] for d in sorted(out)]


def expected_reports(today: date) -> int:
    """Four a year between SINCE and 60 days ago (the newest may still be ahead)."""
    return int((today - timedelta(days=60) - SINCE).days / 365.25 * 4)


def busiest_is_report(d: date, bars: list[tuple[date, float]]) -> bool | None:
    """bars: (day, volume) ascending. Is the busiest of the 3 sessions before the report, its own and the 3 after the
    report day's or the next one's? None without all seven."""
    days = [b[0] for b in bars]
    i = int(np.searchsorted(days, d))
    if i < 3 or i + 3 >= len(bars) or (days[i] - d).days > 4 or (days[i + 3] - days[i - 3]).days > 14:
        return None
    return int(np.argmax([v for _, v in bars[i - 3:i + 4]])) in (3, 4)


class Counts:
    def __init__(self) -> None:
        self.ok, self.n, self.info = Counter(), Counter(), Counter()

    def add(self, k: str, ok: bool, n: int = 1) -> None:
        self.ok[k] += int(ok)
        self.n[k] += n


def check(fmp: dict[str, list[dict]], yahoo: dict[str, list[tuple]], bars: dict[str, list], gone: dict[str, dict], today: date
          ) -> tuple[Counts, list[int]]:
    """yahoo: (date, estimate, eps) per name; gone: {"days": [dates with a price], "reports": parsed} per name."""
    T, lags, want = Counts(), [], expected_reports(today)
    for t, reports in fmp.items():
        past = [r for r in reports if SINCE <= r["d"] <= today - timedelta(days=60)]
        T.ok["H1"] += min(len(past), want)
        T.n["H1"] += want
        T.info["more reports than quarters"] += max(len(past) - want - 1, 0)
        for r in past:
            T.add("H2", r["est"] is not None and r["eps"] is not None)
            T.add("D2", r["when"] is not None)
            if (b := busiest_is_report(r["d"], bars.get(t, []))) is not None:
                T.add("D3", b)
            if r["updated"]:
                lags.append((r["updated"] - r["d"]).days)
            near = min(yahoo.get(t, []), key=lambda y: abs((y[0] - r["d"]).days), default=None)
            if near is None or abs((near[0] - r["d"]).days) > 45:
                T.info["reports Yahoo does not have"] += t in yahoo
                continue
            T.add("D1", abs((near[0] - r["d"]).days) <= 1)
            if None not in (r["est"], r["eps"], near[1], near[2]):
                a, b = r["eps"] - r["est"], near[2] - near[1]
                if max(abs(a), abs(b)) >= 0.0199:
                    T.add("X1", (a > 0) == (b > 0) and a != 0 and b != 0)
    for t, g in gone.items():
        last = GONE[t]
        near = [d for d in g["days"] if last - timedelta(days=400) <= d <= last + timedelta(days=5)]
        T.add("G1", len(near) >= 200 and (last - max(near)).days <= 10)
        reports = [r for r in g["reports"] if last - timedelta(days=760) <= r["d"] <= last][-8:]
        T.add("G2", sum(r["est"] is not None and r["eps"] is not None for r in reports) >= 6)
    return T, lags


def status_of(exc: Exception) -> str:
    code = getattr(getattr(exc, "response", None), "status_code", None)
    return f"HTTP {code}" if code else type(exc).__name__               # never the text: it can hold the key


def live(info: Counter) -> dict[str, Any]:
    from utils.data_sources import DataSourceClient
    client = DataSourceClient()

    def get(what: str, path: str, params: dict | None = None) -> Any:
        _time.sleep(0.35)                                               # at most 3 a second
        try:
            return client._fmp_get(path, params)
        except Exception as exc:  # noqa: BLE001
            info[f"FMP {what}: {status_of(exc)}"] += 1
            return None

    def ask_fmp() -> dict[str, Any]:
        out: dict[str, Any] = {"fmp": {}, "gone": {}, "lists": {}}
        for t in NAMES:
            if (b := get("report history", f"/api/v3/historical/earning_calendar/{t}")) is not None:
                out["fmp"][t] = parse_reports(b)
        for t, last in GONE.items():
            p = get("prices of vanished companies", f"/api/v3/historical-price-full/{t}",
                    {"from": (last - timedelta(days=400)).isoformat(), "to": (last + timedelta(days=5)).isoformat()})
            r = get("reports of vanished companies", f"/api/v3/historical/earning_calendar/{t}")
            rows = p.get("historical") or [] if isinstance(p, dict) else []
            out["gone"][t] = {"days": [date.fromisoformat(x["date"][:10]) for x in rows if num(x.get("close"))],
                              "reports": parse_reports(r)}
        for name, path in (("old", "/api/v3/delisted-companies"), ("new", "/stable/delisted-companies")):
            pages = []
            for page in (0, 1, 10, 50):
                b = get(f"list of delisted companies ({name} address)", path, {"page": page})
                if not isinstance(b, list) or not b:
                    break
                pages.append((page, len(b), min(str(x.get("delistedDate"))[:10] for x in b)))
            out["lists"][name] = pages
        b = get("calendar of one past month", "/api/v3/earning_calendar", {"from": "2019-07-15", "to": "2019-08-14"})
        out["month"] = b if isinstance(b, list) else []
        return out

    def ask_yahoo() -> dict[str, list[tuple]]:
        import yfinance as yf
        out, failed = {}, 0
        for t in NAMES:
            _time.sleep(1.0)
            try:
                rows = yf.Ticker(t).get_earnings_dates(limit=60)
                out[t] = [] if rows is None else [
                    (i.to_pydatetime().astimezone(ET).date(), num(r["EPS Estimate"]), num(r["Reported EPS"]),
                     session_of(i.to_pydatetime().astimezone(ET))) for i, r in rows.iterrows()]
                failed = 0
            except Exception as exc:  # noqa: BLE001
                info[f"Yahoo: {status_of(exc)}"] += 1
                failed += 1
                if failed >= 6:
                    info["Yahoo: gave up after 6 failures in a row"] += 1
                    break
        return out
    with ThreadPoolExecutor(2) as ex:
        a, b = ex.submit(ask_fmp), ex.submit(ask_yahoo)
        return {**a.result(), "yahoo": b.result()}


def stored(engine) -> tuple[dict[str, list], int]:  # noqa: ANN001
    from db.models import QuantDailyBar as Q
    with engine.connect() as c:
        rows = c.execute(select(Q.ticker, Q.bar_date, Q.volume).where(
            Q.ticker.in_(NAMES), Q.bar_date >= SINCE - timedelta(days=20)).order_by(Q.ticker, Q.bar_date)).all()
        firsts = c.execute(select(Q.ticker, func.min(Q.bar_date)).group_by(Q.ticker)).all()
    bars: dict[str, list] = {}
    for t, d, v in rows:
        bars.setdefault(t, []).append((d, float(v or 0)))
    return bars, sum(d <= SINCE + timedelta(days=60) for _, d in firsts)


def report(T: Counts, lags: list[int], a: dict[str, Any], n_long: int, info: Counter) -> list[str]:
    L = ["Earnings data check (services/earnings_data_check.py; measures the data, no trading result)"]
    for k, bar in BARS.items():
        n, share = T.n[k], T.ok[k] / T.n[k] if T.n[k] else 0.0
        verdict = "NOT ENOUGH DATA" if n < MIN_N else "OK" if share >= bar else "FAILS"
        L.append(f"  {k} {TEXT[k]}: {share:.1%} of {n:,} (bar {bar:.0%}) -> {verdict}")
    L.append(f"  answers: FMP {len(a['fmp'])} and Yahoo {len(a['yahoo'])} of {len(NAMES)} names")
    if lags:
        q = np.percentile(lags, [10, 50, 90])
        L.append(f"  FMP's last update of a past report: {q[0]:.0f} / {q[1]:.0f} / {q[2]:.0f} days after it"
                 f" (10% / middle / 90%, n {len(lags):,})")
    y = [r for rows in a["yahoo"].values() for r in rows if len(r) > 3 and SINCE <= r[0]]
    if y:
        L.append(f"  Yahoo's own before / after market time: {np.mean([r[3] is not None for r in y]):.0%} of {len(y):,} reports")
    for name, pages in a["lists"].items():
        L.append(f"  delisted list, {name} address: " + ("no answer" if not pages else "; ".join(
            f"page {p}: {n} rows back to {d}" for p, n, d in pages)))
    month = {str(r.get("symbol")) for r in a["month"]}
    alive = [t for t, d in GONE.items() if d > date(2019, 8, 14) and t != "WORK"]
    L.append(f"  15 July to 14 August 2019 in FMP's calendar: {len(month):,} symbols, {sum(t in month for t in alive)} of the"
             f" {len(alive)} vanished companies that still traded")
    miss = [t for t, g in a["gone"].items() if not g["days"]]
    L.append(f"  vanished companies without any price: {', '.join(miss) or 'none'}")
    L.append(f"  stored stocks and funds with daily prices since early 2018: {n_long:,}")
    L += [f"  {k}: {v}" for k, v in sorted((info + T.info).items())]
    return L


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"earnings data check: stopped at the {TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None, ask: Callable[[Counter], dict] = live,
         today: date | None = None) -> int:
    argparse.ArgumentParser(prog="python -m services.earnings_data_check", description=__doc__.splitlines()[0]).parse_args(argv)
    for name in ("httpx", "httpcore", "yfinance"):
        logging.getLogger(name).setLevel(logging.CRITICAL)              # their lines can hold the key
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(TIME_LIMIT_S)
    t0, info = _time.monotonic(), Counter()
    try:
        bars, n_long = stored(sr.make_engine(url))
        a = ask(info)
        T, lags = check(a["fmp"], a["yahoo"], bars, a["gone"], today or datetime.now(ET).date())
        print("\n".join(report(T, lags, a, n_long, info)), flush=True)
        print(f"(ran in {_time.monotonic() - t0:.0f} s)", flush=True)
        return 0
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"earnings data check failed: {status_of(exc)}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
