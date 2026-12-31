"""Radar phase study: the unchanged engine on five phase-shifted 5-minute grids (read-only).

Pre-registration (the contract the report is judged against): radar/docs/phase-study.md.

python -m radar.tools.phase_study fetch|run|report|status|clean|auto|preflight|import [--dir DIR] ...

  fetch      FMP 1-minute bars (universe + SPY) and daily bars for the planned sessions into the cache; resumable,
             <= 3 requests/s, a per-run request budget, refused near the regular session unless --force
  run        per-offset 5-minute bars -> radar.replay (the real engine, PARAMS at notch 3) -> results in the cache
  report     the pre-registered verdicts (PASS / FAIL / NOT ENOUGH DATA), at most ~80 lines
  status     what is cached, which stage finished, whether a run is alive
  clean      delete the cache directory (only the study's own, and not while a run holds the lock)
  auto       fetch, then run (what the deploy request starts detached)
  preflight  print whether `auto` may start now (exit 0) or why not (exit 3); changes nothing
  import     write the cache from replay CSVs (1-minute bars, optional 5-minute seed bars, daily) for validation

Never touches the database, the radar_* tables, the snapshot, alerts or the worker: it imports no store and
needs no DATABASE_URL. The cache lives on the radar backup volume (RADAR_BACKUP_DIR/phase-study), never in /app.
The FMP key is read from FMP_API_KEY, sent in a header by radar.fetch.HttpTransport and never printed.
"""
from __future__ import annotations

import os

if __name__ == "__main__":     # single-threaded numpy for a polite run next to the live worker
    for _var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ.setdefault(_var, "1")

import argparse
import contextlib
import csv
import fcntl
import gzip
import io
import json
import math
import shutil
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from radar.calendar_nyse import ET, Session, previous_sessions, session_for
from radar.config import BACKUP_DIR, PARAMS, REFERENCE_SYMBOLS, effective_params

STUDY_VERSION = 1
CACHE_NAME = "phase-study"
MARKER = ".phase-study"
MARKER_TEXT = "radar phase study cache (radar/tools/phase_study.py); safe to delete with `clean`\n"
DEFAULT_DIR = os.path.join(BACKUP_DIR, CACHE_NAME)
META_CSV = Path(__file__).resolve().parents[1] / "data" / "universe.csv"
SCORECARD_JSON = Path(__file__).resolve().parents[1] / "docs" / "replay-scorecard-sm2.json"

OFFSETS = (0, 1, 2, 3, 4)
K = 3                          # pre-registered consensus: 3 of 5 offsets
LINK_S = 900                   # cluster link: 15 minutes after an entry, or its exit if later
N_SESSIONS = 60                # scored sessions
SEED = int(PARAMS["baseline"]["sessions"])      # earlier sessions that only seed baselines
HISTORY = 2 * SEED             # radar.replay._prepare reads at most this many earlier sessions
SPY_COVERAGE = 0.97            # a session is usable when SPY has this share of its minutes
MAX_RPS = 3.0                  # production shares the FMP key: experiments stay at <= 3 requests/s
MINUTE_WINDOW_DAYS = 3         # FMP /historical-chart/1min serves at most 3 calendar days per request
DAILY_BATCH = 5                # /historical-price-full answers at most 5 symbols per request
DAILY_LOOKBACK_DAYS = 150
BUDGET = 20_000                # requests per fetch run (the full plan is ~17.3k)
WORKERS = 3
TRIES = 3
BACKOFF_S = 2.0
MAX_429_IN_ROW = 20
WINDOW_FAIL_SHARE = 0.02       # more failed symbols than this in one window: an outage, stop and resume later
GUARD_BEFORE_S = 600           # fetch refused from open - 10 min ...
GUARD_AFTER_S = 900            # ... to close + 15 min on trading days
MAX_RSS_MB = 400               # `run` stops itself above this (the radar container's limit is 700 MB)
MINUTE_PATH = "/historical-chart/1min/{}"
DAILY_PATH = "/historical-price-full/{}"
REL = {"pre3": (-180, 0), "f2": (0, 120), "f3": (0, 180), "f5": (0, 300), "f15": (0, 900), "f30": (0, 1800)}
# Recorded production scorecard (backend/radar/CLAUDE.md, "What was measured", 2026-11-11).
PRODUCTION_60 = {"label": "2026-11-11, 60 sessions Aug 18 - Nov 10", "entries_per_day": 7.2, "prec30": 0.521,
                 "mean_f30_bp": 6.6, "flap_rate": 0.035}
MIN = {"h1": 40, "h2": 20, "h3_heat": 40, "h3_entries": 40, "h3_unconfirmed": 30, "h4": 30}


class Stop(Exception):
    """A clean stop: progress is saved and the stage can be resumed."""


# ====================================================================== small helpers
def _now() -> float:
    return time.time()


