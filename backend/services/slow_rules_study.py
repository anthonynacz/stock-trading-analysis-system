"""Do slow trend and momentum rules beat simply holding index funds? Funds since the 1990s, stocks since the end of 2018.

    python -m services.slow_rules_study

The rules are the textbook ones, taken from published research and not from looking at this data. Everything below was fixed on
2026-12-27 before any result was seen; do not tune it on the report.

ACCOUNT   $17,000 (what the owner keeps in funds). Each order costs ORDER_FEE plus VALUE_FEE of its worth (the owner's broker)
          and HALF_GAP for half of the buy/sell gap. Fractional shares. Dividends are reinvested, before any tax. Money out of
          the market earns the 3-month Treasury bill less 0.14% a year, as in a bill fund.
TIMING    decided on the closes of a month's last session, traded at the next session's open, once a month. Names that leave
          are sold and the money is split evenly over the names that enter; what stays is not touched, which saves orders.
RULES     trend S&P       SPY while it closes above the average of its last 10 month-ends, else bills (Faber 2007).
          trend own mix   the same, separately, on half S&P 500 growth (IVW, the index of VOOG with a longer history) and
                          half IWM. The owner holds both; the half-and-half split is an assumption.
          sectors         the 3 strongest of the 9 original sector funds by 12-month return.
          two regions     SPY or EFA, whichever rose more over 12 months, but bills when that is less than bills earned.
          stocks          the 20 strongest stocks by the return from 12 months to 1 month ago, each kept until it leaves the
                          top 40. A stock is eligible while it has a report of the last 130 days with an expected revenue of
                          $500M or more and trades $50M a day: known at the time, vanished companies included (the files of
                          services/earnings_drift_study.py, a random 1,500 of 2,655 names).
          stocks + trend  the same, but bills while SPY is not above its 10-month average.
AGAINST   simply holding SPY, and simply holding half IVW and half IWM, from the same day in the same account.
PASS      BETTER: the monthly difference is above zero at 99.5% (months resampled in blocks of 12) and in both halves. Strict,
          because there are six rules.
          CALMER: a yearly return at most 1 point below, a worst fall at most two thirds as deep (daily closes), both over the
          whole time and in each half, and more return for its swings at 90% (Sharpe ratio, same resampling).
          A rule passes only if it is BETTER or CALMER against SPY and against the own mix. A pass goes on to three months on
          paper, not to money. The stock rules have eight years, one era: a pass there is weaker evidence.
          On 100 simulated markets without any trend the four fund rules passed 2 times in 400.
CONTEXT   the same rules with other common settings, to see whether a result hangs on one number. No verdicts.
Reads the backup volume and asks Yahoo for 15 price histories; writes nothing. Aggregates only: the log is public.
"""
from __future__ import annotations

import argparse
import logging
import signal as _signal
import sys
import time as _time
from datetime import date
from typing import Any, Callable

import numpy as np

from services import contract_replay as cr
from services import earnings_drift_study as ed

ACCOUNT, ORDER_FEE, VALUE_FEE, HALF_GAP, BILL_FEE = 17_000.0, 1.99, 0.0007, 0.0003, 0.0014
END = date(2026, 12, 24)
SECTORS = ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY")
FUNDS = ("SPY", "IVW", "IWM", "EFA", *SECTORS)
MIX = ("IVW", "IWM")
TOP, KEEP, REPORT_AGE, YEAR, MONTH = 20, 40, 130, 252, 21
BLOCK, SEED, REPS, TIME_LIMIT_S = 12, 20261228, 4000, 420
Hold = Callable[[int, tuple[str, ...]], tuple[str, ...]]          # (session of the decision, names held) -> names to hold


class Market:
    """Opens and closes with dividends on one list of sessions; NaN before a name starts, its last price after it ends."""

    def __init__(self, days: np.ndarray, series: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]], bill: np.ndarray) -> None:
        self.days, self.names = days, list(series)
        self.at = {t: k for k, t in enumerate(self.names)}
        n = len(days)
        self.open, self.close = np.full((len(series), n), np.nan), np.full((len(series), n), np.nan)
        self.first, self.last = np.zeros(len(series), int), np.zeros(len(series), int)
        for k, (d, o, c) in enumerate(series.values()):
            keep = np.isin(d, days)
            d, o, c = d[keep], o[keep], c[keep]
            i = np.searchsorted(days, d)
            if not len(i):
                self.first[k], self.last[k] = n, -1
                continue
            self.first[k], self.last[k] = i[0], i[-1]
            where = np.searchsorted(i, np.arange(n), "right") - 1                  # the last bar known at each session
            ok = where >= 0
            self.close[k, ok] = c[where[ok]]
            self.open[k, ok] = c[where[ok]]                                        # a missing session keeps the last close
            self.open[k, i] = np.where(o > 0, o, c)
        self.bill = bill                                                           # growth of 1 in bills, per session
        month = np.array([date.fromordinal(int(x)).month for x in days])
        self.turns = np.nonzero(month[1:] != month[:-1])[0] + 1                    # first sessions of months

    def ends(self, i: int, n: int) -> np.ndarray:
        """The last sessions of the n months up to session i (itself a month's last)."""
        t = self.turns[self.turns <= i + 1]
        return t[-n:] - 1


