"""Would the option contracts of past recommendations have made money, and which stop and exit works best?
(measured on real past prices; not advice)

    python -m services.contract_replay plan | run [--log] | status | report

Reads recommendations and daily bars (read-only) and MarketData's end-of-day option history (one quote a session, at the
16:00 ET close). Quotes are kept as files on the radar backup volume, never in the database; `run` resumes. It spends at
most MAX_CREDITS of the plan's credits in total, never the account's last ACCOUNT_RESERVE, and never runs in market hours
(the radar shares the credits). Rules fixed on 2026-12-25, before any result was seen:

RECS      BUY / SELL recommendations dated up to LAST_REC. The stored row is the day's last run, so every trade is bought
          at the NEXT session's close, at the ask, and sold at the bid.
CONTRACTS stored: the first contract Vela attached (every recommendation that has one).
          rule:   chosen on the entry day's chain with today's live rules (services/options_analyzer): the playbook's days
                  to expiry (21-35; 14-21 and 21-28 for target and rating changes), strike -2% to +3% out of the money,
                  mid <= $10, open interest >= 500, ask / bid <= 1.15, highest delta.
          longer: the same, but 45-75 days, mid <= $12, open interest >= 100.
          deeper: the rule's days, delta nearest 0.70 within 0.60-0.80, mid <= $12, open interest >= 100.
          Rule / longer / deeper use every GAP-th session of each name, on a fixed slot per name, so that all entry days
          are covered evenly and the download stays within its limit.
EXITS     after 5 or HOLD sessions; the first session with 7 or fewer days left; the last session before or on expiry.
STOPS     sell when the value is 20 / 30 / 40% below its best since entry (starting from what was paid), within HOLD
          sessions. Measured on closing prices. A second line ESTIMATES intraday stops: the option is re-priced
          (Black-Scholes, that day's implied vol) at the stock's worst price of the day and filled at the stop level, or
          at the open when that is already below it. A stop counts as helpful only if both lines say so.
TESTS     per entry day, then averaged over days; block-bootstrap interval (blocks as long as the holding period):
  T1 stored makes money (HOLD)          T2 rule makes money (HOLD)
  T3 direction helps: rule minus the opposite side of the same strike and expiry
  T4 the 20 / 30 / 40% stop minus no stop (rule)      T5 longer minus rule, deeper minus rule (same recommendation)
  T6 5 sessions minus HOLD; out at 7 days left minus held to expiry (rule)
  YES: 95% interval above zero and both halves of the period positive; NO: the mirror image; else NOT SHOWN; fewer than
  MIN_DAYS entry days: NOT ENOUGH DATA. Ten tests give a false answer now and then: "strict" marks one that also holds
  at 99.5%.
A trade without a quote at its exit session or the one before is left out and counted. The report prints nothing but
progress until the download is complete, and aggregates only: the deploy log is public.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import signal as _signal
import sys
import threading
import time as _time
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Callable

import numpy as np
from sqlalchemy import select

from radar import calendar_nyse as nyse
from radar.marketdata import expiry_day, http_fetch, mask, token
from services import news_event_study as ne
from services import signal_report as sr
from services.contract_audit import BUDGET, by_day, dte_window, load_recs, trail
from utils.greeks import RISK_FREE_RATE, compute_greeks
from utils.marketdata_options import occ_symbol

BASE = "https://api.marketdata.app/v1/options"
LAST_REC = date(2026, 12, 24)      # later recommendations belong to the new score's test (docs/score-v2-test.md)
HOLD, SHORT_HOLD, GAP = 10, 5, 3
STOPS = (0.20, 0.30, 0.40)
MIN_DAYS = 60
LONGER = (45, 75)
STRIKE_BAND = 0.20                 # strikes asked for, around the recommendation's price
MAX_CREDITS = 15_000
ACCOUNT_RESERVE = 20_000
WORKERS = 4
MAX_FAILURES = 50
TIME_LIMIT_S = 600                 # report only
BOOT_REPS, BOOT_SEED = 4000, 20261225
DEFAULT_DIR = os.path.join(ne.BACKUP_DIR, "contract-replay")
ARMS = ("rule", "longer", "deeper")


class Store(ne.Cache):
    def init(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def read(self, name: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        p = self.root / f"{name}.jsonl"
        if p.exists():
            with open(p, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                        out[r["k"]] = r["v"]
                    except (ValueError, KeyError, TypeError):
                        continue                          # a torn last line of a killed process
        return out

    def add(self, name: str, k: str, v: Any) -> None:
        with open(self.root / f"{name}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"k": k, "v": v}, separators=(",", ":")) + "\n")


# ── Which trades (pure) ──────────────────────────────────────────────────────

def next_session(d: date) -> date:
    d += timedelta(days=1)
    while not nyse.is_trading_day(d):
        d += timedelta(days=1)
    return d


def sessions(a: date, b: date) -> list[date]:
    return [d for d in (a + timedelta(days=i) for i in range((b - a).days + 1)) if nyse.is_trading_day(d)]


def thin(recs: list[dict]) -> list[dict]:
    """Every GAP-th session of each name, its slot fixed by its letters; one recommendation per name and session."""
    if not recs:
        return []
    at = {d: i for i, d in enumerate(sessions(min(r["entry"] for r in recs), max(r["entry"] for r in recs)))}
    out = {(r["ticker"], r["entry"]): r for r in recs if (at[r["entry"]] + zlib.crc32(r["ticker"].encode())) % GAP == 0}
    return list(out.values())


def load(engine) -> list[dict]:
    from db.models import Recommendation
    R = Recommendation.__table__.c
    with engine.connect() as conn:
        price = {i: float(p) for i, p in conn.execute(select(R.id, R.current_price)) if p}
    recs = [r for r in load_recs(engine) if r["day"] <= LAST_REC]
    for r in recs:
        r["entry"], r["price"] = next_session(r["day"]), price.get(r["id"])
    return recs


def chain_key(r: dict) -> str:
    return f"{r['ticker']}|{r['entry']}"


def delta_of(c: dict, spot: float, entry: date) -> float:
    d = compute_greeks(S=spot, K=c["k"], T=(c["exp"] - entry).days / 365.0, r=RISK_FREE_RATE, sigma=c["iv"] or 0.30,
                       is_call=c["s"] == "C")["delta"]
    return abs(d) if d is not None else 0.5


def pick(chain: dict | None, side: str, catalyst: str | None, entry: date, arm: str) -> dict | None:
    """The contract an arm buys on this chain, or None."""
    if not chain:
        return None
    lo, hi = LONGER if arm == "longer" else dte_window(catalyst, None, entry)
    cap, min_oi = (10, 500) if arm == "rule" else (BUDGET[1] / 100, 100)
    spot, best = chain["spot"], None
    for exp, s, k, bid, ask, oi, iv in chain["rows"]:
        c = {"exp": date.fromisoformat(exp), "s": s, "k": k, "bid": bid, "ask": ask, "iv": iv}
        if s != side or not bid or not ask or ask < bid or ask / bid > 1.15 or (bid + ask) / 2 > cap or (oi or 0) < min_oi:
            continue
        if not lo <= (c["exp"] - entry).days <= hi:
            continue
        off = (k - spot) / spot * (1 if side == "C" else -1)
        d = delta_of(c, spot, entry)
        if arm == "deeper":
            if not 0.60 <= d <= 0.80:
                continue
            score = -abs(d - 0.70)
        else:
            if not -0.02 <= off <= 0.03:
                continue
            score = d
        if best is None or score > best[0]:
            best = (score, c)
    return best[1] if best else None


def opposite(chain: dict, c: dict) -> dict | None:
    for exp, s, k, bid, ask, _, iv in chain["rows"]:
        if s != c["s"] and k == c["k"] and exp == c["exp"].isoformat() and bid and ask and ask >= bid:
            return {"exp": c["exp"], "s": s, "k": k, "bid": bid, "ask": ask, "iv": iv}
    return None


def symbol(ticker: str, c: dict) -> str | None:
    return occ_symbol(ticker, c["exp"], "call" if c["s"] == "C" else "put", c["k"])


def stored_contract(r: dict) -> dict | None:
    if not r["options"]:
        return None
    o = r["options"][0]
    return {"exp": o["expiry"], "s": o["side"], "k": o["strike"]} if o["expiry"] > r["entry"] else None


def wanted_series(recs: list[dict], picks: dict[tuple[int, str], dict]) -> dict[str, tuple[date, date]]:
    """{OCC symbol: (first entry, expiry)}: a contract several recommendations share is downloaded once."""
    out: dict[str, tuple[date, date]] = {}
    by_id = {r["id"]: r for r in recs}
    todo = [(r, c) for r in recs if (c := stored_contract(r))] + [(by_id[i], c) for (i, _), c in picks.items()]
    for r, c in todo:
        s = symbol(r["ticker"], c)
        if s:
            first = min(r["entry"], out[s][0]) if s in out else r["entry"]
            out[s] = (first, c["exp"])
    return out


def choose(recs: list[dict], chains: dict[str, Any]) -> dict[tuple[int, str], dict]:
    picks: dict[tuple[int, str], dict] = {}
    for r in recs:
        chain = chains.get(chain_key(r))
        for arm in ARMS:
            c = pick(chain, r["side"], r["catalyst"], r["entry"], arm)
            if c:
                picks[(r["id"], arm)] = c
        if (r["id"], "rule") in picks and (o := opposite(chain, picks[(r["id"], "rule")])):
            picks[(r["id"], "opposite")] = o
    return picks


# ── Download ─────────────────────────────────────────────────────────────────

def _col(body: dict, k: str, n: int) -> list:
    v = body.get(k)
    return v if isinstance(v, list) and len(v) == n else [None] * n


def parse_chain(body: dict) -> dict | None:
    n = len(body.get("strike") or [])
    cols = [_col(body, k, n) for k in ("expiration", "side", "strike", "bid", "ask", "openInterest", "iv")]
    spot = next((float(x) for x in _col(body, "underlyingPrice", n) if x), None)
    rows = [[expiry_day(e).isoformat(), "C" if s == "call" else "P", float(k), b, a, o, iv]
            for e, s, k, b, a, o, iv in zip(*cols) if e and k and s in ("call", "put")]
    return {"spot": spot, "rows": rows} if spot and rows else None


def parse_series(body: dict) -> list[list]:
    n = len(body.get("updated") or [])
    cols = [_col(body, k, n) for k in ("updated", "bid", "ask", "underlyingPrice", "iv")]
    return [[datetime.fromtimestamp(u, nyse.ET).date().isoformat(), b, a, s, iv] for u, b, a, s, iv in zip(*cols) if u]


class Downloader:
    """GETs with the credit cap. Answers and "no data" are stored; failures are not, so a second `run` retries them."""

    def __init__(self, store: Store, tok: str, fetch: Callable | None = None, sleep: Callable[[float], None] = _time.sleep,
                 now: Callable[[], datetime] | None = None, max_credits: int | None = None, workers: int = WORKERS) -> None:
        self.max_credits, self.workers = max_credits or MAX_CREDITS, workers
        self.store, self.tok, self.sleep = store, tok, sleep
        self.fetch = fetch or http_fetch(tok, 30.0)
        self.now = now or (lambda: datetime.now(nyse.ET))
        self.lock = threading.Lock()
        u = store.state().get("credits") or {}
        self.credits, self.requests, self.failures = int(u.get("credits", 0)), int(u.get("requests", 0)), 0
        self.remaining: int | None = None
        self.stop: str | None = None

    def save(self) -> None:
        self.store.set_state(credits={"credits": self.credits, "requests": self.requests})

    def _allowed(self) -> bool:
        with self.lock:
            now = self.now()
            if self.stop is None:
                if self.credits >= self.max_credits:
                    self.stop = "the credit limit is reached"
                elif self.remaining is not None and self.remaining < ACCOUNT_RESERVE:
                    self.stop = "the account's credits run low: start again after 09:30 ET"
                elif nyse.is_trading_day(now.date()) and (9, 15) <= (now.hour, now.minute) < (16, 15):
                    self.stop = "market hours: start again after 16:15 ET"
                elif self.failures >= MAX_FAILURES:
                    self.stop = "too many failed requests"
            return self.stop is None

    def get(self, path: str, params: dict) -> tuple[bool, dict | None]:
        """(answered, body); a body of None = no data. (False, None) = failed or stopped."""
        for attempt in range(3):
            if not self._allowed():
                return False, None
            try:
                status, headers, body = self.fetch(f"{BASE}/{path}", params, 30.0)
            except Exception:  # noqa: BLE001 - network: retry; the text could quote a header
                status, headers, body = 0, {}, None
            with self.lock:
                self.requests += 1

                def hdr(k: str) -> int | None:
                    try:
                        return int(float(headers[f"x-api-ratelimit-{k}"]))
                    except (KeyError, ValueError, TypeError):
                        return None
                used = hdr("consumed")
                self.credits += used if used is not None else int(status in (200, 203))
                if hdr("limit"):
                    self.remaining = hdr("remaining")
                if status in (401, 402, 403):
                    self.stop = {401: "the token is refused", 402: "the plan does not include this",
                                 403: "the account is blocked for this address"}[status]
                    return False, None
            if status in (200, 203) and isinstance(body, dict):
                return True, body
            if status in (204, 404):
                return True, None
            if 400 <= status < 500 and status != 429:
                break
            self.sleep(2.0 * (attempt + 1))
        with self.lock:
            self.failures += 1
        return False, None

    def run(self, name: str, jobs: dict[str, tuple[str, dict]], parse: Callable[[dict], Any]) -> None:
        have = self.store.read(name)
        todo = [(k, j) for k, j in jobs.items() if k not in have]

        def one(item: tuple[str, tuple[str, dict]]) -> None:
            k, (path, params) = item
            ok, body = self.get(path, params)
            if ok:
                v = parse(body) if body else None
                with self.lock:
                    self.store.add(name, k, v)
        with ThreadPoolExecutor(self.workers) as ex:
            for i in range(0, len(todo), 100):
                list(ex.map(one, todo[i:i + 100]))
                self.save()
                print(f"{ne._iso()} {name} {min(i + 100, len(todo))}/{len(todo)}, credits {self.credits}, "
                      f"failed {self.failures}", flush=True)
                if self.stop:
                    raise ne.Stop(self.stop)
        if self.failures:
            raise ne.Stop(f"{self.failures} requests failed: start again to retry them")


def chain_jobs(recs: list[dict]) -> dict[str, tuple[str, dict]]:
    out = {}
    for r in recs:
        if not r["price"]:
            continue
        out[chain_key(r)] = (f"chain/{r['ticker']}/", {
            "date": r["entry"].isoformat(), "from": (r["entry"] + timedelta(days=14)).isoformat(),
            "to": (r["entry"] + timedelta(days=LONGER[1])).isoformat(),
            "strike": f"{r['price'] * (1 - STRIKE_BAND):.2f}-{r['price'] * (1 + STRIKE_BAND):.2f}",
            "columns": "expiration,side,strike,bid,ask,openInterest,iv,underlyingPrice"})
    return out


def series_jobs(wanted: dict[str, tuple[date, date]], today: date) -> dict[str, tuple[str, dict]]:
    return {f"{s}|{a}": (f"quotes/{s}/", {"from": a.isoformat(), "to": min(e, today).isoformat(),
                                         "columns": "updated,bid,ask,underlyingPrice,iv"})
            for s, (a, e) in wanted.items() if a < today}


def plan(url: str | None) -> tuple[list[dict], list[dict]]:
    engine = sr.make_engine(url)
    try:
        recs = load(engine)
    finally:
        engine.dispose()
    return recs, thin(recs)


def last_day(store: Store) -> date:
    """The day the first `run` started: later runs and the report ask for the same thing."""
    d = store.state().get("as_of")
    return date.fromisoformat(d) if d else datetime.now(nyse.ET).date()


def stage_run(store: Store, url: str | None, fetch: Callable | None = None, **kw: Any) -> None:
    recs, thinned = plan(url)
    as_of = last_day(store)
    store.set_state(as_of=as_of.isoformat())
    dl = Downloader(store, token(), fetch, **kw)
    try:
        dl.run("chains", chain_jobs([r for r in thinned if r["entry"] < as_of]), parse_chain)
        picks = choose(thinned, store.read("chains"))
        dl.run("series", series_jobs(wanted_series(recs, picks), as_of), parse_series)
    finally:
        dl.save()


def progress(store: Store, recs: list[dict], thinned: list[dict]) -> tuple[bool, str]:
    as_of = last_day(store)
    chains, series = store.read("chains"), store.read("series")
    cj = chain_jobs([r for r in thinned if r["entry"] < as_of])
    missing = sum(k not in chains for k in cj)
    line = f"  chains {len(cj) - missing}/{len(cj)}"
    if missing > 0.02 * len(cj):
        return False, line + "; contract histories come after the chains"
    sj = series_jobs(wanted_series(recs, choose(thinned, chains)), as_of)
    left = sum(k not in series for k in sj)
    return left <= 0.02 * len(sj) and bool(sj), f"{line}, contract histories {len(sj) - left}/{len(sj)}"


# ── One trade (pure) ─────────────────────────────────────────────────────────

def bs(spot: float, k: float, t: float, iv: float, side: str) -> float:
    if t <= 0 or iv <= 0:
        return max(0.0, spot - k if side == "C" else k - spot)
    s = iv * math.sqrt(t)
    d1 = (math.log(spot / k) + (RISK_FREE_RATE + iv * iv / 2) * t) / s

    def n(x: float) -> float:
        return 0.5 * math.erfc(-x / math.sqrt(2))
    call = spot * n(d1) - k * math.exp(-RISK_FREE_RATE * t) * n(d1 - s)
    return call if side == "C" else call - spot + k * math.exp(-RISK_FREE_RATE * t)


def looks(series: list[list] | None, c: dict, entry: date) -> dict[date, dict]:
    """{session: value (the bid), spot, iv, ask} from the entry on; on expiry day without a bid, intrinsic value."""
    out = {}
    for d, bid, ask, spot, iv in series or []:
        d = date.fromisoformat(d)
        if not entry <= d <= c["exp"] or not spot:
            continue
        v = bid
        if d == c["exp"] and not bid:
            v = max(0.0, spot - c["k"] if c["s"] == "C" else c["k"] - spot)
        if v is not None:
            out[d] = {"v": float(v), "ask": ask, "spot": float(spot), "iv": iv}
    return out


def trail_day(path: list[dict], paid: float, stop: float) -> float:
    """The estimated intraday stop: each look has v, and lo / op = the re-priced value at the day's worst price / open."""
    peak = paid
    for x in path:
        level = peak * (1 - stop)
        if x["op"] is not None and x["op"] <= level:
            return max(0.0, x["op"])
        if x["lo"] is not None and x["lo"] <= level or x["v"] <= level:
            return level
        peak = max(peak, x["v"])
    return path[-1]["v"]


