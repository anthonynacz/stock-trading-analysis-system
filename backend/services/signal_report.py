"""Signal report: do the engine's signals, news sentiment first, predict market-adjusted forward returns?

    python -m services.signal_report [--days 180] [--signals "Positive News Sentiment,Negative News Sentiment"] [--json]

Read-only. It issues SELECT statements only (a cursor hook refuses anything else, and on Postgres the session is
opened with default_transaction_read_only and a statement_timeout), never imports the scheduler and writes
nothing. Its output is meant for a public log: signal names, tickers and aggregate numbers only.
Measured patterns, not advice.

Returns (`forward_returns`)
  Session calendar = SPY's bars in quant_daily_bars. s0 = the first session on or after the rec date.
  close entry  adjusted close of s0 -> adjusted close of s0+k (k = 1, 5, 20 sessions). Where the ticker's bars
               are missing, the raw return of recommendation_outcomes (its entry is the captured price) is used
               and counted. The stored signals are those of the row's last write (created_at, mostly the 16:30 ET
               run, after the close): that close predates news published between 16:00 and the write, so this
               entry can credit the signal with an after-hours reaction nobody could trade at that price.
  open entry   open of the first session AFTER the rec date (dividend-adjusted with that day's adj/close), held
               to the close of the k-th session: the price someone could trade after seeing the rec. No fallback.
  adjustment   minus SPY over the same entry/exit prices; a second line minus the ticker's sector ETF
               (config.SECTOR_ETFS via universe_stocks -> sectors) where known.
  direction    every statistic is signed by the signal's points (bearish signal: a fall is a hit).

Same-day baseline: for each date with both groups, mean adjusted return (signal direction) of recs WITH the
signal minus recs WITHOUT it, averaged over dates; 95% interval from a moving-block bootstrap over dates
(block = horizon, BOOT_REPS draws, fixed seed). Episodes: the first day of each run of consecutive rec dates on
which a ticker carries the signal (a news signal persists up to 48 h and recs repeat daily).

Exploratory sentiment variants (fixed before any result was seen; not to be tuned on this report). For each rec
(ticker-day), the ticker's linked articles (news_ticker_relevance) with published_at in [t - 48 h, t) AND
detected_at <= t, t = the rec's generation time (max(created_at, revised_at)), sentiment NULL counted as 0
like the engine:
  engine    plain mean of the 100 most recent articles (what NewsScanner.get_sentiment_summary computes)
  rel07     plain mean over articles with relevance >= 0.7 only
  decay12   weighted mean, weight = relevance x 0.5 ** (age_hours / 12)
  distinct  near-duplicates collapsed: same first 8 normalised headline words (lowercase, letters/digits) within
            24 h of the story's first article = one story scored by its articles' mean; plain mean over stories
Each is scored against the open-entry SPY-adjusted return: per date Spearman rank correlation over the names
with a value (>= MIN_NAMES_PER_DATE), averaged over dates (information coefficient, Newey-West t with lag k-1),
plus the pooled mean return of the per-date top and bottom quintile, and each variant's per-date IC minus the
engine's. 3 variants x 3 horizons are compared with the engine: about one |t| >= 2 can be expected by chance.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import re
import signal as _signal
import sys
import time as _time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import numpy as np
from sqlalchemy import bindparam, create_engine, event, select
from sqlalchemy.engine import Engine, make_url

# ── Constants ────────────────────────────────────────────────────────────────
DEFAULT_DAYS = 180
DEFAULT_SIGNALS = ("Positive News Sentiment", "Negative News Sentiment")
NEWS_SIGNALS = DEFAULT_SIGNALS
HORIZONS = (1, 5, 20)
MIN_EPISODES = 30          # fewer episodes with a matured return: "not enough data"
MIN_DATES = 20             # fewer dates with both groups (or with an IC): "not enough data"
MIN_NAMES_PER_DATE = 5     # names with a value on a date before that date gets an IC / quintiles
BOOT_REPS = 1000
BOOT_SEED = 7
CONTEXT_ROWS = 28          # rows of the all-signals table (by count); the rest are summed up in one line
WINDOW_H = 48              # the engine's news window
ENGINE_ARTICLE_CAP = 100   # get_recent_news(limit=100)
REL_MIN = 0.7
DECAY_HALF_LIFE_H = 12.0
STORY_WORDS = 8
STORY_WINDOW_H = 24.0
VARIANTS = ("engine", "rel07", "decay12", "distinct")
TIME_LIMIT_S = 600         # hard limit inside the process (SIGALRM); deploy.sh adds `timeout` as a backstop
STATEMENT_TIMEOUT_MS = 60_000
NEWS_CHUNK_DAYS = 14       # news is read in published_at windows of this size, streamed
STREAM_ROWS = 5000
ET = ZoneInfo("America/New_York")

_DETAIL_RE = re.compile(r"Avg sentiment\s*([+-]?\d+(?:\.\d+)?)\s*across\s*(\d+)\s*articles", re.I)
_WORD_RE = re.compile(r"[a-z0-9]+")


# ── Parsing ──────────────────────────────────────────────────────────────────

def parse_signals(raw: Any) -> dict[str, tuple[float, str]]:
    """{name: (points, detail)} from a stored signals value. Accepts a list of dicts (key "signal", legacy
    "name"), a JSON string of one, or a dict holding "signals"; the first occurrence of a name wins."""
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if isinstance(raw, dict):
        raw = raw.get("signals") or []
    out: dict[str, tuple[float, str]] = {}
    if not isinstance(raw, list):
        return out
    for s in raw:
        if not isinstance(s, dict):
            continue
        name = s.get("signal") or s.get("name")
        if not name or name in out:
            continue
        try:
            pts = float(s.get("points") or 0)
        except (TypeError, ValueError):
            pts = 0.0
        out[str(name)] = (pts if math.isfinite(pts) else 0.0, str(s.get("detail") or ""))
    return out


def parse_news_detail(detail: str) -> tuple[float | None, int | None, bool]:
    """(avg sentiment, article count, halved) from "Avg sentiment +0.412 across 7 articles[ (halved ...)]"."""
    m = _DETAIL_RE.search(detail or "")
    halved = "halved" in (detail or "").lower()
    if not m:
        return None, None, halved
    return float(m.group(1)), int(m.group(2)), halved


def story_key(headline: str | None) -> str:
    return " ".join(_WORD_RE.findall((headline or "").lower())[:STORY_WORDS])


# ── Statistics ───────────────────────────────────────────────────────────────

def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return (float("nan"), float("nan"))
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, mid - half), min(1.0, mid + half))


def _rank(a: np.ndarray) -> np.ndarray:
    order = np.argsort(a, kind="mergesort")
    _, inv, counts = np.unique(a[order], return_inverse=True, return_counts=True)
    ends = np.cumsum(counts)
    avg = (ends - counts + ends - 1) / 2.0
    r = np.empty(len(a))
    r[order] = avg[inv]
    return r


def spearman(x: Iterable[float], y: Iterable[float]) -> float | None:
    xa, ya = np.asarray(list(x), float), np.asarray(list(y), float)
    if len(xa) < 3:
        return None
    rx, ry = _rank(xa), _rank(ya)
    if rx.std() == 0 or ry.std() == 0:
        return None
    return float(np.corrcoef(rx, ry)[0, 1])


def newey_west_t(v: Iterable[float], lag: int) -> float | None:
    a = np.asarray(list(v), float)
    n = len(a)
    if n < 3:
        return None
    e = a - a.mean()
    s = float(e @ e) / n
    for j in range(1, min(lag, n - 1) + 1):
        s += 2 * (1 - j / (lag + 1)) * float(e[j:] @ e[:-j]) / n
    if s <= 0:
        return None
    return float(a.mean() / math.sqrt(s / n))


def block_bootstrap_ci(v: Iterable[float], block: int, reps: int = BOOT_REPS,
                       seed: int = BOOT_SEED) -> tuple[float, float] | None:
    """95% interval of the mean of a date-ordered series by a moving-block bootstrap (block = horizon)."""
    a = np.asarray(list(v), float)
    m = len(a)
    if m < 3:
        return None
    b = max(1, min(block, m))
    nb = math.ceil(m / b)
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, m - b + 1, size=(reps, nb))
    idx = (starts[:, :, None] + np.arange(b)).reshape(reps, nb * b)[:, :m]
    means = a[idx].mean(axis=1)
    return (float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)))


# ── Rows and forward returns ─────────────────────────────────────────────────

@dataclass
class Rec:
    id: int
    date: date
    ticker: str
    gen: datetime                                   # UTC, the time the stored signals were computed
    signals: dict[str, tuple[float, str]]
    etf: str | None = None
    # (entry, k) -> {"raw", "spy", "sect"}; entry "close" | "open"
    ret: dict[tuple[str, int], dict[str, float | None]] = field(default_factory=dict)
    src: dict[int, str] = field(default_factory=dict)  # close-entry source per k: bars | outcome | missing | pending
    episode: dict[str, bool] = field(default_factory=dict)


class Bars:
    """Per-ticker {date: (open, close, adj)} with the SPY session calendar."""

    def __init__(self, rows: dict[str, dict[date, tuple[float, float, float | None]]]):
        self.rows = rows
        self.cal: list[date] = sorted(rows.get("SPY", {}))

    def _px(self, t: str, d: date, kind: str) -> float | None:
        """Adjusted price: 'close' = adj close; 'open' = open x adj/close of that day."""
        r = self.rows.get(t, {}).get(d)
        if r is None:
            return None
        o, c, a = r
        if a is None or not math.isfinite(a) or not c:
            a = c
        if kind == "open":
            return o * a / c if c else None
        return a

    def ret(self, t: str, d0: date, k0: str, d1: date) -> float | None:
        p0, p1 = self._px(t, d0, k0), self._px(t, d1, "close")
        if p0 is None or p1 is None or p0 <= 0:
            return None
        # A ticker missing adj_close on only one end: use plain closes for both (adj/close mixes are wrong).
        r0, r1 = self.rows[t][d0], self.rows[t][d1]
        if (r0[2] is None) != (r1[2] is None):
            p0 = r0[0] if k0 == "open" else r0[1]
            p1 = r1[1]
        return p1 / p0 - 1

    def entry_exit(self, rec_date: date, entry: str, k: int) -> tuple[date, date] | None:
        """(entry session, exit session) or None while the horizon has not matured."""
        s0 = bisect.bisect_left(self.cal, rec_date)
        if entry == "close":
            i0, i1 = s0, s0 + k
        else:
            s1 = s0 + 1 if s0 < len(self.cal) and self.cal[s0] == rec_date else s0
            i0, i1 = s1, s1 + k - 1
        if i1 >= len(self.cal) or i0 >= len(self.cal):
            return None
        return self.cal[i0], self.cal[i1]


def forward_returns(recs: list[Rec], bars: Bars, outcomes: dict[int, dict[int, float | None]]) -> None:
    for r in recs:
        for entry in ("close", "open"):
            for k in HORIZONS:
                ee = bars.entry_exit(r.date, entry, k)
                if ee is None:
                    if entry == "close":
                        r.src[k] = "pending"
                    continue
                d0, d1 = ee
                spy = bars.ret("SPY", d0, entry, d1)
                raw = bars.ret(r.ticker, d0, entry, d1)
                src = "bars"
                if raw is None and entry == "close":
                    o = outcomes.get(r.id, {}).get(k)
                    raw, src = (o, "outcome") if o is not None else (None, "missing")
                if entry == "close":
                    r.src[k] = src
                if raw is None or spy is None:
                    continue
                etf_r = bars.ret(r.etf, d0, entry, d1) if r.etf else None
                r.ret[(entry, k)] = {"raw": raw, "spy": raw - spy,
                                     "sect": (raw - etf_r) if etf_r is not None else None}


def mark_episodes(recs: list[Rec]) -> None:
    """r.episode[name] = True on the first rec date of each run of consecutive rec dates (the global list of
    dates with recs) on which the ticker carries the signal."""
    dates = sorted({r.date for r in recs})
    prev_date = {d: (dates[i - 1] if i else None) for i, d in enumerate(dates)}
    have = {(r.ticker, r.date): r for r in recs}
    for r in recs:
        p = prev_date[r.date]
        prev = have.get((r.ticker, p)) if p else None
        for name in r.signals:
            r.episode[name] = not (prev is not None and name in prev.signals)


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def _val(r: Rec, entry: str, k: int, adj: str) -> float | None:
    x = r.ret.get((entry, k))
    return None if x is None else x.get(adj)


def directional_stats(rows: list[tuple[int, float, float | None]]) -> dict:
    """rows: (direction, adjusted return, raw return). Hit = return in the signal's direction > 0."""
    v = np.array([d * a for d, a, _ in rows], float)
    raw = np.array([d * w for d, _, w in rows if w is not None], float)
    n = len(v)
    if n == 0:
        return {"n": 0}
    k = int((v > 0).sum())
    lo, hi = wilson(k, n)
    return {"n": n, "hit": k / n, "hit_lo": lo, "hit_hi": hi, "mean": float(v.mean()), "median": float(np.median(v)),
            "raw_hit": float((raw > 0).mean()) if len(raw) else None,
            "raw_mean": float(raw.mean()) if len(raw) else None}