def simulate(m: Market, rule: Hold, start: int, account: float = ACCOUNT, slots: int = 1) -> dict[str, Any]:
    """Trades at the open of every month's first session from `start` on; the value at every close."""
    cash, shares, orders, vanished = account, {}, 0, 0
    value = np.full(len(m.days), np.nan)
    turns = [int(t) for t in m.turns if t >= start]
    at_open = []
    for n, t in enumerate(turns):
        cash *= m.bill[t] / m.bill[t - 1] if n else 1.0
        at_open.append(cash + sum(q * m.open[m.at[s], t] for s, q in shares.items()))
        want = rule(t - 1, tuple(shares))
        for s in [s for s in shares if s not in want]:
            worth = shares.pop(s) * m.open[m.at[s], t]
            vanished += m.last[m.at[s]] < t
            cash += worth * (1 - VALUE_FEE - HALF_GAP) - ORDER_FEE
            orders += 1
        new = [s for s in want if s not in shares]
        if new:
            each = cash / max(len(new), slots - len(shares))
            for s in new:
                shares[s] = max(each - ORDER_FEE, 0.0) * (1 - VALUE_FEE - HALF_GAP) / m.open[m.at[s], t]
                cash -= each
                orders += 1
        end = turns[n + 1] if n + 1 < len(turns) else len(m.days)
        value[t:end] = cash * m.bill[t:end] / m.bill[t]
        for s, q in shares.items():
            value[t:end] += q * m.close[m.at[s], t:end]
        cash *= m.bill[end - 1] / m.bill[t]
    at_open.append(value[-1])
    return {"value": value[turns[0]:], "opens": np.array(at_open), "orders": orders, "vanished": vanished, "turns": turns}