def reprice(x: dict, c: dict, d: date, bar: tuple[float, float, float, float] | None, iv: float | None) -> dict:
    """Adds op / lo. The day's bar is scaled to the option feed's stock price (bars are split-adjusted)."""
    if not bar or not iv or not bar[3]:
        return {**x, "op": None, "lo": None}
    o, h, l, cl = bar
    f, t = x["spot"] / cl, (c["exp"] - d).days / 365.0
    base = bs(x["spot"], c["k"], t, iv, c["s"])
    worst = l if c["s"] == "C" else h
    return {**x, "op": x["v"] + bs(o * f, c["k"], t, iv, c["s"]) - base,
            "lo": x["v"] + bs(worst * f, c["k"], t, iv, c["s"]) - base}


def trade(series: list[list] | None, c: dict, r: dict, paid: float | None, as_of: date, bars: dict) -> dict | str:
    """Returns per exit rule and stop, or why the trade is left out."""
    entry = r["entry"]
    lk = looks(series, c, entry)
    if paid is None:
        q = lk.get(entry)
        if not q or not q["ask"] or not q["v"] or q["ask"] < q["v"]:
            return "not quoted at the entry"
        paid = q["ask"]
    path = sessions(entry, c["exp"])[1:]
    if not path or entry not in lk:
        return "not quoted at the entry"
    if any(not 0.2 < x["spot"] / lk[entry]["spot"] < 5 for x in lk.values()):
        return "a split"

    def at(d: date) -> float | None:
        """Value at session d, else at the one before (never the entry itself); None: unknown or not over yet."""
        if d >= as_of:
            return None
        prev = path[path.index(d) - 1] if path.index(d) else None
        x = lk.get(d) or (lk.get(prev) if prev else None)
        return x["v"] if x else None
    due = path[min(HOLD, len(path)) - 1]
    week = next((d for d in path if (c["exp"] - d).days <= 7), None) if (c["exp"] - entry).days > 7 else None
    ends = {"short": path[min(SHORT_HOLD, len(path)) - 1], "hold": due, "week": week, "expiry": path[-1]}
    out: dict[str, Any] = {k: None if d is None or (v := at(d)) is None else v / paid - 1 for k, d in ends.items()}
    if out["hold"] is None:
        return "not over yet" if due >= as_of else "no quote at the exit"
    days = [d for d in path if d <= due and d in lk]
    iv, steps = lk[entry]["iv"], []
    for d in days:
        iv = lk[d]["iv"] or iv
        steps.append(reprice(lk[d], c, d, bars.get(d), iv))
    for s in STOPS:
        v, hit = trail([x["v"] for x in steps], paid, s)
        w = trail_day(steps, paid, s)
        out[f"stop{s:.0%}"], out[f"hit{s:.0%}"] = v / paid - 1, hit
        out[f"day{s:.0%}"] = w / paid - 1 if all(x["lo"] is not None for x in steps) else None
    end = lk.get(due) or lk[days[-1]]
    out |= {"day": entry, "side": c["s"], "cost": 100 * paid, "id": r["id"],
            "stock": (end["spot"] / lk[entry]["spot"] - 1) * (1 if r["side"] == "C" else -1)}
    return out