def same_day_diff(recs: list[Rec], name: str, direction: int, entry: str, k: int, adj: str,
                  episodes_only: bool = False, boot: bool = True) -> dict:
    """Mean over dates of direction x (mean adj return WITH the signal - WITHOUT it), dates with both groups."""
    by_date: dict[date, tuple[list[float], list[float]]] = defaultdict(lambda: ([], []))
    for r in recs:
        x = _val(r, entry, k, adj)
        if x is None:
            continue
        if name in r.signals:
            if episodes_only and not r.episode.get(name, True):
                continue
            by_date[r.date][0].append(x)
        else:
            by_date[r.date][1].append(x)
    diffs = [direction * (float(np.mean(w)) - float(np.mean(wo)))
             for d, (w, wo) in sorted(by_date.items()) if w and wo]
    out: dict[str, Any] = {"dates": len(diffs), "diff": float(np.mean(diffs)) if diffs else None, "ci": None}
    if boot and len(diffs) >= 3:
        out["ci"] = block_bootstrap_ci(diffs, k)
    return out


def signal_block(recs: list[Rec], name: str) -> dict:
    """Every statistic of one signal: per horizon, close/SPY, open/SPY, close/sector, episodes close/SPY."""
    with_sig = [r for r in recs if name in r.signals]
    pts = [r.signals[name][0] for r in with_sig]
    direction = _sign(sum(pts))
    out: dict[str, Any] = {
        "signal": name, "n": len(with_sig), "ticker_days": len({(r.ticker, r.date) for r in with_sig}),
        "tickers": len({r.ticker for r in with_sig}), "episodes": sum(1 for r in with_sig if r.episode.get(name)),
        "avg_points": float(np.mean(pts)) if pts else None, "direction": direction,
        "halved": sum(1 for r in with_sig if "halved" in r.signals[name][1].lower()), "rows": {},
    }
    lines = (("close", "spy", False), ("open", "spy", False), ("close", "sect", False), ("close", "spy", True))
    for k in HORIZONS:
        for entry, adj, ep in lines:
            rows = []
            for r in with_sig:
                p = r.signals[name][0]
                x = _val(r, entry, k, adj)
                if x is None or p == 0 or (ep and not r.episode.get(name)):
                    continue
                rows.append((_sign(p), x, _val(r, entry, k, "raw")))
            st = directional_stats(rows)
            st["same_day"] = same_day_diff(recs, name, direction, entry, k, adj, episodes_only=ep) if direction \
                else {"dates": 0, "diff": None, "ci": None}
            out["rows"][f"T+{k} {entry} {adj}{' ep' if ep else ''}"] = st
    return out