def add(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    return {**a, **{k: a[k] + b[k] for k in ("value", "opens", "orders", "vanished")}}


# ── Rules (pure) ─────────────────────────────────────────────────────────────

def above(m: Market, s: str, i: int, n: int = 10) -> bool:
    c = m.close[m.at[s], m.ends(i, n)]
    return len(c) == n and bool(c[-1] > c.mean())


def gain(m: Market, s: str, i: int, n: int = 12) -> float:
    e = m.ends(i, n + 1)
    return float(m.close[m.at[s], i] / m.close[m.at[s], e[0]] - 1)


def trend(m: Market, s: str, n: int = 10) -> Hold:
    return lambda i, held: (s,) if above(m, s, i, n) else ()


def strongest(m: Market, names: tuple[str, ...], k: int, n: int = 12) -> Hold:
    return lambda i, held: tuple(sorted(names, key=lambda s: -gain(m, s, i, n))[:k])


def regions(m: Market, n: int = 12) -> Hold:
    def hold(i: int, held: tuple[str, ...]) -> tuple[str, ...]:
        best = max(("SPY", "EFA"), key=lambda s: gain(m, s, i, n))
        return (best,) if gain(m, best, i, n) > m.bill[i] / m.bill[m.ends(i, n + 1)[0]] - 1 else ()
    return hold


class Stocks:
    def __init__(self, m: Market, reports: dict[str, list[date]], traded: np.ndarray) -> None:
        """traded: average dollars a day over the last MONTH sessions, per name and session."""
        self.m, self.traded = m, traded
        self.reports = [np.array([d.toordinal() for d in reports.get(t, [])]) for t in m.names]
        self.cache: dict[int, list[str]] = {}

    def ranked(self, i: int) -> list[str]:
        if i not in self.cache:
            m, today = self.m, self.m.days[i]
            ok = (m.last >= i) & (m.first <= i - YEAR) & (self.traded[:, i] >= ed.MIN_TRADED)
            ok &= np.array([len(r) > 0 and (k := np.searchsorted(r, today, "right")) > 0 and today - r[k - 1] <= REPORT_AGE for r in self.reports])
            k = np.nonzero(ok)[0]
            mom = m.close[k, i - MONTH] / m.close[k, i - YEAR]
            self.cache[i] = [m.names[x] for x in k[np.argsort(-mom, kind="stable")]]
        return self.cache[i]

    def rule(self, top: int = TOP, keep: int = KEEP, gate: Callable[[int], bool] = lambda i: True) -> Hold:
        def hold(i: int, held: tuple[str, ...]) -> tuple[str, ...]:
            if not gate(i):
                return ()
            r = self.ranked(i)
            stay = [s for s in held if s in r[:keep]]
            return tuple(stay + [s for s in r[:top] if s not in stay][:max(top - len(stay), 0)])
        return hold


# ── Judging (pure) ───────────────────────────────────────────────────────────

def yearly(value: np.ndarray, start: float | None = None) -> float:
    return float((value[-1] / (start or value[0])) ** (YEAR / len(value)) - 1)


def fall(value: np.ndarray) -> float:
    return float((1 - value / np.maximum.accumulate(value)).max())


def calmer_by_luck(a: np.ndarray, b: np.ndarray) -> float:
    """Share of resampled histories in which the rule has the lower Sharpe ratio (a, b: monthly returns above bills)."""
    n = len(a)
    if n < 2 * BLOCK:
        return 1.0
    rng = np.random.default_rng(SEED)
    k = -(-n // BLOCK)
    x = (rng.integers(0, n - BLOCK + 1, size=(REPS, k))[:, :, None] + np.arange(BLOCK)).reshape(REPS, -1)[:, :n]
    s = [y[x].mean(axis=1) / np.maximum(y[x].std(axis=1), 1e-9) for y in (a, b)]
    return float((s[0] <= s[1]).mean())


def compare(r: dict[str, Any], b: dict[str, Any], bill: np.ndarray) -> dict[str, Any]:
    ra, rb = (x["opens"][1:] / x["opens"][:-1] - 1 for x in (r, b))
    j = cr.judge({date.fromordinal(k + 1): float(v) for k, v in enumerate(ra - rb)}, BLOCK)
    h = len(r["value"]) // 2
    parts = [(r["value"][s], b["value"][s]) for s in (slice(None), slice(h), slice(h, None))]
    calm = all(yearly(x) >= yearly(y) - 0.01 and fall(x) <= fall(y) * 2 / 3 for x, y in parts)
    luck = calmer_by_luck(ra - bill, rb - bill)
    better = j["verdict"] == "YES" and j["strict"]
    return {"j": j, "luck": luck, "parts": [(yearly(x) - yearly(y), fall(x) / max(fall(y), 1e-9)) for x, y in parts],
            "verdict": "BETTER" if better else "CALMER" if calm and luck <= 0.05 else "NO"}


# ── Data ─────────────────────────────────────────────────────────────────────

def yahoo() -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]]:
    import yfinance as yf
    out = {}
    for t in (*FUNDS, "^IRX"):
        for attempt in range(3):
            h = yf.Ticker(t).history(period="max", auto_adjust=True)
            h = h[h["Close"] > 0]
            if len(h) > 1000:
                break
            _time.sleep(5.0 * (attempt + 1))
        else:
            raise ValueError(f"no history for {t}")
        out[t] = (np.array([i.date().toordinal() for i in h.index]), h["Open"].to_numpy(float), h["Close"].to_numpy(float))
        _time.sleep(0.5)
    return out


def bills(days: np.ndarray, irx: tuple[np.ndarray, np.ndarray, np.ndarray]) -> np.ndarray:
    """Growth of 1: each session earns yesterday's 13-week yield over the calendar days passed."""
    y = irx[2][np.maximum(np.searchsorted(irx[0], days, "left") - 1, 0)] / 100 - BILL_FEE
    return np.cumprod(1 + np.maximum(y, 0.0) * np.diff(days, prepend=days[0]) / 365)


def fund_market(raw: dict[str, tuple]) -> Market:
    days = raw["SPY"][0]
    days = days[days <= END.toordinal()]
    return Market(days, {t: raw[t] for t in FUNDS}, bills(days, raw["^IRX"]))