# ── Report ───────────────────────────────────────────────────────────────────

def judge(s: dict[date, float], block: int) -> dict[str, Any]:
    v = np.asarray(list(s.values()), float)
    m, h = len(v), len(v) // 2
    out: dict[str, Any] = {"days": m, "mean": float(v.mean()) if m else None, "ci": None, "strict": False,
                           "first": float(v[:h].mean()) if h else None, "second": float(v[h:].mean()) if h else None,
                           "verdict": "NOT ENOUGH DATA"}
    if m < 3:
        return out
    b = min(block, m)
    rng = np.random.default_rng(BOOT_SEED)
    nb = math.ceil(m / b)
    idx = (rng.integers(0, m - b + 1, size=(BOOT_REPS, nb))[:, :, None] + np.arange(b)).reshape(BOOT_REPS, nb * b)[:, :m]
    lo0, lo, hi, hi0 = (float(x) for x in np.percentile(v[idx].mean(axis=1), [0.25, 2.5, 97.5, 99.75]))
    out["ci"] = (lo, hi)
    if m >= MIN_DAYS:
        up, down = min(out["first"], out["second"]) > 0, max(out["first"], out["second"]) < 0
        out["verdict"] = "YES" if lo > 0 and up else "NO" if hi < 0 and down else "NOT SHOWN"
        out["strict"] = out["verdict"] == "YES" and lo0 > 0 or out["verdict"] == "NO" and hi0 < 0
    return out