def _iso(t: float | None = None) -> str:
    return datetime.fromtimestamp(_now() if t is None else t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def mask(text: Any, secret: str | None) -> str:
    """The text with the key replaced; long texts cut (an error message may quote a body)."""
    s = str(text)
    if secret:
        s = s.replace(secret, "***")
    return s[:300]


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        if path.suffix == ".gz":
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                return json.load(fh)
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return default


def _write_json(path: Path, obj: Any) -> None:
    """Atomic: a temporary sibling (never *.jsonl.gz or *.tmp-hk, which radar housekeeping owns), then a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    data = json.dumps(obj, indent=None if path.suffix == ".gz" else 1, default=_json_default)
    if path.suffix == ".gz":
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            fh.write(data)
    else:
        tmp.write_text(data + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _json_default(x: Any) -> Any:
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, np.floating):
        return None if not np.isfinite(x) else float(x)
    if isinstance(x, np.bool_):
        return bool(x)
    if isinstance(x, np.ndarray):
        return x.tolist()
    raise TypeError(type(x).__name__)


def _mem_mb() -> tuple[float, float]:
    """(current RSS, peak RSS) of this process in MB, from /proc (0 where unavailable)."""
    out = {"VmRSS": 0.0, "VmHWM": 0.0}
    with contextlib.suppress(OSError):
        for line in Path("/proc/self/status").read_text().splitlines():
            k, _, v = line.partition(":")
            if k in out:
                out[k] = float(v.split()[0]) / 1024
    return out["VmRSS"], out["VmHWM"]


def _be_nice() -> None:
    with contextlib.suppress(OSError, AttributeError):
        os.nice(19 - os.nice(0))


def universe_symbols() -> list[str]:
    """The symbols the replay keeps (radar.replay.universe_filter: ETFs only as reference symbols), SPY first."""
    from radar.universe import load_universe
    syms = {r["symbol"] for r in load_universe() if not r.get("is_etf") or r["symbol"] in REFERENCE_SYMBOLS}
    syms |= set(REFERENCE_SYMBOLS)
    return ["SPY"] + sorted(syms - {"SPY"})


def session_near(now: float) -> bool:
    """True from 10 minutes before the open to 15 minutes after the close of a trading day (fetch refused)."""
    s = session_for(datetime.fromtimestamp(now, ET).date())
    return s is not None and s.open_epoch - GUARD_BEFORE_S <= now < s.close_epoch + GUARD_AFTER_S


def last_complete_session(now: float) -> date:
    today = datetime.fromtimestamp(now, ET).date()
    s = session_for(today)
    if s is not None and now >= s.close_epoch + GUARD_AFTER_S:
        return today
    return previous_sessions(today, 1)[0].day


def _session(d: str | date) -> Session:
    s = session_for(date.fromisoformat(d) if isinstance(d, str) else d)
    if s is None:
        raise ValueError(f"{d} is not a session")
    return s


# ====================================================================== cache
class Cache:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    plan_path = property(lambda self: self.root / "plan.json")
    state_path = property(lambda self: self.root / "state.json")
    windows_path = property(lambda self: self.root / "fetch" / "windows.json")
    daily_path = property(lambda self: self.root / "daily.csv.gz")
    log_path = property(lambda self: self.root / "log.txt")
    lock_path = property(lambda self: self.root / "lock")
    results = property(lambda self: self.root / "results")

    def minute(self, d: str) -> Path:
        return self.root / "minute" / f"{d}.npz"

    def five(self, d: str) -> Path:
        return self.root / "five" / f"{d}.npz"

    def offset_result(self, o: int) -> Path:
        return self.results / f"offset-{o}.json.gz"

    @property
    def events_path(self) -> Path:
        return self.results / "events.json.gz"

    def init(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        m = self.root / MARKER
        if not m.exists():
            m.write_text(MARKER_TEXT, encoding="utf-8")

    def plan(self) -> dict | None:
        return _read_json(self.plan_path)

    def state(self) -> dict:
        return _read_json(self.state_path, {}) or {}

    def set_state(self, **kw: Any) -> None:
        st = self.state()
        st.update(kw, updated_at=_iso())
        _write_json(self.state_path, st)

    def windows(self) -> dict:
        return _read_json(self.windows_path, {}) or {}

    @contextlib.contextmanager
    def lock(self):
        """One study process at a time (fetch, run, auto, clean). Released when the process dies, so a container
        recreated by a deploy leaves no stale lock."""
        self.init()
        fh = open(self.lock_path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            raise Stop("another phase-study process is running (see status)") from None
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()

    def locked_by_other(self) -> bool:
        if not self.lock_path.exists():
            return False
        with open(self.lock_path, "a+") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
        return False


# ---------------------------------------------------------------------- minute files
@dataclass
class MinuteDay:
    """One session's 1-minute bars, all symbols: CSR by symbol, ts ascending and unique within a symbol."""
    symbols: np.ndarray        # str
    starts: np.ndarray         # int64, len(symbols) + 1
    ts: np.ndarray             # int64 bar starts (UTC epoch)
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray              # float64

    def rows(self, sym: str) -> slice | None:
        i = np.searchsorted(self.symbols, sym)
        if i < len(self.symbols) and self.symbols[i] == sym:
            return slice(int(self.starts[i]), int(self.starts[i + 1]))
        return None


def pack_minutes(per_symbol: dict[str, tuple[np.ndarray, ...]]) -> MinuteDay:
    """{sym: (ts, o, h, l, c, v)} -> MinuteDay (symbols sorted; rows sorted by ts, a repeated stamp keeps the last)."""
    syms = sorted(s for s, a in per_symbol.items() if len(a[0]))
    parts, starts = [], [0]
    for s in syms:
        ts, *cols = (np.asarray(x) for x in per_symbol[s])
        order = np.argsort(ts, kind="stable")
        ts = ts[order].astype(np.int64)
        keep = np.r_[ts[1:] != ts[:-1], True]
        parts.append([ts[keep]] + [np.asarray(c, dtype=np.float64)[order][keep] for c in cols])
        starts.append(starts[-1] + int(keep.sum()))
    cat = [np.concatenate([p[j] for p in parts]) if parts else np.zeros(0) for j in range(6)]
    return MinuteDay(np.array(syms, dtype=str), np.array(starts, dtype=np.int64), cat[0].astype(np.int64),
                     *(x.astype(np.float64) for x in cat[1:]))


def save_minutes(path: Path, md: MinuteDay) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with open(tmp, "wb") as fh:
        np.savez_compressed(fh, symbols=md.symbols, starts=md.starts, ts=md.ts, o=md.o, h=md.h, l=md.l, c=md.c,
                            v=md.v)
    os.replace(tmp, path)


def load_minutes(path: Path) -> MinuteDay:
    with np.load(path, allow_pickle=False) as z:
        return MinuteDay(z["symbols"], z["starts"], z["ts"], z["o"], z["h"], z["l"], z["c"], z["v"])


def spy_coverage(md: MinuteDay, s: Session) -> float:
    r = md.rows("SPY")
    if r is None:
        return 0.0
    ts = md.ts[r]
    return float(((ts >= s.open_epoch) & (ts < s.close_epoch)).sum()) / (s.n_slots * 5)


def offset_bars(md: MinuteDay, s: Session, o: int) -> dict:
    """5-minute bars of offset o (radar/docs/phase-study.md "5-minute bars at each offset"): minute t goes to slot
    floor((max(t - 60o, open) - open) / 300); first open, max high, min low, last close, summed volume; bars carry the
    standard grid stamp. Only minutes in [open, close)."""
    from radar.types import Bars

    op, cl = s.open_epoch, s.close_epoch
    sym = np.repeat(np.arange(len(md.symbols)), np.diff(md.starts))
    keep = (md.ts >= op) & (md.ts < cl)
    sym, ts = sym[keep], md.ts[keep]
    o_, h_, l_, c_, v_ = (x[keep] for x in (md.o, md.h, md.l, md.c, md.v))
    if not len(ts):
        return {}
    t = np.maximum(ts - 60 * o, op)
    b = op + 300 * ((t - op) // 300)
    new = np.r_[True, (sym[1:] != sym[:-1]) | (b[1:] != b[:-1])]
    st = np.flatnonzero(new)
    en = np.r_[st[1:], len(ts)] - 1
    bs, bb = sym[st], b[st]
    O, H, L, C = o_[st], np.maximum.reduceat(h_, st), np.minimum.reduceat(l_, st), c_[en]
    V = np.rint(np.add.reduceat(v_, st)).astype(np.int64)
    cut = np.flatnonzero(np.r_[True, bs[1:] != bs[:-1]])
    out = {}
    for a, z in zip(cut, np.r_[cut[1:], len(bs)]):
        name = str(md.symbols[bs[a]])
        out[name] = Bars(name, bb[a:z].copy(), O[a:z].copy(), H[a:z].copy(), L[a:z].copy(), C[a:z].copy(), V[a:z].copy())
    return out


def stored_bars(md: MinuteDay) -> dict:
    """The stored rows as Bars, unchanged (5-minute seed sessions of an imported dataset)."""
    from radar.types import Bars

    out = {}
    for i, name in enumerate(md.symbols):
        r = slice(int(md.starts[i]), int(md.starts[i + 1]))
        out[str(name)] = Bars(str(name), md.ts[r].copy(), md.o[r].copy(), md.h[r].copy(), md.l[r].copy(),
                              md.c[r].copy(), np.rint(md.v[r]).astype(np.int64))
    return out


def close_matrix(md: MinuteDay, s: Session, syms: Iterable[str]) -> tuple[dict[str, int], np.ndarray]:
    """1-minute closes on the session's full minute grid (row per symbol present), forward- then back-filled."""
    op, n = s.open_epoch, s.n_slots * 5
    rows, mats = {}, []
    for sym in sorted(set(syms)):
        r = md.rows(sym)
        if r is None:
            continue
        ts, c = md.ts[r], md.c[r]
        ok = (ts >= op) & (ts < s.close_epoch) & ((ts - op) % 60 == 0)
        if not ok.any():
            continue
        row = np.full(n, np.nan)
        row[(ts[ok] - op) // 60] = c[ok]
        idx = np.where(np.isfinite(row), np.arange(n), 0)
        np.maximum.accumulate(idx, out=idx)
        row = row[idx]
        first = np.flatnonzero(np.isfinite(row))
        if len(first):
            row[:first[0]] = row[first[0]]
        rows[sym] = len(mats)
        mats.append(row)
    return rows, (np.vstack(mats) if mats else np.zeros((0, n)))


def rel_return(rows: dict[str, int], m: np.ndarray, s: Session, sym: str, beta: float, d: int,
               t0: int, t1: int) -> float:
    """d * (log C(t1)/C(t0) - beta * log SPY(t1)/SPY(t0)), C(t) = close of the minute bar ending at t; nan outside."""
    op, n = s.open_epoch, m.shape[1]
    j0, j1 = (t0 - op) // 60 - 1, (t1 - op) // 60 - 1
    if j0 < 0 or j1 < 0 or j0 >= n or j1 >= n or sym not in rows or "SPY" not in rows:
        return math.nan
    c, x = m[rows[sym]], m[rows["SPY"]]
    return float(d * (math.log(c[j1] / c[j0]) - beta * math.log(x[j1] / x[j0])))


def real_time(s: Session, o: int, k: int) -> int:
    """When offset-o bar k is final, in real time."""
    return s.open_epoch + 300 * (k + 1) + 60 * o


# ====================================================================== fetch
class Pacer:
    """At most `rps` request starts per second across threads (slots `1/rps` apart)."""

    def __init__(self, rps: float, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not 0 < rps <= MAX_RPS:
            raise ValueError(f"rate must be in (0, {MAX_RPS}] requests/s")
        self.gap, self.clock, self.sleep = 1.0 / rps, clock, sleep
        self.next = -math.inf
        self.slots: list[float] = []
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = self.clock()
            t = max(now, self.next)
            if t > now:
                self.sleep(t - now)
            self.next = t + self.gap
            self.slots.append(t)


class Requester:
    """Paced FMP GETs with retries, a request budget and hard stops (bad key, rate-limit storm, session near)."""

    def __init__(self, tx: Any, key: str, pacer: Pacer, budget: int, *, clock: Callable[[], float] = _now,
                 sleep: Callable[[float], None] = time.sleep, force: bool = False, timeout: float = 20.0) -> None:
        self.tx, self.key, self.pacer, self.budget = tx, key, pacer, budget
        self.clock, self.sleep, self.force, self.timeout = clock, sleep, force, timeout
        self.sent = 0
        self.in_row_429 = 0
        self.stopped: str | None = None
        self._lock = threading.Lock()

    def _check(self) -> None:
        if self.stopped:
            raise Stop(self.stopped)
        if not self.force and session_near(self.clock()):
            self.stopped = "paused: the regular session is near (fetch runs only outside 09:20-16:15 ET on trading days)"
            raise Stop(self.stopped)

    def get(self, path: str, params: dict) -> tuple[int, Any]:
        status, body = 0, None
        for attempt in range(TRIES):
            self._check()
            with self._lock:
                if self.sent >= self.budget:
                    self.stopped = f"request budget of {self.budget} reached: resume with another run"
                    raise Stop(self.stopped)
                self.sent += 1
            self.pacer.wait()
            try:
                status, body = self.tx.fmp(path, params, self.timeout)
            except Exception as e:  # noqa: BLE001 - network errors are retried; the text is masked
                status, body = 0, None
                print(f"  request error ({type(e).__name__}: {mask(e, self.key)})", flush=True)
            with self._lock:
                self.in_row_429 = self.in_row_429 + 1 if status == 429 else 0
                if self.in_row_429 >= MAX_429_IN_ROW:
                    self.stopped = f"{MAX_429_IN_ROW} rate-limit answers in a row: stopped, resume later"
            if status in (401, 402, 403):
                self.stopped = f"FMP refused the request (HTTP {status}): key or plan; stopped"
                raise Stop(self.stopped)
            if status == 200 or not (status == 429 or status == 0 or status >= 500):
                return status, body
            if attempt + 1 < TRIES:
                self.sleep(BACKOFF_S * 2 ** attempt)
        return status, body


def parse_minutes(rows: Any, sessions: dict[date, Session]) -> dict[str, tuple[np.ndarray, ...]]:
    """FMP 1-minute rows -> {session date iso: (ts, o, h, l, c, v)} for the given sessions, regular minutes only."""
    from radar.fetch import _fmp_epochs, _nan_float, _rows

    rows = [r for r in _rows(rows) if r.get("date") and isinstance(r.get("close"), (int, float))]
    if not rows:
        return {}
    ts = _fmp_epochs([str(r["date"]) for r in rows])
    cols = {k: np.array([_nan_float(r.get(k)) for r in rows], dtype=np.float64)
            for k in ("open", "high", "low", "close", "volume")}
    c = cols["close"]
    out = {}
    for d, s in sessions.items():
        m = (ts >= s.open_epoch) & (ts < s.close_epoch) & np.isfinite(c)
        if not m.any():
            continue
        ohl = [np.where(np.isfinite(cols[k][m]), cols[k][m], c[m]) for k in ("open", "high", "low")]
        out[d.isoformat()] = (ts[m], *ohl, c[m], np.nan_to_num(cols["volume"][m]))
    return out


def make_plan(now: float, n_scored: int, seed: int) -> dict:
    from radar.fetch import _fmp_windows

    last = last_complete_session(now)
    ss = previous_sessions(last + timedelta(days=1), n_scored + seed)
    days = [s.day.isoformat() for s in ss]
    return {"version": STUDY_VERSION, "source": "fmp", "created_at": _iso(now), "sessions": days,
            "scored": days[seed:], "seed": seed, "symbols": universe_symbols(),
            "windows": [[a.isoformat(), b.isoformat()] for a, b in _fmp_windows(ss[0].day, ss[-1].day, MINUTE_WINDOW_DAYS)],
            "daily_from": (ss[0].day - timedelta(days=DAILY_LOOKBACK_DAYS)).isoformat(), "daily_to": days[-1],
            "params_version": PARAMS["params_version"]}


def fetch_daily(req: Requester, plan: dict, cache: Cache) -> None:
    from radar.fetch import _parse_or_none, _parse_fmp_daily, _rows

    syms = plan["symbols"]
    lines = ["symbol,date,open,high,low,close,adjclose,volume"]
    got, failed = 0, []
    for i in range(0, len(syms), DAILY_BATCH):
        batch = syms[i:i + DAILY_BATCH]
        status, body = req.get(DAILY_PATH.format(",".join(batch)), {"from": plan["daily_from"], "to": plan["daily_to"]})
        if status != 200:
            failed.extend(batch)
            continue
        body = body if isinstance(body, dict) else {}
        items = body.get("historicalStockList")
        for item in _rows(items) if isinstance(items, list) else ([body] if "historical" in body else []):
            sym = str(item.get("symbol", ""))
            db = _parse_or_none(_parse_fmp_daily, sym, item.get("historical"))
            if sym not in batch or db is None:
                continue
            got += 1
            for j in range(len(db.day)):
                if str(db.day[j]) <= plan["daily_to"]:
                    lines.append(f"{sym},{db.day[j]},{float(db.o[j])!r},{float(db.h[j])!r},{float(db.l[j])!r},"
                                 f"{float(db.c[j])!r},{float(db.c[j])!r},{int(db.v[j])}")
    if len(failed) > WINDOW_FAIL_SHARE * len(syms) or "SPY" in failed:
        raise Stop(f"daily bars failed for {len(failed)} symbols: stopped, resume later")
    tmp = cache.daily_path.with_name(cache.daily_path.name + ".part")
    with gzip.open(tmp, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, cache.daily_path)
    print(f"fetch: daily bars for {got} of {len(syms)} symbols ({len(failed)} failed), {req.sent} requests so far",
          flush=True)


def stage_fetch(cache: Cache, *, tx: Any = None, key: str | None = None, rps: float = MAX_RPS, budget: int = BUDGET,
                n_scored: int = N_SESSIONS, seed: int = SEED, force: bool = False, workers: int = WORKERS,
                clock: Callable[[], float] = _now, mono: Callable[[], float] = time.monotonic,
                sleep: Callable[[float], None] = time.sleep) -> dict:
    """Download what the plan needs into the cache; skips what is there. Returns a summary. Raises Stop to pause."""
    if fetch_complete(cache):
        print("fetch: already complete", flush=True)
        return {"requests": 0}
    key = os.environ.get("FMP_API_KEY", "") if key is None else key
    if not key:
        raise Stop("FMP_API_KEY is not set: nothing fetched")
    if not force and session_near(clock()):
        raise Stop("refused: the regular session is near (fetch runs only outside 09:20-16:15 ET on trading days; "
                   "production shares the FMP key and the radar scans then). Use --force to override.")
    if tx is None:
        from radar.fetch import HttpTransport
        tx = HttpTransport(key, use="studies")
    cache.init()
    plan = cache.plan()
    if plan is None:
        plan = make_plan(clock(), n_scored, seed)
        _write_json(cache.plan_path, plan)
        print(f"fetch: new plan, {len(plan['sessions'])} sessions {plan['sessions'][0]}..{plan['sessions'][-1]} "
              f"({len(plan['scored'])} scored), {len(plan['symbols'])} symbols, {len(plan['windows'])} windows of "
              f"<= {MINUTE_WINDOW_DAYS} days: about {len(plan['symbols']) * len(plan['windows']) + -(-len(plan['symbols']) // DAILY_BATCH)} "
              f"requests", flush=True)
    elif plan.get("source") != "fmp":
        raise Stop("this cache was imported, not fetched: use another --dir or clean it first")
    else:
        print(f"fetch: resuming the plan of {plan['created_at']} ({plan['sessions'][0]}..{plan['sessions'][-1]})",
              flush=True)
    req = Requester(tx, key, Pacer(rps, mono, sleep), budget, clock=clock, sleep=sleep, force=force)
    t0 = mono()
    counted = 0
    if not cache.daily_path.exists():
        fetch_daily(req, plan, cache)
    windows = cache.windows()
    todo = [w for w in plan["windows"] if f"{w[0]}..{w[1]}" not in windows]
    total = len(plan["windows"])
    syms = plan["symbols"]
    planned = set(plan["sessions"])
    for w in todo:
        name = f"{w[0]}..{w[1]}"
        a, b = date.fromisoformat(w[0]), date.fromisoformat(w[1])
        sessions = {d: s for d in (a + timedelta(days=i) for i in range((b - a).days + 1))
                    if (s := session_for(d)) is not None and d.isoformat() in planned}
        if any(v.get("status") == "no_history" for v in windows.values()):
            windows[name] = {"status": "no_history", "sessions": sorted(x.isoformat() for x in sessions),
                             "note": "older than a window without SPY data", "at": _iso(clock())}
            _write_json(cache.windows_path, windows)
            continue
        params = {"from": w[0], "to": w[1]}
        status, body = req.get(MINUTE_PATH.format("SPY"), params)
        if status != 200:
            raise Stop(f"SPY failed for window {name} (HTTP {status}): stopped, resume later")
        spy = parse_minutes(body, sessions)
        if not spy:
            windows[name] = {"status": "no_history", "sessions": sorted(x.isoformat() for x in sessions),
                             "note": "FMP returned no SPY minutes", "at": _iso(clock())}
            _write_json(cache.windows_path, windows)
            print(f"fetch: window {name}: no SPY minutes, FMP's 1-minute history ends after it; older windows skipped",
                  flush=True)
            continue
        short = sorted(d.isoformat() for d in sessions if d.isoformat() not in spy)
        if short:
            print(f"fetch: window {name}: SPY has no minutes on {', '.join(short)} (history edge, or a shorter "
                  f"per-request span than {MINUTE_WINDOW_DAYS} days: those sessions will be dropped)", flush=True)
        got: dict[str, dict] = {"SPY": spy}
        empty, failed = [], []

        def one(sym: str) -> tuple[str, int, Any]:
            if req.stopped:
                return sym, -1, None
            try:
                st, bd = req.get(MINUTE_PATH.format(sym), params)
            except Stop:
                return sym, -1, None
            return sym, st, bd

        with ThreadPoolExecutor(max(1, workers)) as pool:
            for sym, st, bd in pool.map(one, [s for s in syms if s != "SPY"]):
                if st == 200:
                    try:
                        parsed = parse_minutes(bd, sessions)
                    except (ValueError, TypeError, KeyError):      # an unexpected row format: a failed symbol
                        failed.append(sym)
                        continue
                    if parsed:
                        got[sym] = parsed
                    else:
                        empty.append(sym)
                elif st != -1:
                    failed.append(sym)
        if req.stopped:
            raise Stop(req.stopped)
        if len(failed) > WINDOW_FAIL_SHARE * len(syms):
            raise Stop(f"window {name}: {len(failed)} symbols failed (an outage?): nothing written, resume later")
        for d in sessions:
            di = d.isoformat()
            per = {s: v[di] for s, v in got.items() if di in v}
            if per:         # a session FMP has nothing for (beyond its history) gets no file
                save_minutes(cache.minute(di), pack_minutes(per))
        windows[name] = {"status": "done", "sessions": sorted(x.isoformat() for x in sessions), "with_data": len(got),
                         "empty": sorted(empty), "failed": sorted(failed), "at": _iso(clock())}
        _write_json(cache.windows_path, windows)
        done = sum(1 for v in windows.values() if v["status"] in ("done", "no_history"))
        rate = req.sent / max(mono() - t0, 1e-9)
        left = (total - done) * len(syms) / max(rate, 0.1)
        print(f"fetch: window {done}/{total} {name} ({len(sessions)} sessions): {len(got)} symbols with bars, "
              f"{len(empty)} empty, {len(failed)} failed; {req.sent} requests this run, {rate:.2f}/s, "
              f"about {int(left // 60)} min left", flush=True)
        cache.set_state(fetch_requests_total=int(cache.state().get("fetch_requests_total", 0)) + req.sent - counted)
        counted = req.sent
    out = {"requests": req.sent, "windows": total,
           "done": sum(1 for v in windows.values() if v["status"] == "done"),
           "no_history": sum(1 for v in windows.values() if v["status"] == "no_history")}
    print(f"fetch: complete: {out['done']} windows with data, {out['no_history']} beyond FMP's history, "
          f"{req.sent} requests this run", flush=True)
    return out


def fetch_complete(cache: Cache) -> bool:
    plan = cache.plan()
    if plan is None:
        return False
    if plan.get("source") == "import":
        return True
    w = cache.windows()
    return cache.daily_path.exists() and all(f"{a}..{b}" in w for a, b in plan["windows"])


# ====================================================================== import (validation datasets)
def stage_import(cache: Cache, minute_csv: str, daily_csv: str, five_csv: str | None = None,
                 n_scored: int | None = None) -> dict:
    """Replay CSVs -> cache. 1-minute sessions with SPY coverage are scored (the last n_scored, default all); 5-minute
    sessions before the first of them seed baselines for every offset; symbols outside the 5-minute file are dropped
    when one is given (the 2026-12-09 scratch study's rules)."""
    import pandas as pd

    cache.init()
    if cache.plan() is not None:
        raise Stop("the cache already holds a plan: clean it first")
    df = pd.read_csv(minute_csv, dtype={"symbol": str})
    ts = (df["ts"].to_numpy(np.int64))
    day = pd.to_datetime(ts, unit="s", utc=True).tz_convert("America/New_York").date
    df["day"] = day
    five_days: list[str] = []
    keep_syms = None
    if five_csv:
        from radar.replay import load_bars_csv
        bars5 = load_bars_csv(five_csv)
        keep_syms = {s for d in bars5.values() for s in d}
    minute_days = []
    for d, g in df.groupby("day", sort=True):
        s = session_for(d)
        if s is None:
            continue
        if keep_syms is not None:
            g = g[g["symbol"].isin(keep_syms)]
        per = {sym: (x["ts"].to_numpy(np.int64), *(x[c].to_numpy(np.float64) for c in ("open", "high", "low", "close", "volume")))
               for sym, x in g.groupby("symbol", sort=True)}
        md = pack_minutes(per)
        if spy_coverage(md, s) < SPY_COVERAGE:
            continue
        save_minutes(cache.minute(d.isoformat()), md)
        minute_days.append(d.isoformat())
    if not minute_days:
        raise Stop("no 1-minute session with SPY coverage in the file")
    if five_csv:
        for d, day_bars in bars5.items():
            if d < minute_days[0]:
                cols = {s: (b.ts, b.o, b.h, b.l, b.c, b.v.astype(np.float64)) for s, b in day_bars.items()}
                save_minutes(cache.five(d), pack_minutes(cols))
                five_days.append(d)
    shutil.copyfile(daily_csv, cache.daily_path) if daily_csv.endswith(".gz") else _gzip_copy(daily_csv, cache.daily_path)
    scored = minute_days[-n_scored:] if n_scored else minute_days
    plan = {"version": STUDY_VERSION, "source": "import", "created_at": _iso(), "sessions": sorted(five_days + minute_days),
            "scored": scored, "seed": SEED, "symbols": sorted(set(df["symbol"])), "windows": [],
            "params_version": PARAMS["params_version"]}
    _write_json(cache.plan_path, plan)
    print(f"import: {len(minute_days)} 1-minute sessions ({len(scored)} scored), {len(five_days)} 5-minute seed sessions")
    return plan


def _gzip_copy(src: str, dst: Path) -> None:
    with open(src, "rb") as a, gzip.open(dst, "wb") as b:
        shutil.copyfileobj(a, b)


# ====================================================================== run
def _check_params() -> dict:
    if effective_params() != PARAMS or PARAMS["params_version"] != "radar-sm-2":
        raise Stop("PARAMS are not radar-sm-2 at notch 3: the pre-registration does not cover them")
    return PARAMS


def session_inventory(cache: Cache, *, write: bool = False) -> dict:
    """{"usable": [sorted dates with bars], "minute": [...], "five": [...], "dropped": {date: why}, "scored": [...]}."""
    plan = cache.plan() or {}
    inv_path = cache.results / "sessions.json"
    inv = _read_json(inv_path)
    if inv and inv.get("plan_created") == plan.get("created_at") and inv.get("version") == STUDY_VERSION:
        return inv
    minute, five, dropped = [], [], {}
    for d in plan.get("sessions", []):
        p = cache.minute(d)
        if p.exists():
            cov = spy_coverage(load_minutes(p), _session(d))
            if cov >= SPY_COVERAGE:
                minute.append(d)
                continue
            dropped[d] = f"SPY minutes {cov:.0%}"
        if cache.five(d).exists():
            five.append(d)
        elif d not in dropped:
            dropped[d] = "no data"
    usable = sorted(minute + five)
    scored = []
    for d in plan.get("scored", []):
        if d not in minute:
            dropped.setdefault(d, "no usable 1-minute bars")
            continue
        earlier = sum(1 for x in usable if x < d)
        if earlier < plan.get("seed", SEED):
            dropped[d] = f"only {earlier} earlier sessions for baselines"
            continue
        scored.append(d)
    inv = {"version": STUDY_VERSION, "plan_created": plan.get("created_at"), "usable": usable, "minute": minute,
           "five": five, "dropped": dropped, "scored": scored}
    if write:
        _write_json(inv_path, inv)
    return inv


def _fingerprint(inv: dict) -> str:
    return json.dumps([STUDY_VERSION, PARAMS["params_version"], inv["scored"], inv["usable"]])


class _Slim:
    """What radar.replay._metrics reads from a day, for the symbols that had episodes (plus SPY)."""

    def __init__(self, day: Any, syms: set[str]) -> None:
        keep = sorted(syms | {"SPY"})
        idx = [day.row[s] for s in keep]
        self.session = day.session
        self.row = {s: i for i, s in enumerate(keep)}
        self.spy = self.row["SPY"]
        self.beta = day.beta[idx].copy()
        self.grid = type("G", (), {})()
        for a in ("c", "h", "l"):
            setattr(self.grid, a, getattr(day.grid, a)[idx].copy())


def simulate_day(day: Any, params: dict) -> tuple[list[dict], list[dict], list[dict]]:
    """radar.replay.simulate for one day (stage A on), unchanged, plus heating records: every name in heating before
    a step, with confirmed = it entered in that step. Episodes keep a `day` reference like replay's."""
    from radar import replay as R
    from radar.engine import Engine

    grace = params["session"]["bar_final_grace_s"]
    ss = day.session
    engine = Engine(params, day.pack, ss)
    cumv = np.cumsum(day.grid.v, axis=1)
    entries: dict[tuple, dict] = {}
    episodes, ticks, heats = [], [], []
    for k in range(ss.n_slots):
        now = ss.slot_start(k) + 300 + grace
        wanted = engine.stage_a(R._quotes(day, k, cumv), now)
        before = {s: (h["dir"], h["heat_slot"]) for s, h in engine.st["heating"].items()}
        out = engine.step({s: R._final(day.bars[s], ss.slot_start(k)) for s in wanted if s in day.bars}, now)
        entered = {e["ticker"] for e in out.events if e["type"] == "ENTER"}
        for s, (d, hk) in sorted(before.items()):
            heats.append({"session": ss.day.isoformat(), "sym": s, "dir": int(d), "heat_k": int(hk),
                          "confirmed": s in entered})
        for e in out.events:
            key = (e["ticker"], e["episode"])
            if e["type"] == "ENTER":
                entries[key] = {"session": ss.day.isoformat(), "day": day, "sym": e["ticker"],
                                "dir": 1 if e["dir"] == "up" else -1, "entry_k": e["slot"],
                                "entry_px": float(day.grid.c[day.row[e["ticker"]], e["slot"]]),
                                "late": e["late"], "intensity": e["intensity"], "heated": e["ticker"] in before}
            else:
                ep = entries.pop(key)
                ep.update(exit_k=e["slot"], reason=e["reason"])
                episodes.append(ep)
        members = sum(1 for r in out.member_rows if r["role"] == "member")
        for slot in out.processed_slots:
            ticks.append({"session": ss.day.isoformat(), "k": slot, "members": members,
                          "market": out.snapshot["market"]["mode"] == "market",
                          "stage_b": out.snapshot["counts"]["stage_b"], "universe": out.snapshot["counts"]["universe"]})
    return episodes, ticks, heats


def _session_bars(cache: Cache, inv: dict, d: str, o: int, meta: dict) -> dict:
    """Offset-o 5-minute bars of session d after radar.replay.universe_filter."""
    from radar.replay import universe_filter

    if d in inv["minute"]:
        bars = offset_bars(load_minutes(cache.minute(d)), _session(d), o)
    else:       # a 5-minute seed session (imported validation data): the same bars, as loaded, for every offset
        bars = stored_bars(load_minutes(cache.five(d)))
    return universe_filter({d: bars}, meta)[d]


def prepare_day(d: str, window: list[str], symbols_of: Callable[[str], frozenset[str]],
                base_bars: Callable[[str], dict], today: dict, daily: dict, params: dict, meta: dict) -> Any:
    """radar.replay._prepare for one session, with the history held compactly: `window` = the (at most 40) earlier
    sessions _prepare would concatenate. build_pack reads only the base sessions' ts, close and volume
    (baselines._slot_grid) and takes its symbol list from every history symbol, so the history carries every
    window symbol but only the base sessions' (ts, c, v); open/high/low alias the close. A test pins the result
    to _prepare's."""
    from radar.baselines import base_sessions, build_pack
    from radar.features import build_grid
    from radar.replay import _Day
    from radar.types import Bars

    session = _session(d)
    base = {s.day.isoformat() for s in base_sessions(session, params["baseline"]["sessions"])}
    chunks: dict[str, list] = {}
    for x in window:
        if x in base:
            for sym, b in base_bars(x).items():
                chunks.setdefault(sym, []).append(b)
    history = {}
    empty_i, empty_f = np.zeros(0, dtype=np.int64), np.zeros(0)
    for sym in sorted(set().union(*(symbols_of(x) for x in window)) if window else set()):
        parts = chunks.get(sym)
        if parts:
            ts = np.concatenate([p[0] for p in parts])
            c = np.concatenate([p[1] for p in parts])
            v = np.concatenate([p[2] for p in parts])
        else:
            ts, c, v = empty_i, empty_f, empty_i
        history[sym] = Bars(sym, ts, c, c, c, c, v)
    cutoff = np.datetime64(session.day)
    daily_past = {sym: type(x)(sym, *(getattr(x, a)[x.day < cutoff] for a in ("day", "o", "h", "l", "c", "v")))
                  for sym, x in daily.items()}
    pack = build_pack(session, history, daily_past, meta, params)
    del history, chunks, daily_past
    today = {s: b for s, b in today.items() if s in pack.symbols}
    syms = sorted(pack.symbols)
    grid = build_grid(today, syms, session.open_epoch, session.n_slots)
    beta = np.array([pack.symbols[s].beta for s in syms])
    return _Day(session, pack, today, grid, {s: i for i, s in enumerate(syms)}, beta, syms.index("SPY"))


def load_daily(path: str) -> dict:
    """radar.replay.load_daily_csv without pandas (same result; a test pins it): rows with a close, sorted by symbol
    and date (stable), volume NaN -> 0."""
    from radar.types import DailyBars

    def num(x: str) -> float:
        try:
            return float(x)
        except ValueError:
            return math.nan

    rows: dict[str, list] = defaultdict(list)
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            c = num(r["close"])
            if math.isnan(c):
                continue
            rows[r["symbol"]].append((r["date"], num(r["open"]), num(r["high"]), num(r["low"]), c, num(r["volume"])))
    out = {}
    for sym in sorted(rows):
        lst = sorted(rows[sym], key=lambda x: x[0])
        a = list(zip(*lst))
        out[sym] = DailyBars(sym, np.array(a[0], dtype="datetime64[D]"), np.array(a[1], dtype=float),
                             np.array(a[2], dtype=float), np.array(a[3], dtype=float), np.array(a[4], dtype=float),
                             np.nan_to_num(np.array(a[5], dtype=float)).astype(np.int64))
    return out


def _trim() -> None:
    """Hand freed heap back to the OS (glibc), so the container's memory accounting sees the real footprint."""
    with contextlib.suppress(Exception):
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)


def run_offset(cache: Cache, inv: dict, o: int, daily: dict, meta: dict, params: dict,
               max_rss_mb: float = MAX_RSS_MB) -> dict:
    from radar.baselines import base_sessions
    from radar.replay import _metrics

    usable, scored = inv["usable"], inv["scored"]
    sym_cache: dict[str, frozenset[str]] = {}
    base_cache: dict[str, dict] = {}

    def base_bars(x: str) -> dict:
        """(ts, c, v) per symbol of session x at offset o, kept while x is in the history window."""
        if x not in base_cache:
            bars = _session_bars(cache, inv, x, o, meta)
            sym_cache[x] = frozenset(bars)
            base_cache[x] = {s: (b.ts, b.c, b.v) for s, b in bars.items()}
        return base_cache[x]

    def symbols_of(x: str) -> frozenset[str]:
        if x not in sym_cache:
            sym_cache[x] = frozenset(_session_bars(cache, inv, x, o, meta))
        return sym_cache[x]

    eps_all, ticks_all, heats_all = [], [], []
    t0 = time.monotonic()
    for n, d in enumerate(scored):
        i = usable.index(d)
        window = usable[max(0, i - HISTORY):i]
        keep = set(window)
        base = {b.day.isoformat() for b in base_sessions(_session(d), params["baseline"]["sessions"])}
        for x in [x for x in base_cache if x not in keep or x not in base]:
            del base_cache[x]       # only the base sessions' (ts, c, v) are read; older window days keep their symbols
        for x in [x for x in sym_cache if x not in keep]:
            del sym_cache[x]
        day = prepare_day(d, window, symbols_of, base_bars, _session_bars(cache, inv, d, o, meta), daily, params, meta)
        eps, ticks, heats = simulate_day(day, params)
        slim = _Slim(day, {e["sym"] for e in eps})
        s = day.session
        for e in eps:
            e["day"] = slim
            e.update(offset=o, beta=float(slim.beta[slim.row[e["sym"]]]), T=real_time(s, o, e["entry_k"]),
                     X=real_time(s, o, e["exit_k"]))
        for h in heats:
            h.update(offset=o, beta=float(day.beta[day.row[h["sym"]]]), T=real_time(s, o, h["heat_k"]))
        eps_all += eps
        ticks_all += ticks
        heats_all += heats
        del day
        _trim()
        rss, peak = _mem_mb()
        if (n + 1) % 10 == 0 or n + 1 == len(scored):
            print(f"run: offset {o}: {n + 1}/{len(scored)} sessions, {len(eps_all)} entries, "
                  f"{time.monotonic() - t0:.0f} s, memory {rss:.0f} MB (peak {peak:.0f})", flush=True)
        if max_rss_mb and rss > max_rss_mb:
            raise Stop(f"run: memory {rss:.0f} MB is above the {max_rss_mb:.0f} MB guard: stopped")
    base_cache.clear()
    card = _metrics(eps_all, ticks_all, len(scored), params)
    half = len(scored) // 2
    card["splits"] = {}
    for name, part in (("first_half", scored[:half]), ("second_half", scored[half:])):
        ps = set(part)
        m = _metrics([e for e in eps_all if e["session"] in ps], [t for t in ticks_all if t["session"] in ps],
                     len(part), params)
        card["splits"][name] = {"sessions": len(part), "entries": m["entries"], "prec30": m.get("prec30"),
                                "mean_f30_bp": m.get("mean_f30_bp")}
    entries = [{k: v for k, v in e.items() if k != "day"} for e in eps_all]
    res = {"offset": o, "fingerprint": _fingerprint(inv), "card": card, "entries": entries, "heats": heats_all,
           "runtime_s": round(time.monotonic() - t0, 1), "peak_rss_mb": round(_mem_mb()[1], 1)}
    _write_json(cache.offset_result(o), res)
    return res


def score_events(cache: Cache, inv: dict) -> dict:
    """Real-time outcomes (pre-registration, outcome 2) for every entry and heating record of every offset."""
    entries, heats = [], []
    for o in OFFSETS:
        r = _read_json(cache.offset_result(o))
        entries += r["entries"]
        heats += r["heats"]
    by: dict[str, list[dict]] = defaultdict(list)
    for ev in entries + heats:
        by[ev["session"]].append(ev)
    for d in inv["scored"]:
        evs = by.get(d, [])
        if not evs:
            continue
        s = _session(d)
        rows, m = close_matrix(load_minutes(cache.minute(d)), s, {e["sym"] for e in evs} | {"SPY"})
        for ev in evs:
            ev["r"] = {}
            for name, (a, b) in REL.items():
                x = rel_return(rows, m, s, ev["sym"], ev["beta"], ev["dir"], ev["T"] + a, ev["T"] + b)
                ev["r"][name] = None if math.isnan(x) else x
    out = {"fingerprint": _fingerprint(inv), "scored": inv["scored"], "entries": entries, "heats": heats}
    _write_json(cache.events_path, out)
    return out


def run_complete(cache: Cache) -> bool:
    if not fetch_complete(cache) or not cache.events_path.exists():
        return False
    fp = _fingerprint(session_inventory(cache))
    return (_read_json(cache.events_path) or {}).get("fingerprint") == fp and all(
        (_read_json(cache.offset_result(o)) or {}).get("fingerprint") == fp for o in OFFSETS)


def stage_run(cache: Cache, *, max_rss_mb: float = MAX_RSS_MB, force: bool = False, clock: Callable[[], float] = _now,
              meta_path: str | Path = META_CSV) -> dict:
    """Replay every offset (resumable per offset) and score the outcomes. Like the fetch, it waits for the market to
    close (CPU and memory next to the live worker's scans) unless forced."""
    from radar.replay import load_meta

    params = _check_params()
    if run_complete(cache):
        print("run: already complete", flush=True)
        return {"scored": len(session_inventory(cache)["scored"]), "peak_rss_mb": round(_mem_mb()[1], 1)}
    if not force and session_near(clock()):
        raise Stop("paused: the regular session is near (the run works only outside 09:20-16:15 ET on trading days, "
                   "next to the live scans); start again after 16:15 ET to resume")
    if not fetch_complete(cache):
        raise Stop("the fetch is not complete: run `fetch` (or the radar-phase-study request) first")
    inv = session_inventory(cache, write=True)
    if not inv["scored"]:
        raise Stop("no scored session has usable bars and enough earlier sessions")
    print(f"run: {len(inv['scored'])} scored sessions {inv['scored'][0]}..{inv['scored'][-1]}, "
          f"{len(inv['usable'])} usable sessions, {len(inv['dropped'])} dropped", flush=True)
    daily = load_daily(str(cache.daily_path))
    meta = load_meta(str(meta_path))
    fp = _fingerprint(inv)
    for o in OFFSETS:
        prev = _read_json(cache.offset_result(o))
        if prev and prev.get("fingerprint") == fp:
            print(f"run: offset {o} already done", flush=True)
            continue
        cache.set_state(stage="run", offset=o)
        r = run_offset(cache, inv, o, daily, meta, params, max_rss_mb)
        print(f"run: offset {o} done in {r['runtime_s']} s: {r['card'].get('entries')} entries, "
              f"prec30 {r['card'].get('prec30')}", flush=True)
    ev = _read_json(cache.events_path)
    if not ev or ev.get("fingerprint") != fp:
        score_events(cache, inv)
    peak = _mem_mb()[1]
    print(f"run: complete; peak memory {peak:.0f} MB", flush=True)
    return {"scored": len(inv["scored"]), "peak_rss_mb": round(peak, 1)}


# ====================================================================== analysis (pre-registered)
def halves(scored: list[str]) -> tuple[set[str], set[str]]:
    h = len(scored) // 2
    return set(scored[:h]), set(scored[h:])


def stats(events: list[dict], key: str = "f30") -> dict:
    """n (events with the outcome), prec (share > 0), mean in bp, Wilson 95% interval of prec."""
    from radar.replay import wilson

    v = np.array([e["r"][key] for e in events if e.get("r") and e["r"].get(key) is not None], dtype=float)
    if not v.size:
        return {"n": 0, "prec": None, "bp": None, "ci": None}
    hits = int((v > 0).sum())
    return {"n": int(v.size), "prec": hits / v.size, "bp": float(v.mean()) * 1e4, "ci": wilson(hits, int(v.size))}


def clusters(entries: list[dict]) -> list[list[dict]]:
    """Pre-registered clusters: (session, symbol, direction), chained while T <= max(X, T + 15 min) so far."""
    by: dict[tuple, list[dict]] = defaultdict(list)
    for e in entries:
        by[(e["session"], e["sym"], e["dir"])].append(e)
    out = []
    for lst in by.values():
        lst = sorted(lst, key=lambda e: e["T"])
        cur, end = [lst[0]], max(lst[0]["X"], lst[0]["T"] + LINK_S)
        for e in lst[1:]:
            if e["T"] <= end:
                cur.append(e)
                end = max(end, e["X"], e["T"] + LINK_S)
            else:
                out.append(cur)
                cur, end = [e], max(e["X"], e["T"] + LINK_S)
        out.append(cur)
    return out


def firsts(cluster: list[dict]) -> dict[int, dict]:
    f: dict[int, dict] = {}
    for e in sorted(cluster, key=lambda e: e["T"]):
        f.setdefault(e["offset"], e)
    return f


def consensus(cls: list[list[dict]], k: int = K) -> list[dict]:
    """The k-th distinct offset's first entry in each cluster that reaches k offsets, with the cluster's offset-0
    first entry (or None) under "fixed"."""
    out = []
    for c in cls:
        f = firsts(c)
        if len(f) >= k:
            ek = sorted(f.values(), key=lambda e: e["T"])[k - 1]
            out.append({**ek, "fixed": f.get(0)})
    return out


def single_offset(cls: list[list[dict]]) -> list[dict]:
    return [min(c, key=lambda e: e["T"]) for c in cls if len({e["offset"] for e in c}) == 1]


def consensus_flap(rows: list[dict]) -> float | None:
    """(re-entries <= 30 min after the previous consensus entry's exit, same symbol and session, any direction
    + entries exiting <= 10 min after entering) / entries."""
    if not rows:
        return None
    by: dict[tuple, list[tuple[int, int]]] = defaultdict(list)
    for r in rows:
        by[(r["session"], r["sym"])].append((r["T"], r["X"]))
    flaps = 0
    for lst in by.values():
        lst.sort()
        flaps += sum(1 for a, b in zip(lst, lst[1:]) if b[0] - a[1] <= 1800)
        flaps += sum(1 for t, x in lst if x - t <= 600)
    return flaps / len(rows)


def early_share(entries: list[dict]) -> dict:
    """Winners (r30 > 0): mean r3 / mean r30 (ratio of means); also the 3 minutes before the entry."""
    w = [e for e in entries if e.get("r") and e["r"].get("f30") is not None and e["r"]["f30"] > 0
         and e["r"].get("f3") is not None]
    if not w:
        return {"n": 0, "share": None}
    r30 = np.mean([e["r"]["f30"] for e in w])
    r3 = np.mean([e["r"]["f3"] for e in w])
    pre = [e["r"]["pre3"] for e in w if e["r"].get("pre3") is not None]
    return {"n": len(w), "share": float(r3 / r30), "r30_bp": float(r30) * 1e4, "r3_bp": float(r3) * 1e4,
            "pre3_bp": float(np.mean(pre)) * 1e4 if pre else None}


def _verdict(enough: bool, ok: bool) -> str:
    return "NOT ENOUGH DATA" if not enough else ("PASS" if ok else "FAIL")


def evaluate(events: dict) -> dict:
    """Every pre-registered hypothesis per half, with its verdict (radar/docs/phase-study.md)."""
    scored = events["scored"]
    parts = halves(scored)
    names = ("first", "second")
    E = events["entries"]
    H = events["heats"]
    cls = clusters(E)
    cons = consensus(cls, K)
    fixed = [e for e in E if e["offset"] == 0]
    single = single_offset(cls)
    heat0 = [h for h in H if h["offset"] == 0]
    sel = lambda rows, p: [r for r in rows if r["session"] in p]   # noqa: E731

    h1 = {"halves": {}, "entries_per_day": len(cons) / len(scored) if scored else None, "flap": consensus_flap(cons)}
    enough, ok = True, True
    for nm, p in zip(names, parts):
        c, f = stats(sel(cons, p)), stats(sel(fixed, p))
        h1["halves"][nm] = {"consensus": c, "fixed": f}
        enough &= c["n"] >= MIN["h1"] and f["n"] >= MIN["h1"]
        ok &= bool(c["n"] and f["n"] and c["prec"] > f["prec"] and c["bp"] > f["bp"])
    epd, flap = h1["entries_per_day"], h1["flap"]
    ok &= epd is not None and 3.0 <= epd <= 12.0 and flap is not None and flap <= 0.06
    h1["verdict"] = _verdict(enough, ok)
    lag = np.array([(c["T"] - c["fixed"]["T"]) / 60 for c in cons if c["fixed"]])
    h1["timing"] = {"n": int(lag.size), "mean": float(lag.mean()) if lag.size else None,
                    "median": float(np.median(lag)) if lag.size else None,
                    "share_later": float((lag > 0).mean()) if lag.size else None,
                    "share_earlier": float((lag < 0).mean()) if lag.size else None,
                    "hist": {b: int(((lag >= lo) & (lag < hi)).sum()) for b, lo, hi in
                             (("<-5", -1e9, -5), ("-5..-1", -5, 0), ("0", 0, 0.5), ("1..4", 0.5, 5), ("5..14", 5, 15),
                              (">=15", 15, 1e9))},
                    "no_fixed_share": (sum(1 for c in cons if not c["fixed"]) / len(cons)) if cons else None}
    fixed_cls = [c for c in cls if any(e["offset"] == 0 for e in c)]
    h1["timing"]["fixed_without_consensus_share"] = (
        sum(1 for c in fixed_cls if len(firsts(c)) < K) / len(fixed_cls) if fixed_cls else None)

    h2 = {"halves": {}}
    enough, ok = True, True
    for nm, p in zip(names, parts):
        s = stats(sel(single, p))
        h2["halves"][nm] = s
        enough &= s["n"] >= MIN["h2"]
        ok &= bool(s["n"] and s["prec"] < 0.45)
    h2["verdict"] = _verdict(enough, ok)

    h3 = {"halves": {}}
    enough, ok = True, True
    for nm, p in zip(names, parts):
        a, e_, u = stats(sel(heat0, p)), stats(sel(fixed, p)), stats(sel([h for h in heat0 if not h["confirmed"]], p))
        h3["halves"][nm] = {"heating": a, "entries": e_, "unconfirmed": u,
                            "gap_pts": (a["prec"] - e_["prec"]) * 100 if a["n"] and e_["n"] else None}
        enough &= a["n"] >= MIN["h3_heat"] and e_["n"] >= MIN["h3_entries"] and u["n"] >= MIN["h3_unconfirmed"]
        ok &= bool(a["n"] and e_["n"] and u["n"] and abs(a["prec"] - e_["prec"]) <= 0.03 and u["prec"] < 0.45)
    h3["verdict"] = _verdict(enough, ok)

    h4 = {"halves": {}}
    enough, ok = True, True
    for nm, p in zip(names, parts):
        s = early_share(sel(fixed, p))
        h4["halves"][nm] = s
        enough &= s["n"] >= MIN["h4"]
        ok &= s["share"] is not None and s["share"] < 0.15
    h4["verdict"] = _verdict(enough, ok)

    exp = {"consensus_k2": stats(consensus(cls, 2)), "consensus_k4": stats(consensus(cls, 4)),
           "consensus_k3_all": stats(cons), "fixed_all": stats(fixed),
           "first_offset": stats([min(c, key=lambda e: e["T"]) for c in cls]),
           "per_offset": {o: stats([e for e in E if e["offset"] == o]) for o in OFFSETS},
           "heat_confirmed": stats([h for h in heat0 if h["confirmed"]]),
           "heat_unconfirmed": stats([h for h in heat0 if not h["confirmed"]]),
           "clusters": len(cls),
           "offsets_hist": {n: sum(1 for c in cls if len({e["offset"] for e in c}) == n) for n in range(1, 6)},
           "losers_pre3_bp": _mean_bp([e["r"]["pre3"] for e in fixed if e.get("r") and e["r"].get("f30") is not None
                                       and e["r"]["f30"] <= 0 and e["r"].get("pre3") is not None])}
    return {"h1": h1, "h2": h2, "h3": h3, "h4": h4, "exploratory": exp, "sessions": len(scored),
            "halves_sessions": [len(parts[0]), len(parts[1])]}


def _mean_bp(v: list[float]) -> float | None:
    return float(np.mean(v)) * 1e4 if v else None


# ====================================================================== report / status
def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x * 100:.1f}%"


def _bp(x: float | None) -> str:
    return "-" if x is None else f"{x:+.1f} bp"


def _s(st: dict) -> str:
    if not st or not st.get("n"):
        return "n=0"
    ci = st.get("ci") or [None, None]
    return f"{_pct(st['prec'])} [{_pct(ci[0])}-{_pct(ci[1])}], {_bp(st['bp'])}, n={st['n']}"


def render_report(cache: Cache) -> list[str]:
    ev = _read_json(cache.events_path)
    if not ev:
        return ["report: no results yet (status shows what is missing)"]
    res = evaluate(ev)
    inv = session_inventory(cache)
    plan = cache.plan() or {}
    sc = ev["scored"]
    L = [f"# Radar phase study (pre-registered: radar/docs/phase-study.md), {plan.get('source', '?')} data",
         f"sessions scored {len(sc)} ({sc[0]}..{sc[-1]}), halves {res['halves_sessions'][0]} + "
         f"{res['halves_sessions'][1]}; usable {len(inv['usable'])}; dropped {len(inv['dropped'])}"
         + (f" ({', '.join(f'{d}: {w}' for d, w in sorted(inv['dropped'].items())[:4])}"
            f"{'...' if len(inv['dropped']) > 4 else ''})" if inv["dropped"] else ""),
         f"symbols that entered: {len({e['sym'] for e in ev['entries']})}; engine {PARAMS['params_version']} "
         f"(notch 3), offsets {list(OFFSETS)} min"]
    c0 = (_read_json(cache.offset_result(0)) or {}).get("card", {})
    rec = (_read_json(SCORECARD_JSON) or {}).get("rec", {})
    L += ["", "## Baseline: offset 0 (the live grid) on the replay scorecard (5-minute grid)",
          f"this sample:        {c0.get('entries_per_day')}/day, prec30 {_pct(c0.get('prec30'))} (n={c0.get('prec30_n')}), "
          f"{_bp(c0.get('mean_f30_bp'))}, flap {_pct(c0.get('flap_rate'))}; halves "
          + ", ".join(f"{_pct(v.get('prec30'))} / {_bp(v.get('mean_f30_bp'))}" for v in c0.get("splits", {}).values()),
          f"recorded {PRODUCTION_60['label']}: {PRODUCTION_60['entries_per_day']}/day, prec30 "
          f"{_pct(PRODUCTION_60['prec30'])}, {_bp(PRODUCTION_60['mean_f30_bp'])}, flap {_pct(PRODUCTION_60['flap_rate'])}"]
    if rec:
        L.append(f"recorded docs/replay-scorecard-sm2.json ({rec.get('sessions')} sessions): {rec.get('entries_per_day')}/day, "
                 f"prec30 {_pct(rec.get('prec30'))}, {_bp(rec.get('mean_f30_bp'))}, flap {_pct(rec.get('flap_rate'))}")
    h1 = res["h1"]
    L += ["", "## Hypotheses (outcomes in real time on 1-minute closes; prec30 [Wilson 95%], mean move, n)",
          f"H1 consensus (enter when {K} of 5 offsets agree) vs fixed grid (offset 0)"]
    for nm, v in h1["halves"].items():
        L.append(f"  {nm} half: consensus {_s(v['consensus'])} | fixed {_s(v['fixed'])}")
    t = h1["timing"]
    L += [f"  whole sample: {h1['entries_per_day']:.2f} entries/day (target 3-12), flap {_pct(h1['flap'])} (<= 6%)"
          if h1["entries_per_day"] is not None else "  whole sample: no consensus entries",
          f"  timing vs the fixed grid (n={t['n']}): mean {t['mean'] if t['mean'] is None else round(t['mean'], 2)} min, "
          f"median {t['median']}, later {_pct(t['share_later'])}, earlier {_pct(t['share_earlier'])}; "
          + " ".join(f"{k}:{v}" for k, v in t["hist"].items()),
          f"  consensus without an offset-0 entry {_pct(t['no_fixed_share'])}; offset-0 entries never reaching "
          f"consensus {_pct(t['fixed_without_consensus_share'])}",
          f"  H1 VERDICT: {h1['verdict']}",
          "H2 entries seen in exactly one offset (prec30 < 45% in each half)"]
    for nm, v in res["h2"]["halves"].items():
        L.append(f"  {nm} half: {_s(v)}")
    L += [f"  H2 VERDICT: {res['h2']['verdict']}",
          "H3 warming-up names at the heating bar vs entries (within 3 pts) and never-confirmed (< 45%), offset 0"]
    for nm, v in res["h3"]["halves"].items():
        gap = v["gap_pts"]
        L.append(f"  {nm} half: heating {_s(v['heating'])} | entries {_pct(v['entries']['prec'])} "
                 f"(gap {'-' if gap is None else f'{gap:+.1f} pts'}) | never confirmed {_s(v['unconfirmed'])}")
    L += [f"  H3 VERDICT: {res['h3']['verdict']}",
          "H4 winners' share of the 30-minute move made in the first 3 minutes (< 15% in each half), offset 0"]
    for nm, v in res["h4"]["halves"].items():
        L.append(f"  {nm} half: share {_pct(v['share'])}, first 3 min {_bp(v.get('r3_bp'))} of {_bp(v.get('r30_bp'))}, "
                 f"n={v['n']}" if v["n"] else f"  {nm} half: n=0")
    L.append(f"  H4 VERDICT: {res['h4']['verdict']}")
    x = res["exploratory"]
    L += ["", "## Exploratory (NOT pre-registered; no verdicts, many comparisons)",
          f"clusters {x['clusters']}; offsets per cluster " + " ".join(f"{k}:{v}" for k, v in x["offsets_hist"].items()),
          f"consensus K=2: {_s(x['consensus_k2'])}", f"consensus K=3 (whole): {_s(x['consensus_k3_all'])}",
          f"consensus K=4: {_s(x['consensus_k4'])}", f"enter at the first offset that fires: {_s(x['first_offset'])}"]
    for o, v in x["per_offset"].items():
        card = (_read_json(cache.offset_result(o)) or {}).get("card", {})
        L.append(f"offset {o}: real time {_s(v)}; 5-min grid {card.get('entries_per_day')}/day, prec30 "
                 f"{_pct(card.get('prec30'))}, flap {_pct(card.get('flap_rate'))}")
    w = [res["h4"]["halves"][n].get("pre3_bp") for n in ("first", "second")]
    L += [f"heating that confirmed: {_s(x['heat_confirmed'])}; never confirmed: {_s(x['heat_unconfirmed'])}",
          f"3 minutes before entry (offset 0): winners {', '.join(_bp(v) for v in w)} (halves), losers {_bp(x['losers_pre3_bp'])}",
          "", "## Caveats",
          "- H1 was picked from many variants on 18 sessions: expect regression to the mean. PASS is a point-estimate",
          "  rule, not significance; offsets share the same minutes, so their entries are correlated.",
          "- One market period; bars are FMP 1-minute sums (live scans use Yahoo by default); no spreads or option prices.",
          "- A PASS makes a live shadow test a candidate, nothing more: engine changes still need the replay rule.",
          "Not financial advice: rule checklists and measured patterns only."]
    return L


def render_status(cache: Cache, log_lines: int = 0) -> list[str]:
    L = [f"phase study cache: {cache.root}"]
    if not cache.root.exists():
        return L + ["  nothing cached (no directory)"]
    plan = cache.plan()
    st = cache.state()
    running = cache.locked_by_other()
    status = st.get("status", "-")
    if status == "running" and not running:
        status = "interrupted (the process is gone, e.g. a deploy recreated the container): start again to resume"
    L.append(f"  state: {status}; stage {st.get('stage', '-')}; since {st.get('started_at', '-')}; "
             f"updated {st.get('updated_at', '-')}" + (f"; {st['message']}" if st.get("message") else ""))
    if plan is None:
        return L + ["  no plan yet"]
    L.append(f"  plan ({plan.get('source')}, {plan.get('created_at')}): {len(plan['sessions'])} sessions "
             f"{plan['sessions'][0]}..{plan['sessions'][-1]}, {len(plan['scored'])} scored, {len(plan['symbols'])} symbols")
    if plan.get("source") == "fmp":
        w = cache.windows()
        done = [v for v in w.values() if v["status"] == "done"]
        nh = [v for v in w.values() if v["status"] == "no_history"]
        failed = sorted({s for v in done for s in v.get("failed", [])})
        L.append(f"  fetch: daily {'yes' if cache.daily_path.exists() else 'no'}; windows {len(done)} done, "
                 f"{len(nh)} beyond FMP's history, {len(plan['windows']) - len(w)} to go"
                 + (f"; failed symbols {len(failed)}: {' '.join(failed[:8])}" if failed else ""))
        if nh:
            first_with = min((d for v in done for d in v["sessions"]), default=None)
            L.append(f"  FMP 1-minute history reaches back to {first_with}")
    minute = sorted(p.stem for p in (cache.root / "minute").glob("*.npz"))
    L.append(f"  sessions with 1-minute bars: {len(minute)}" + (f" ({minute[0]}..{minute[-1]})" if minute else ""))
    offs = [o for o in OFFSETS if cache.offset_result(o).exists()]
    L.append(f"  run: offsets done {offs}; outcomes {'scored' if cache.events_path.exists() else 'not yet'}"
             + (f"; peak memory {st['peak_rss_mb']} MB" if st.get("peak_rss_mb") else ""))
    size = sum(p.stat().st_size for p in cache.root.rglob("*") if p.is_file())
    L.append(f"  disk: {size / 1e6:.0f} MB")
    if log_lines and cache.log_path.exists():
        tail = cache.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-log_lines:]
        L += ["  log (last lines):"] + [f"    {x}" for x in tail]
    return L


def stage_clean(cache: Cache) -> str:
    root = cache.root.resolve()
    if not root.exists():
        return "clean: nothing to delete"
    if root.name != CACHE_NAME and not (root / MARKER).exists():
        raise Stop(f"clean: {root} is not a phase-study cache (no {MARKER}); nothing deleted")
    if not (root / MARKER).exists() or root == Path(BACKUP_DIR).resolve() or len(root.parts) < 3:
        raise Stop(f"clean: {root} does not carry the study's marker; nothing deleted")
    if cache.locked_by_other():
        raise Stop("clean: a phase-study process is running; nothing deleted")
    shutil.rmtree(root)
    return f"clean: deleted {root}"


# ====================================================================== CLI
def preflight(cache: Cache, now: float | None = None) -> tuple[bool, str]:
    now = _now() if now is None else now
    if cache.root.exists() and cache.locked_by_other():
        return False, "already running (radar-phase-report shows its progress)"
    if run_complete(cache):
        return True, "finished already: radar-phase-report prints the report (starting again only re-checks)"
    if session_near(now):
        return False, ("refused: the regular session is near; the study runs only outside 09:20-16:15 ET on trading "
                       "days (production shares the FMP key and the radar scans then). Start it after 16:15 ET.")
    if not os.environ.get("FMP_API_KEY") and not fetch_complete(cache):
        return False, "refused: FMP_API_KEY is not set in this container"
    return True, "ok to start"


def _detach_output(cache: Cache) -> None:
    cache.init()
    fh = open(cache.log_path, "a", buffering=1, encoding="utf-8")
    sys.stdout = sys.stderr = fh


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m radar.tools.phase_study", description=__doc__.splitlines()[0])
    ap.add_argument("stage", choices=["fetch", "run", "report", "status", "clean", "auto", "preflight", "import"])
    ap.add_argument("--dir", default=DEFAULT_DIR, help=f"cache directory (default {DEFAULT_DIR})")
    ap.add_argument("--sessions", type=int, default=N_SESSIONS, help="scored sessions (new plan only)")
    ap.add_argument("--seed", type=int, default=SEED, help="earlier sessions that only seed baselines (new plan only)")
    ap.add_argument("--rps", type=float, default=MAX_RPS, help=f"requests per second, at most {MAX_RPS}")
    ap.add_argument("--budget", type=int, default=BUDGET, help="requests this run, then a clean stop")
    ap.add_argument("--force", action="store_true", help="fetch / run even near the regular session")
    ap.add_argument("--max-rss-mb", type=float, default=MAX_RSS_MB, help="run stops itself above this memory")
    ap.add_argument("--log", action="store_true", help="write output to the cache's log.txt (detached runs)")
    ap.add_argument("--log-lines", type=int, default=0, help="status: also print the last lines of the log")
    ap.add_argument("--minute", help="import: 1-minute bars CSV(.gz)")
    ap.add_argument("--five", help="import: 5-minute seed bars CSV(.gz)")
    ap.add_argument("--daily", help="import: daily bars CSV(.gz)")
    args = ap.parse_args(argv)
    cache = Cache(args.dir)

    if args.stage == "status":
        print("\n".join(render_status(cache, args.log_lines)))
        return 0
    if args.stage == "report":
        st = cache.state()
        if not cache.events_path.exists() or (st.get("status") == "running" and cache.locked_by_other()):
            print("\n".join(render_status(cache, log_lines=args.log_lines or 12)))
            return 0
        print("\n".join(render_status(cache)))
        print()
        print("\n".join(render_report(cache)))
        return 0
    if args.stage == "preflight":
        ok, why = preflight(cache)
        print(f"phase study: {why}")
        return 0 if ok else 3
    if args.stage == "clean":
        try:
            print(stage_clean(cache))
            return 0
        except Stop as e:
            print(str(e), file=sys.stderr)
            return 1
    if args.log:
        _detach_output(cache)
    _be_nice()
    try:
        with cache.lock():
            cache.set_state(status="running", stage=args.stage, pid=os.getpid(), started_at=_iso(), message="")
            try:
                if args.stage == "import":
                    if not (args.minute and args.daily):
                        raise Stop("import needs --minute and --daily")
                    stage_import(cache, args.minute, args.daily, args.five, args.sessions if args.sessions != N_SESSIONS else None)
                if args.stage in ("fetch", "auto"):
                    cache.set_state(stage="fetch")
                    stage_fetch(cache, rps=args.rps, budget=args.budget, n_scored=args.sessions, seed=args.seed,
                                force=args.force)
                if args.stage in ("run", "auto"):
                    cache.set_state(stage="run")
                    r = stage_run(cache, max_rss_mb=args.max_rss_mb, force=args.force)
                    cache.set_state(peak_rss_mb=r["peak_rss_mb"])
            except Stop as e:
                cache.set_state(status="stopped", message=str(e))
                print(f"phase study: {e}", flush=True)
                return 1
            except Exception as e:  # noqa: BLE001 - recorded for the status request, masked
                cache.set_state(status="failed", message=mask(f"{type(e).__name__}: {e}", os.environ.get("FMP_API_KEY")))
                print(f"phase study failed: {mask(e, os.environ.get('FMP_API_KEY'))}", flush=True)
                return 1
            done = args.stage in ("run", "auto") or args.stage == "import"
            cache.set_state(status="finished" if done else "fetched", message="")
            print(f"phase study: {args.stage} finished", flush=True)
            return 0
    except Stop as e:
        print(f"phase study: {e}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