def stock_market(cal: dict, prices: dict, irx: tuple) -> tuple[Market, Stocks]:
    by, _ = ed.names(cal)
    raw = {t: ed.unpack(prices[t]) for t in ["SPY", *by] if prices.get(t)}
    days = raw["SPY"][0].astype(int)
    m = Market(days, {t: (a[0].astype(int), a[1], a[2]) for t, a in raw.items()}, bills(days, irx))
    traded = np.zeros((len(raw), len(days)))
    for k, a in enumerate(raw.values()):
        i = np.searchsorted(days, a[0])
        ok = (i < len(days)) & (days[np.minimum(i, len(days) - 1)] == a[0])
        traded[k, i[ok]] = a[3][ok]
    c = np.cumsum(traded, axis=1)
    c[:, MONTH:] = c[:, MONTH:] - c[:, :-MONTH]
    return m, Stocks(m, {t: [r["d"] for r in by[t]] for t in raw if t in by}, c / MONTH)


# ── Runs ─────────────────────────────────────────────────────────────────────

def start_of(m: Market, names: tuple[str, ...], n: int) -> int:
    """The first month turn with n full months of every name behind it (its first month may be partial)."""
    first = max(m.first[m.at[s]] for s in names)
    return int(m.turns[m.turns > first][n])


def own_mix(m: Market, start: int, rule: Callable[[str], Hold]) -> dict[str, Any]:
    a, b = (simulate(m, rule(s), start, ACCOUNT / 2) for s in MIX)
    return add(a, b)


def always(*names: str) -> Hold:
    return lambda i, held: names


def onto(m: Market, f: Market, r: dict[str, Any]) -> int:
    """The fund market's session of the stock run's first trade."""
    return int(np.searchsorted(f.days, m.days[r["turns"][0]]))


def run_all(f: Market, m: Market, st: Stocks) -> dict[str, Any]:
    spy = lambda i: above(m, "SPY", i)                                             # noqa: E731
    s1 = int(m.turns[m.turns > YEAR][0])
    rules: dict[str, tuple[Market, dict]] = {
        "trend S&P": (f, simulate(f, trend(f, "SPY"), start_of(f, ("SPY",), 10))),
        "trend own mix": (f, own_mix(f, start_of(f, MIX, 10), lambda s: trend(f, s))),
        "sectors": (f, simulate(f, strongest(f, SECTORS, 3), start_of(f, SECTORS, 12), slots=3)),
        "two regions": (f, simulate(f, regions(f), start_of(f, ("SPY", "EFA"), 12))),
        "stocks": (m, simulate(m, st.rule(), s1, slots=TOP)),
        "stocks + trend": (m, simulate(m, st.rule(gate=spy), s1, slots=TOP))}
    out = {}
    for name, (mk, r) in rules.items():
        t0 = r["turns"][0] if mk is f else onto(m, f, r)
        base = {"SPY": simulate(f, always("SPY"), t0)}
        if t0 > max(f.first[f.at[s]] for s in MIX):
            base["own mix"] = own_mix(f, t0, always)
        out[name] = {"r": r, "base": base, "days": f.days[t0:]}
        o = base["SPY"]
        if len(o["value"]) != len(r["value"]):
            raise ValueError("the two price sources disagree about the sessions")
        cuts = [*o["turns"], len(f.days) - 1]
        bill = f.bill[cuts[1:]] / f.bill[cuts[:-1]] - 1
        out[name]["cmp"] = {k: compare(r, b, bill) for k, b in base.items()}
    late = start_of(f, MIX, 10)                                                    # SPY's trend against the own mix, from its start
    r = simulate(f, trend(f, "SPY"), late)
    cuts = [*r["turns"], len(f.days) - 1]
    out["trend S&P"]["cmp"].setdefault("own mix", compare(r, own_mix(f, late, always), f.bill[cuts[1:]] / f.bill[cuts[:-1]] - 1))
    other = {}
    for n in (8, 12):
        other[f"trend S&P, {n} months"] = simulate(f, trend(f, "SPY", n), start_of(f, ("SPY",), 12))
        other[f"trend own mix, {n} months"] = own_mix(f, start_of(f, MIX, 12), lambda s, n=n: trend(f, s, n))
    for n in (6, 9):
        other[f"sectors, {n} months"] = simulate(f, strongest(f, SECTORS, 3, n), start_of(f, SECTORS, 12), slots=3)
        other[f"two regions, {n} months"] = simulate(f, regions(f, n), start_of(f, ("SPY", "EFA"), 12))
    for n in (10, 40):
        other[f"stocks, {n} names"] = simulate(m, st.rule(n, 2 * n), s1, slots=n)
    other["stocks, account of $1,000,000"] = simulate(m, st.rule(), s1, 1e6, slots=TOP)
    pool = [st.ranked(int(t) - 1) for t in m.turns if t >= s1]
    turns = [int(t) for t in m.turns if t >= s1] + [len(m.days) - 1]
    each = [float(np.mean([m.open[m.at[s], b] / m.open[m.at[s], a] for s in p])) for p, a, b in zip(pool, turns, turns[1:])]
    return {"rules": out, "other": other, "eligible": [len(p) for p in pool],
            "average": float(np.prod(each) ** (12 / len(each)) - 1), "names": len(m.names) - 1}