def load_bars(engine, tickers: set[str]) -> dict[str, dict[date, tuple]]:
    from db.models import QuantDailyBar
    B = QuantDailyBar.__table__.c
    out: dict[str, dict[date, tuple]] = defaultdict(dict)
    with engine.connect() as conn:
        for t, d, o, h, l, c in conn.execute(select(B.ticker, B.bar_date, B.open, B.high, B.low, B.close).where(
                B.ticker.in_(sorted(tickers)), B.bar_date >= date(2026, 1, 1))):
            out[t][d] = (o, h, l, c)
    return out


def measure(recs: list[dict], thinned: list[dict], chains: dict, series: dict, bars: dict, as_of: date) -> dict[str, Any]:
    picks = choose(thinned, chains)
    wanted = wanted_series(recs, picks)
    got: dict[str, list[dict]] = {}
    counts: dict[str, Counter] = {}
    for arm in ("stored", *ARMS, "opposite"):
        rows, n = [], Counter()
        for r in recs if arm == "stored" else thinned:
            c = stored_contract(r) if arm == "stored" else picks.get((r["id"], arm))
            if arm == "stored" and not r["options"]:
                continue
            if r["entry"] >= as_of:
                n["not over yet"] += 1
                continue
            s = symbol(r["ticker"], c) if c else None
            if not s:
                n["no contract fits"] += 1
                continue
            x = trade(series.get(f"{s}|{wanted[s][0]}"), c, r, c.get("ask"), as_of, bars.get(r["ticker"], {}))
            if isinstance(x, str):
                n[x] += 1
            else:
                n["measured"] += 1
                rows.append(x)
        got[arm], counts[arm] = rows, n
    rule, other = got["rule"], {a: {x["id"]: x for x in got[a]} for a in ("longer", "deeper", "opposite")}

    def pair(a: str, flip: bool = False) -> Callable[[dict], float | None]:
        def f(x: dict) -> float | None:
            o = other[a].get(x["id"])
            return None if o is None else (x["hold"] - o["hold"]) * (1 if flip else -1)
        return f

    def minus(a: str, b: str) -> Callable[[dict], float | None]:
        return lambda x: None if x.get(a) is None or x.get(b) is None else x[a] - x[b]
    tests = {"T1 stored contracts make money": judge(by_day(got["stored"], lambda x: x["hold"]), HOLD),
             "T2 today's rules make money": judge(by_day(rule, lambda x: x["hold"]), HOLD),
             "T3 direction helps": judge(by_day(rule, pair("opposite", True)), HOLD)}
    for s in STOPS:
        tests[f"T4 a {s:.0%} stop helps (closing prices)"] = judge(by_day(rule, minus(f"stop{s:.0%}", "hold")), HOLD)
        tests[f"   a {s:.0%} stop, intraday, estimated"] = judge(by_day(rule, minus(f"day{s:.0%}", "hold")), HOLD)
    tests |= {"T5 longer (45-75 days) beats the rules": judge(by_day(rule, pair("longer")), HOLD),
              "T5 deeper (delta 0.70) beats the rules": judge(by_day(rule, pair("deeper")), HOLD),
              "T6 out after 5 sessions beats 10": judge(by_day(rule, minus("short", "hold")), HOLD),
              "T6 out a week before expiry beats holding on": judge(by_day(rule, minus("week", "expiry")), 25)}
    return {"arms": got, "counts": counts, "tests": tests}