def context_table(recs: list[Rec]) -> list[dict]:
    counts: dict[str, list[Rec]] = defaultdict(list)
    for r in recs:
        for name in r.signals:
            counts[name].append(r)
    out = []
    for name, rs in sorted(counts.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        pts = [r.signals[name][0] for r in rs]
        d = _sign(sum(pts))
        row: dict[str, Any] = {"signal": name, "n": len(rs), "ticker_days": len({(r.ticker, r.date) for r in rs}),
                               "tickers": len({r.ticker for r in rs}), "episodes": sum(r.episode.get(name, False)
                                                                                      for r in rs),
                               "avg_points": float(np.mean(pts))}
        for k in HORIZONS:
            v = [_sign(r.signals[name][0]) * x for r in rs
                 if (x := _val(r, "close", k, "spy")) is not None and r.signals[name][0] != 0]
            row[f"t{k}_mean"] = float(np.mean(v)) if v else None
            row[f"t{k}_hit"] = float(np.mean(np.array(v) > 0)) if v else None
            row[f"t{k}_n"] = len(v)
            row[f"t{k}_day"] = (same_day_diff(recs, name, d, "close", k, "spy", boot=False)["diff"] if d else None)
        out.append(row)
    return out


def _day_means(recs: list[Rec], entry: str, k: int) -> dict[date, float]:
    acc: dict[date, list[float]] = defaultdict(list)
    for r in recs:
        x = _val(r, entry, k, "spy")
        if x is not None:
            acc[r.date].append(x)
    return {d: float(np.mean(v)) for d, v in acc.items()}


def dose_response(recs: list[Rec], names: tuple[str, ...] = NEWS_SIGNALS) -> dict:
    """News signals pooled, return in the signal's direction minus the day's average rec (close entry, SPY-adj)."""
    day = {k: _day_means(recs, "close", k) for k in HORIZONS}
    items = []
    for r in recs:
        for name in names:
            if name not in r.signals:
                continue
            p, detail = r.signals[name]
            avg, cnt, halved = parse_news_detail(detail)
            d = _sign(p) or (1 if "Positive" in name else -1)
            vals = {}
            for k in HORIZONS:
                x = _val(r, "close", k, "spy")
                vals[k] = d * (x - day[k][r.date]) if x is not None else None
            items.append({"sign": "positive" if d > 0 else "negative", "points": abs(p), "halved": halved,
                          "avg": abs(avg) if avg is not None else None, "count": cnt, "ep": r.episode.get(name, False),
                          "v": vals})

    def bucket(key: str, it: dict) -> str | None:
        if key == "sign":
            return it["sign"]
        if key == "points":
            if it["halved"]:
                return "halved"
            p = it["points"]
            return "5-8" if p <= 8 else "9-12" if p <= 12 else "13-15"
        if key == "avg":
            a = it["avg"]
            if a is None:
                return None
            return "0.3-0.4" if a < 0.4 else "0.4-0.5" if a < 0.5 else "0.5-0.7" if a < 0.7 else "0.7+"
        c = it["count"]
        if c is None:
            return None
        return "1-2" if c <= 2 else "3-5" if c <= 5 else "6-11" if c <= 11 else "12+"

    order = {"sign": ("positive", "negative"), "points": ("5-8", "9-12", "13-15", "halved"),
             "avg": ("0.3-0.4", "0.4-0.5", "0.5-0.7", "0.7+"), "count": ("1-2", "3-5", "6-11", "12+")}
    out: dict[str, Any] = {"n": len(items), "parsed": sum(1 for it in items if it["avg"] is not None), "tables": {}}
    for key, labels in order.items():
        rows = []
        for lab in labels:
            sel = [it for it in items if bucket(key, it) == lab]
            row: dict[str, Any] = {"bucket": lab, "n": len(sel), "episodes": sum(it["ep"] for it in sel)}
            for k in HORIZONS:
                v = [it["v"][k] for it in sel if it["v"][k] is not None]
                row[f"t{k}"] = float(np.mean(v)) if v else None
                row[f"t{k}_n"] = len(v)
            v5 = [it["v"][5] for it in sel if it["v"][5] is not None]
            row["t5_hit"] = float(np.mean(np.array(v5) > 0)) if v5 else None
            rows.append(row)
        out["tables"][key] = rows
    for k in HORIZONS:
        pairs = [(it["avg"], it["v"][k]) for it in items if it["avg"] is not None and it["v"][k] is not None]
        out[f"rho_avg_t{k}"] = spearman([a for a, _ in pairs], [b for _, b in pairs]) if len(pairs) >= 10 else None
        out[f"rho_n_t{k}"] = len(pairs)
    return out


# ── Sentiment variants (exploratory, fixed set) ──────────────────────────────

@dataclass
class Articles:
    """One ticker's linked articles, ascending by published time (epoch seconds)."""
    ts: list[float] = field(default_factory=list)
    detected: list[float] = field(default_factory=list)
    sent: list[float] = field(default_factory=list)
    rel: list[float] = field(default_factory=list)
    key: list[str] = field(default_factory=list)

    def sort(self) -> None:
        order = sorted(range(len(self.ts)), key=self.ts.__getitem__)
        for name in ("ts", "detected", "sent", "rel", "key"):
            col = getattr(self, name)
            setattr(self, name, [col[i] for i in order])


def sentiment_variants(arts: Articles | None, as_of: datetime) -> tuple[dict[str, float | None], int]:
    """Each variant's value at `as_of` (None when it has no article) and the number of articles published
    before `as_of` but detected after it (excluded: the engine could not have seen them)."""
    out: dict[str, float | None] = {v: None for v in VARIANTS}
    if arts is None or not arts.ts:
        return out, 0
    t = as_of.timestamp()
    lo = bisect.bisect_left(arts.ts, t - WINDOW_H * 3600)
    hi = bisect.bisect_left(arts.ts, t)            # published strictly before as_of
    idx = [i for i in range(lo, hi) if arts.detected[i] <= t]
    late = (hi - lo) - len(idx)
    if not idx:
        return out, late
    recent = idx[-ENGINE_ARTICLE_CAP:]
    out["engine"] = float(np.mean([arts.sent[i] for i in recent]))
    r07 = [arts.sent[i] for i in idx if arts.rel[i] >= REL_MIN]
    out["rel07"] = float(np.mean(r07)) if r07 else None
    w = np.array([arts.rel[i] * 0.5 ** ((t - arts.ts[i]) / 3600 / DECAY_HALF_LIFE_H) for i in idx])
    if w.sum() > 0:
        out["decay12"] = float(np.dot(w, [arts.sent[i] for i in idx]) / w.sum())
    stories: list[tuple[str, float, list[float]]] = []   # (key, first ts, scores)
    open_story: dict[str, int] = {}
    for i in idx:
        k = arts.key[i]
        j = open_story.get(k)
        if k and j is not None and arts.ts[i] - stories[j][1] <= STORY_WINDOW_H * 3600:
            stories[j][2].append(arts.sent[i])
        else:
            open_story[k] = len(stories)
            stories.append((k, arts.ts[i], [arts.sent[i]]))
    out["distinct"] = float(np.mean([np.mean(s[2]) for s in stories]))
    return out, late


def information_coefficient(points: list[tuple[date, float, float]], k: int) -> dict:
    """points: (date, sentiment, forward return). Per-date Spearman averaged; NW t with lag k-1; quintiles."""
    by_date: dict[date, list[tuple[float, float]]] = defaultdict(list)
    for d, x, y in points:
        by_date[d].append((x, y))
    ics: dict[date, float] = {}
    top, bot = [], []
    names = []
    for d, xs in sorted(by_date.items()):
        if len(xs) < MIN_NAMES_PER_DATE:
            continue
        x = np.array([a for a, _ in xs])
        y = np.array([b for _, b in xs])
        ic = spearman(x, y)
        if ic is None:
            continue
        ics[d] = ic
        names.append(len(xs))
        q = np.floor((_rank(x)) / len(x) * 5).clip(0, 4)
        top.extend(y[q == 4].tolist())
        bot.extend(y[q == 0].tolist())
    v = list(ics.values())
    return {"dates": len(v), "ic": float(np.mean(v)) if v else None,
            "t": newey_west_t(v, max(0, k - 1)) if len(v) >= 3 else None,
            "names_per_date": float(np.mean(names)) if names else None,
            "q5": float(np.mean(top)) if top else None, "q1": float(np.mean(bot)) if bot else None,
            "per_date": ics}


def variant_study(recs: list[Rec], news: dict[str, Articles]) -> dict:
    values: dict[int, dict[str, float | None]] = {}
    late_total = 0
    agree = disagree = 0
    for r in recs:
        vals, late = sentiment_variants(news.get(r.ticker), r.gen)
        values[r.id] = vals
        late_total += late
        e = vals["engine"]
        stored = 1 if "Positive News Sentiment" in r.signals else -1 if "Negative News Sentiment" in r.signals else 0
        recomputed = 0 if e is None else (1 if e > 0.3 else -1 if e < -0.3 else 0)
        if stored == recomputed:
            agree += 1
        else:
            disagree += 1
    out: dict[str, Any] = {"late_excluded": late_total, "reconstruction_agree": agree,
                           "reconstruction_n": agree + disagree, "variants": {}}
    for v in VARIANTS:
        cover = sum(1 for r in recs if values[r.id][v] is not None)
        out["variants"][v] = {"coverage": cover}
        for k in HORIZONS:
            pts = [(r.date, values[r.id][v], y) for r in recs
                   if values[r.id][v] is not None and (y := _val(r, "open", k, "spy")) is not None]
            out["variants"][v][k] = information_coefficient(pts, k)
    for v in VARIANTS[1:]:
        for k in HORIZONS:
            a = out["variants"][v][k]["per_date"]
            b = out["variants"]["engine"][k]["per_date"]
            diffs = [a[d] - b[d] for d in sorted(set(a) & set(b))]
            out["variants"][v][k]["vs_engine"] = {
                "dates": len(diffs), "diff": float(np.mean(diffs)) if diffs else None,
                "t": newey_west_t(diffs, max(0, k - 1)) if len(diffs) >= 3 else None}
    for v in VARIANTS:
        for k in HORIZONS:
            out["variants"][v][k].pop("per_date")
    return out


# ── Whole report ─────────────────────────────────────────────────────────────

def build_report(recs: list[Rec], bars: Bars, outcomes: dict[int, dict[int, float | None]],
                 news: dict[str, Articles], signals: tuple[str, ...], days: int) -> dict:
    forward_returns(recs, bars, outcomes)
    mark_episodes(recs)
    after_close = sum(1 for r in recs if r.gen.astimezone(ET).hour >= 16)
    sample: dict[str, Any] = {
        "days": days, "recs": len(recs), "first": min((r.date for r in recs), default=None),
        "last": max((r.date for r in recs), default=None), "rec_dates": len({r.date for r in recs}),
        "sessions": len({r.date for r in recs} & set(bars.cal)), "tickers": len({r.ticker for r in recs}),
        "generated_after_close": after_close, "generated_before_close": len(recs) - after_close,
        "calendar_last": bars.cal[-1] if bars.cal else None,
        "sector_etf_known": sum(1 for r in recs if r.etf), "horizons": {},
    }
    for k in HORIZONS:
        src = defaultdict(int)
        for r in recs:
            src[r.src.get(k, "pending")] += 1
        sample["horizons"][k] = {"matured": len(recs) - src["pending"], "bars": src["bars"],
                                 "outcome_fallback": src["outcome"], "missing": src["missing"],
                                 "open_entry": sum(1 for r in recs if ("open", k) in r.ret)}
    return {"sample": sample, "signals": [signal_block(recs, s) for s in signals],
            "context": context_table(recs), "dose": dose_response(recs), "variants": variant_study(recs, news),
            "minimums": {"episodes": MIN_EPISODES, "dates": MIN_DATES, "names_per_date": MIN_NAMES_PER_DATE}}


def _bp(x: float | None, w: int = 5) -> str:
    return f"{'—':>{w}}" if x is None or not math.isfinite(x) else f"{x * 1e4:>+{w}.0f}"


def _pct(x: float | None, w: int = 5) -> str:
    return f"{'—':>{w}}" if x is None else f"{x * 100:>{w}.1f}"


def _ci(ci: tuple[float, float] | None) -> str:
    return "[   —,    —]" if not ci else f"[{ci[0] * 1e4:+5.0f},{ci[1] * 1e4:+5.0f}]"


def conclusions(rep: dict) -> list[str]:
    out = []
    for b in rep["signals"]:
        for k in HORIZONS:
            st = b["rows"][f"T+{k} close spy ep"]
            sd = st.get("same_day", {})
            eps = st.get("n", 0)
            head = f"{b['signal']} T+{k}:"
            if eps < MIN_EPISODES or sd.get("dates", 0) < MIN_DATES or sd.get("diff") is None:
                out.append(f"{head} not enough data ({eps} episodes with a return, {sd.get('dates', 0)} dates with "
                           f"both groups; need {MIN_EPISODES} / {MIN_DATES})")
                continue
            ci = sd.get("ci")
            if ci and ci[0] > 0:
                verdict = "beats the same-day baseline (interval above 0)"
            elif ci and ci[1] < 0:
                verdict = "does worse than the same-day baseline (interval below 0)"
            else:
                verdict = "no evidence it beats the same-day baseline (interval includes 0)"
            out.append(f"{head} {_bp(sd['diff']).strip()} bp vs other names that day {_ci(ci)}, "
                       f"{eps} episodes / {sd['dates']} dates: {verdict}")
    vs = rep["variants"]["variants"]
    for k in HORIZONS:
        eng = vs["engine"][k]
        if eng["dates"] < MIN_DATES:
            out.append(f"Variants T+{k}: not enough data ({eng['dates']} dates with an IC; need {MIN_DATES})")
            continue
        better = [(v, vs[v][k]["vs_engine"]) for v in VARIANTS[1:]
                  if vs[v][k]["vs_engine"]["dates"] >= MIN_DATES and (vs[v][k]["vs_engine"]["t"] or 0) >= 2]
        if better:
            v, d = max(better, key=lambda x: x[1]["t"])
            out.append(f"Variants T+{k}: {v} has a higher IC than the engine's average (+{d['diff']:.3f}, t "
                       f"{d['t']:.1f}); exploratory, confirm on later data before acting on it")
        else:
            out.append(f"Variants T+{k}: none beats the engine's average with t >= 2 (engine IC "
                       f"{eng['ic']:+.3f}, t {eng['t'] if eng['t'] is not None else float('nan'):.1f})")
    return out


def format_report(rep: dict) -> str:
    s = rep["sample"]
    L = [f"Signal report (read-only; measured patterns, not advice). Window {s['days']} days.",
         f"Sample: {s['recs']} recs {s['first']}..{s['last']}, {s['rec_dates']} rec dates ({s['sessions']} sessions), "
         f"{s['tickers']} tickers; bars calendar to {s['calendar_last']}; sector ETF known for {s['sector_etf_known']}",
         f"Generated (last write, ET): before 16:00 {s['generated_before_close']}, 16:00 or later "
         f"{s['generated_after_close']} (close entry predates their late news; open entry does not)"]
    for k, h in s["horizons"].items():
        L.append(f"  T+{k:<2} matured {h['matured']:>6}: close entry from bars {h['bars']}, outcomes fallback "
                 f"{h['outcome_fallback']}, missing {h['missing']}; open entry {h['open_entry']}")
    L.append("Returns in bp, in the signal's direction, minus SPY (sect = minus sector ETF). hit = share > 0 "
             "[Wilson 95%]. Δday = WITH minus WITHOUT the signal on the same dates [block bootstrap 95%].")
    for b in rep["signals"]:
        L.append("")
        L.append(f"== {b['signal']}: n {b['n']}, ticker-days {b['ticker_days']}, tickers {b['tickers']}, "
                 f"episodes {b['episodes']}, avg pts {b['avg_points'] if b['avg_points'] is None else round(b['avg_points'], 1)}"
                 f", halved {b['halved']}")
        L.append("  h    line        n  hit%  [95%]        mean  median | raw hit% mean |  Δday [95%]        dates")
        for key, st in b["rows"].items():
            h, entry, adj, *ep = key.split()
            label = f"{entry} {adj}{' ep' if ep else ''}"
            if not st.get("n"):
                L.append(f"  {h:<4} {label:<12} 0")
                continue
            sd = st["same_day"]
            L.append(f"  {h:<4} {label:<12}{st['n']:>5} {_pct(st['hit'])} [{_pct(st['hit_lo'], 4)},{_pct(st['hit_hi'], 4)}]"
                     f" {_bp(st['mean'], 6)} {_bp(st['median'], 6)} | {_pct(st['raw_hit'])} {_bp(st['raw_mean'], 5)} |"
                     f" {_bp(sd['diff'])} {_ci(sd['ci'])} {sd['dates']:>5}")
    ctx = rep["context"]
    L.append("")
    L.append("All signals (close entry, SPY-adjusted, signal direction, bp; Δ = vs other names the same day):")
    L.append(f"  {'signal':<30} {'n':>5} {'tdays':>5} {'tick':>4} {'eps':>5} {'pts':>5} | T+1  Δ    | T+5  Δ    hit% | T+20 Δ")
    for row in ctx[:CONTEXT_ROWS]:
        L.append(f"  {row['signal'][:30]:<30} {row['n']:>5} {row['ticker_days']:>5} {row['tickers']:>4} "
                 f"{row['episodes']:>5} {row['avg_points']:>+5.1f} |{_bp(row['t1_mean'])}{_bp(row['t1_day'])} |"
                 f"{_bp(row['t5_mean'])}{_bp(row['t5_day'])} {_pct(row['t5_hit'])} |{_bp(row['t20_mean'])}{_bp(row['t20_day'])}")
    if len(ctx) > CONTEXT_ROWS:
        rest = ctx[CONTEXT_ROWS:]
        L.append(f"  ... {len(rest)} more signals, {sum(r['n'] for r in rest)} occurrences, each n <= {rest[0]['n']}")
    d = rep["dose"]
    L.append("")
    L.append(f"News dose-response (both news signals, close entry, minus the day's average rec, signal direction, "
             f"bp; n {d['n']}, detail parsed {d['parsed']}):")
    names = {"sign": "sign", "points": "|points|", "avg": "|avg sentiment|", "count": "articles"}
    for key, rows in d["tables"].items():
        cells = "  ".join(f"{r['bucket']}: n {r['n']} ep {r['episodes']} {_bp(r['t1']).strip()}/{_bp(r['t5']).strip()}"
                          f"/{_bp(r['t20']).strip()}" for r in rows)
        L.append(f"  {names[key]:<15} {cells}  (T+1/T+5/T+20)")
    rho = "  ".join(f"T+{k} {d[f'rho_avg_t{k}']:+.3f} (n {d[f'rho_n_t{k}']})" if d[f"rho_avg_t{k}"] is not None
                    else f"T+{k} — (n {d[f'rho_n_t{k}']})" for k in HORIZONS)
    L.append(f"  Spearman |avg sentiment| vs that return: {rho}  (> 0 would mean stronger sentiment, larger move)")
    v = rep["variants"]
    L.append("")
    L.append("EXPLORATORY sentiment variants (fixed set, see module docstring; open entry, SPY-adjusted; articles "
             "published before the rec's generation time and detected by then):")
    L.append(f"  reconstruction: stored news signal matches the recomputed engine average on "
             f"{v['reconstruction_agree']}/{v['reconstruction_n']} recs; {v['late_excluded']} article links excluded "
             f"as detected after the rec")
    L.append("  variant  cover  h     IC     t  dates names | Q5-top  Q1-bot bp | vs engine ΔIC   t")
    for name, vv in v["variants"].items():
        for k in HORIZONS:
            x = vv[k]
            ic = "     —" if x["ic"] is None else f"{x['ic']:+.3f}"
            t = "    —" if x["t"] is None else f"{x['t']:+5.1f}"
            npd = "  —" if x["names_per_date"] is None else f"{x['names_per_date']:>3.0f}"
            ve = x.get("vs_engine")
            vs_txt = ""
            if ve is not None:
                vt = "—" if ve["t"] is None else f"{ve['t']:+.1f}"
                vs_txt = " —" if ve["diff"] is None else f" {ve['diff']:+.3f} {vt:>5}"
            L.append(f"  {name:<8} {vv['coverage']:>5} T+{k:<2} {ic} {t} {x['dates']:>5} {npd}   |"
                     f" {_bp(x['q5'], 6)} {_bp(x['q1'], 6)}    |{vs_txt}")
    L.append("  Caveat: 3 variants x 3 horizons vs the engine; about one |t| >= 2 is expected by chance. Overlapping "
             "T+5 / T+20 windows are handled by the Newey-West lag only.")
    L.append("")
    L.append(f"Conclusion (episodes, close entry; minimums: {MIN_EPISODES} episodes, {MIN_DATES} dates, "
             f"{MIN_NAMES_PER_DATE} names per date):")
    L.extend(f"  {c}" for c in conclusions(rep))
    return "\n".join(L)


# ── Database (read-only) ─────────────────────────────────────────────────────

_ALLOWED_PREFIXES = ("SELECT", "SHOW", "PRAGMA TABLE_INFO", "PRAGMA MAIN.TABLE_INFO")


class WriteAttempt(RuntimeError):
    pass


def guard_read_only(engine: Engine) -> Engine:
    """Refuse any statement but a SELECT (plus the dialect's own SHOW / table_info reads) before it runs."""
    @event.listens_for(engine, "before_cursor_execute", retval=True)
    def _check(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        head = statement.lstrip().lstrip("(").upper()
        if not head.startswith(_ALLOWED_PREFIXES):
            raise WriteAttempt(f"signal_report is read-only; refused: {head.split(None, 1)[0] if head else '?'}")
        return statement, parameters
    return engine


def make_engine(url: str | None = None) -> Engine:
    if url is None:
        from config import settings   # lazy: tests pass a URL
        url = settings.DATABASE_URL
    from radar.store import sync_url
    url = sync_url(url)
    kwargs: dict[str, Any] = {}
    if make_url(url).get_backend_name() == "postgresql":
        kwargs.update(pool_size=1, max_overflow=0, connect_args={
            "connect_timeout": 10, "application_name": "vela-signal-report",
            "options": f"-c default_transaction_read_only=on -c statement_timeout={STATEMENT_TIMEOUT_MS}"})
    return guard_read_only(create_engine(url, **kwargs))


def _utc(x: datetime | None) -> datetime | None:
    if x is None:
        return None
    if isinstance(x, str):
        x = datetime.fromisoformat(x)
    return x.replace(tzinfo=timezone.utc) if x.tzinfo is None else x.astimezone(timezone.utc)


def load(engine: Engine, days: int, today: date | None = None) -> tuple[list[Rec], Bars, dict, dict[str, Articles]]:
    from config import SECTOR_ETFS
    from db.models import (MarketNews, NewsTickerRelevance, QuantDailyBar, Recommendation, RecommendationOutcome,
                           Sector, UniverseStock)
    R, O, B = Recommendation.__table__, RecommendationOutcome.__table__, QuantDailyBar.__table__
    N, NR, S, U = MarketNews.__table__, NewsTickerRelevance.__table__, Sector.__table__, UniverseStock.__table__
    from db.news_sets import legacy_news   # the engine's view only: rows stored by the news extras step are excluded
    today = today or datetime.now(ET).date()
    since = today - timedelta(days=days)
    recs: list[Rec] = []
    with engine.connect() as conn:
        q = (select(R.c.id, R.c.recommendation_date, R.c.ticker, R.c.signals, R.c.created_at, R.c.revised_at)
             .where(R.c.recommendation_date >= since).order_by(R.c.recommendation_date, R.c.ticker))
        for rid, d, t, sig, ca, ra in conn.execution_options(stream_results=True, yield_per=STREAM_ROWS).execute(q):
            if isinstance(d, str):
                d = date.fromisoformat(d)
            gen = max(x for x in (_utc(ca), _utc(ra)) if x is not None) if (ca or ra) else \
                datetime(d.year, d.month, d.day, 21, 30, tzinfo=timezone.utc)
            recs.append(Rec(rid, d, t, gen, parse_signals(sig)))
        tickers = sorted({r.ticker for r in recs})
        sector_of = {t: n for t, n in conn.execute(
            select(U.c.ticker, S.c.name).join(S, S.c.id == U.c.sector_id))}
        for r in recs:
            r.etf = SECTOR_ETFS.get(sector_of.get(r.ticker, ""))
        want = sorted(set(tickers) | {"SPY"} | set(SECTOR_ETFS.values()))
        bar_rows: dict[str, dict[date, tuple[float, float, float | None]]] = defaultdict(dict)
        bq = (select(B.c.ticker, B.c.bar_date, B.c.open, B.c.close, B.c.adj_close)
              .where(B.c.ticker.in_(bindparam("tk", expanding=True)), B.c.bar_date >= since - timedelta(days=10)))
        for i in range(0, len(want), 200):
            for t, d, o, c, a in conn.execution_options(stream_results=True, yield_per=STREAM_ROWS).execute(
                    bq, {"tk": want[i:i + 200]}):
                if isinstance(d, str):
                    d = date.fromisoformat(d)
                bar_rows[t][d] = (float(o), float(c), None if a is None else float(a))
        outcomes: dict[int, dict[int, float | None]] = {}
        oq = select(O.c.recommendation_id, O.c.return_t1_pct, O.c.return_t5_pct, O.c.return_t20_pct).where(
            O.c.recommendation_date >= since)
        for rid, r1, r5, r20 in conn.execute(oq):
            outcomes[rid] = {k: (float(x) / 100 if x is not None else None) for k, x in zip(HORIZONS, (r1, r5, r20))}
        news: dict[str, Articles] = defaultdict(Articles)
        tick_set = set(tickers)
        nq = (select(NR.c.ticker, N.c.published_at, N.c.detected_at, N.c.sentiment_score, NR.c.relevance_score,
                     N.c.headline)
              .select_from(N.join(NR, NR.c.news_id == N.c.id))
              .where(N.c.published_at >= bindparam("lo"), N.c.published_at < bindparam("hi"), legacy_news(N)))
        lo = datetime(since.year, since.month, since.day, tzinfo=timezone.utc) - timedelta(hours=WINDOW_H + 24)
        end = datetime(today.year, today.month, today.day, tzinfo=timezone.utc) + timedelta(days=2)
        while lo < end:
            hi = min(end, lo + timedelta(days=NEWS_CHUNK_DAYS))
            for t, pub, det, s, rel, head in conn.execution_options(stream_results=True, yield_per=STREAM_ROWS).execute(
                    nq, {"lo": lo, "hi": hi}):
                if t not in tick_set or pub is None:
                    continue
                a = news[t]
                pub = _utc(pub)
                a.ts.append(pub.timestamp())
                a.detected.append((_utc(det) or pub).timestamp())
                a.sent.append(float(s) if s is not None else 0.0)
                a.rel.append(float(rel) if rel is not None else 0.0)
                a.key.append(story_key(head))
            lo = hi
    for a in news.values():
        a.sort()
    return recs, Bars(dict(bar_rows)), outcomes, dict(news)


def run(days: int = DEFAULT_DAYS, signals: tuple[str, ...] = DEFAULT_SIGNALS, url: str | None = None,
        today: date | None = None) -> dict:
    engine = make_engine(url)
    try:
        recs, bars, outcomes, news = load(engine, days, today)
    finally:
        engine.dispose()
    if not bars.cal:
        raise RuntimeError("no SPY bars in quant_daily_bars: no session calendar")
    return build_report(recs, bars, outcomes, news, signals, days)


def _mask(msg: str) -> str:
    """First line of an error, at most 200 characters, with the database password masked."""
    msg = (msg.splitlines() or [""])[0][:200]
    try:
        from config import settings
        pw = make_url(settings.DATABASE_URL).password
        if pw:
            msg = msg.replace(str(pw), "***")
    except Exception:  # noqa: BLE001
        pass
    return re.sub(r"://[^/@\s]*@", "://***@", msg)


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"signal report: stopped at the {TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.signal_report", description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=DEFAULT_DAYS)
    ap.add_argument("--signals", default=",".join(DEFAULT_SIGNALS), help="comma-separated signal names")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not 5 <= args.days <= 730:
        ap.error("--days must be between 5 and 730")
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(TIME_LIMIT_S)
    t0 = _time.monotonic()
    names = tuple(s.strip() for s in args.signals.split(",") if s.strip())
    try:
        rep = run(args.days, names)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - one masked line for the public log, no traceback / URL
        print(f"signal report failed: {type(exc).__name__}: {_mask(str(exc))}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)
    if args.json:
        print(json.dumps(rep, default=str), flush=True)
    else:
        print(format_report(rep), flush=True)
        print(f"(ran in {_time.monotonic() - t0:.0f} s)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