# ── Report ───────────────────────────────────────────────────────────────────

def _p(x: float) -> str:
    return f"{100 * x:+.1f}%"


def _one(r: dict[str, Any]) -> str:
    years = len(r["value"]) / YEAR
    return f"{_p(yearly(r['value']))} a year, worst fall {fall(r['value']):.0%}, {r['orders'] / years:.0f} orders a year"


def format_report(x: dict[str, Any], gap: float) -> list[str]:
    out = ["Slow rules against holding (services/slow_rules_study.py; measured, not advice)",
           f"  $17,000 account, after fees; {x['names']:,} stocks, {min(x['eligible'])} to {max(x['eligible'])} eligible a month; the average eligible"
           f" stock {_p(x['average'])} a year before fees; Yahoo and FMP differ on SPY by at most {100 * gap:.2f}% in a month", "TESTS"]
    passed = []
    for name, v in x["rules"].items():
        d = v["days"]
        out.append(f"  {name}: {date.fromordinal(int(d[0]))} to {date.fromordinal(int(d[-1]))}: {_one(v['r'])}"
                   + (f", {v['r']['vanished']} stopped trading while held" if v["r"]["vanished"] else ""))
        for k, b in v["base"].items():
            out.append(f"      holding {k}: {_p(yearly(b['value']))} a year, worst fall {fall(b['value']):.0%}")
        for k, c in v["cmp"].items():
            j, p = c["j"], c["parts"]
            ci = f" [{12 * 100 * j['ci'][0]:+.1f}, {12 * 100 * j['ci'][1]:+.1f}]" if j["ci"] else ""
            out.append(f"      against {k}: {12 * 100 * j['mean']:+.1f} points a year{ci}; compounded {_p(p[0][0])}, halves {_p(p[1][0])} / {_p(p[2][0])};"
                       f" fall {p[0][1]:.0%} of its fall, halves {p[1][1]:.0%} / {p[2][1]:.0%}; luck {c['luck']:.0%} -> {c['verdict']}")
        ok = len(v["cmp"]) == 2 and all(c["verdict"] != "NO" for c in v["cmp"].values())
        out.append(f"      {'PASSES: on to paper' if ok else 'does not pass'}")
        passed += [name] * ok
    out.append("RESULT  " + (f"passed: {', '.join(passed)}" if passed else "no rule passed: holding wins"))
    out.append("CONTEXT  (other settings; no verdicts)")
    out += [f"  {k}: {_one(r)}" for k, r in x["other"].items()]
    out.append("Caveats: one history of a strong US market; no taxes, and the 30% US tax on dividends of foreign holders hits holding and"
               " rules alike; a stock that stops trading is sold at its last price, which is too kind to failures.")
    return out


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"slow rules: stopped at the {TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, funds: Callable[[], dict] = yahoo) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.slow_rules_study", description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--dir", default=ed.DEFAULT_DIR)
    a = ap.parse_args(argv)
    for n in ("httpx", "yfinance"):
        logging.getLogger(n).setLevel(logging.CRITICAL)
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(TIME_LIMIT_S)
    t0 = _time.monotonic()
    try:
        store = cr.Store(a.dir)
        cal, prices = store.read("calendar"), store.read("prices")
        if not ed.progress(cal, prices)[0]:
            print("slow rules: the earnings-drift download is not complete")
            return 3
        raw = funds()
        f = fund_market(raw)
        m, st = stock_market(cal, prices, raw["^IRX"])
        k = np.isin(f.days, m.days)
        both = np.isin(m.days, f.days)
        q = [x[::MONTH] for x in (f.close[f.at["SPY"], k], m.close[m.at["SPY"], both])]
        gap = float(np.abs(np.diff(np.log(q[0])) - np.diff(np.log(q[1]))).max())
        print("\n".join(format_report(run_all(f, m, st), gap)), flush=True)
        print(f"(ran in {_time.monotonic() - t0:.0f} s)", flush=True)
        return 0
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001 - one line for the public log
        print(f"slow rules failed: {type(e).__name__}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