def _p(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:+.1f}%"


def _avg(rows: list[dict], k: str) -> float | None:
    v = [x[k] for x in rows if x.get(k) is not None]
    return float(np.mean(v)) if v else None


def _line(name: str, rows: list[dict]) -> str:
    if not rows:
        return f"  {name}: no trades"
    h = [x["hold"] for x in rows]
    return (f"  {name}: {len(rows)} trades, average {_p(float(np.mean(h)))}, median {_p(float(np.median(h)))}, "
            f"wins {100 * np.mean([x > 0 for x in h]):.0f}%, cost ${np.median([x['cost'] for x in rows]):,.0f} (median), "
            f"over ${BUDGET[1]:,} {100 * np.mean([x['cost'] > BUDGET[1] for x in rows]):.0f}%")


def format_report(m: dict[str, Any], as_of: date) -> list[str]:
    arms, rule = m["arms"], m["arms"]["rule"]
    out = [f"Contract replay (services/contract_replay.py; real closing quotes to {as_of}; measured, not advice)",
           f"RETURNS after {HOLD} sessions, bought at the ask, sold at the bid"]
    out += [_line(a, arms[a]) for a in ("stored", *ARMS, "opposite")]
    for s, n in (("C", "calls"), ("P", "puts")):
        out.append(_line(f"rule, {n}", [x for x in rule if x["side"] == s]))
    months: dict[str, list[float]] = defaultdict(list)
    for x in rule:
        months[f"{x['day']:%Y-%m}"].append(x["hold"])
    out.append("  rule by month: " + ", ".join(f"{k} {_p(float(np.mean(v)))} ({len(v)})" for k, v in sorted(months.items())))
    out.append(f"  the stock moved {_p(_avg(rule, 'stock'))} in the recommended direction (average)")
    out.append("EXITS   rule: " + ", ".join(f"{n} {_p(_avg(rule, k))}" for k, n in (
        ("short", "5 sessions"), ("hold", "10 sessions"), ("week", "a week before expiry"), ("expiry", "expiry"))))
    out.append("STOPS   rule, within 10 sessions: none " + _p(_avg(rule, "hold")) + "".join(
        f"; {s:.0%}: {_p(_avg(rule, f'stop{s:.0%}'))} at closing prices ({100 * (_avg(rule, f'hit{s:.0%}') or 0):.0f}% stopped), "
        f"{_p(_avg(rule, f'day{s:.0%}'))} intraday (estimated)" for s in STOPS))
    winners = [x for x in rule if x["hold"] > 0]
    out.append("  of the trades that won without a stop, stopped at closing prices: " + ", ".join(
        f"{s:.0%} {100 * (_avg(winners, f'hit{s:.0%}') or 0):.0f}%" for s in STOPS))
    out.append("TESTS")
    for k, j in m["tests"].items():
        ci = f"[{_p(j['ci'][0])}, {_p(j['ci'][1])}]" if j["ci"] else "[n/a]"
        out.append(f"  {k}: {_p(j['mean'])} {ci} over {j['days']} entry days; halves {_p(j['first'])} / {_p(j['second'])}"
                   f" -> {j['verdict']}{' (strict)' if j['strict'] else ''}")
    out.append("LEFT OUT " + "; ".join(f"{a} {dict(n)}" for a, n in m["counts"].items()))
    out.append("Caveats: one quote a session, so same-day trades are not tested; one stretch of market (April to December "
               "2026); trades overlap; commissions left out; intraday stops are estimates that assume a fill at the level.")
    return out


def status_lines(store: Store) -> list[str]:
    st = store.state()
    status = st.get("status", "never started")
    if status == "running" and not store.locked_by_other():
        status = "interrupted: start again to resume"
    u = st.get("credits") or {}
    return [f"contract replay: {status}" + (f"; {st['message']}" if st.get("message") else ""),
            f"  {u.get('requests', 0):,} requests, {u.get('credits', 0):,} credits of at most {MAX_CREDITS:,}"]


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"contract replay: stopped at the {TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None, fetch: Callable | None = None, **kw: Any) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.contract_replay", description=__doc__.splitlines()[0])
    ap.add_argument("stage", choices=["plan", "run", "status", "report"])
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--log", action="store_true", help="run: write output to log.txt (detached)")
    a = ap.parse_args(argv)
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    store = Store(a.dir)
    try:
        if a.stage == "status":
            print("\n".join(status_lines(store)))
            return 0
        if a.stage == "plan":
            if store.locked_by_other():
                raise ne.Stop("already running (contract-replay-report shows its progress)")
            if fetch is None and not token():
                raise ne.Stop("MARKETDATA_TOKEN is not set in this container")
            recs, thinned = plan(url)
            held = sum(bool(r["options"]) for r in recs)
            print(f"contract replay: {len(recs):,} BUY / SELL recommendations; {held:,} with a stored contract; "
                  f"{len(thinned):,} entries for today's rules\n  at most {len(thinned) * 5 + held:,} requests, usually 1 "
                  f"credit each; hard limit {MAX_CREDITS:,} credits")
            return 0
        if a.stage == "report":
            if hasattr(_signal, "SIGALRM"):
                _signal.signal(_signal.SIGALRM, _on_alarm)
                _signal.alarm(TIME_LIMIT_S)
            recs, thinned = plan(url)
            done, line = progress(store, recs, thinned)
            print("\n".join(status_lines(store) + [line]))
            if not done or store.locked_by_other():
                print("  no results before the download is complete")
                return 0
            engine = sr.make_engine(url)
            try:
                bars = load_bars(engine, {r["ticker"] for r in thinned})
            finally:
                engine.dispose()
            as_of = last_day(store)
            print("\n".join(format_report(measure(recs, thinned, store.read("chains"), store.read("series"), bars, as_of),
                                          as_of)), flush=True)
            return 0
        store.init()
        if a.log:
            sys.stdout = sys.stderr = open(store.log_path, "a", buffering=1, encoding="utf-8")
        ne._be_nice()
        with store.lock():
            store.set_state(status="running", message="")
            try:
                stage_run(store, url, fetch, **kw)
                store.set_state(status="finished", message="")
                return 0
            except ne.Stop as e:
                store.set_state(status="stopped", message=str(e))
                raise
            except Exception as e:  # noqa: BLE001
                store.set_state(status="failed", message=mask(ne.mask(f"{type(e).__name__}: {e}")))
                raise
    except ne.Stop as e:
        print(f"contract replay: {e}", flush=True)
        return 3
    except Exception as e:  # noqa: BLE001 - one masked line for the public log
        print(f"contract replay failed: {type(e).__name__}: {mask(ne.mask(e))}", flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
