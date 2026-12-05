"""How old the radar's MarketData option quotes are: a per-day histogram kept in radar_runtime.option_feed.

`quote_ages` = {"day": ET date, "basis": "receipt", "edges": [...], "full": block, "fast": block, "rows": {source:
n}}, a block being {"counts": [len(edges) + 1 ints], "n", "unknown", "max_s", "ahead", "ahead_max_s", "one_stamp",
"many_stamps", "summary": {...}}.
`full` counts the MarketData rows each full refresh stored, `fast` every MarketData reading of the fast refreshes
(updated or kept). The age (quote_age_s) is the time the answer arrived minus the newest `updated` of the chain
("basis": "receipt"); `ahead` counts readings whose `updated` was later than the receipt (clock skew or a
serve-time stamp; their age is floored at 0), `one_stamp` / `many_stamps` the readings whose chain carried one
`updated` value for every contract or several. A document without that basis (before 2026-12-05 the age was
measured against the refresh's start and clamped: always 0) is started over. `summary.within_2s` is true when
every age of the day is 2 s or less: then the stamp tracks the read, not the quote. `rows` counts the full
refreshes' rows by source (marketdata / yahoo). Bounded: fixed buckets, and a new ET day starts it over.
Percentiles come from the buckets, so they are upper bounds ("median at most 30 s"). Display only.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable

from . import calendar_nyse as cal
from .config import QUOTE_AGE_EDGES_S

KINDS = ("full", "fast")
BASIS = "receipt"
COLLAPSE_S = 2               # every age at or under this: the stamp follows the request, not the quote
COLLAPSE_MIN_N = 10


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).astimezone(cal.ET).date().isoformat()


def _block(raw: Any, n_buckets: int) -> dict:
    b = raw if isinstance(raw, dict) else {}
    counts = b.get("counts") if isinstance(b.get("counts"), list) and len(b["counts"]) == n_buckets else [0] * n_buckets
    return {"counts": [int(c or 0) for c in counts], "n": int(b.get("n") or 0), "unknown": int(b.get("unknown") or 0),
            "max_s": b.get("max_s"), "ahead": int(b.get("ahead") or 0), "ahead_max_s": b.get("ahead_max_s"),
            "one_stamp": int(b.get("one_stamp") or 0), "many_stamps": int(b.get("many_stamps") or 0)}


def bucket(age_s: float, edges: tuple[int, ...] = QUOTE_AGE_EDGES_S) -> int:
    for i, e in enumerate(edges):
        if age_s <= e:
            return i
    return len(edges)


def _quantile_le(counts: list[int], q: float, edges: tuple[int, ...]) -> int | None:
    """The upper edge of the bucket holding the q-quantile; None for the overflow bucket (older than the last
    edge) or no data."""
    n = sum(counts)
    if not n:
        return None
    rank = max(1, math.ceil(q * n))
    seen = 0
    for i, c in enumerate(counts):
        seen += c
        if seen >= rank:
            return edges[i] if i < len(edges) else None
    return None


def summary(block: dict, edges: tuple[int, ...] = QUOTE_AGE_EDGES_S) -> dict:
    counts = block.get("counts") or []
    over = bool(counts) and counts[-1] > 0
    n = int(block.get("n") or 0)
    mx = block.get("max_s")
    return {"n": n, "unknown": int(block.get("unknown") or 0),
            "median_le_s": _quantile_le(counts, 0.5, edges), "p90_le_s": _quantile_le(counts, 0.9, edges),
            "over_last_edge": over, "max_s": mx, "ahead": int(block.get("ahead") or 0),
            "one_stamp": int(block.get("one_stamp") or 0), "many_stamps": int(block.get("many_stamps") or 0),
            "within_2s": n >= COLLAPSE_MIN_N and mx is not None and mx <= COLLAPSE_S}


def add(doc: Any, now: float, kind: str, ages: Iterable[float | None], rows: dict[str, int] | None = None,
        edges: tuple[int, ...] = QUOTE_AGE_EDGES_S, *, stamps: Iterable[dict | None] = ()) -> dict:
    """`doc` (the stored quote_ages, or None) with this refresh's ages added under `kind` (full / fast), the
    readings' raw stamps (radar.marketdata.quote_stamp: ahead of the clock, one or many `updated` values) and, for
    a full refresh, its rows per source. A different ET day, other edges or another basis start a fresh document."""
    day = _day(now)
    nb = len(edges) + 1
    d = doc if (isinstance(doc, dict) and doc.get("day") == day and list(doc.get("edges") or []) == list(edges)
                and doc.get("basis") == BASIS) else {}
    out: dict = {"day": day, "basis": BASIS, "edges": list(edges),
                 "rows": {k: int(v or 0) for k, v in (d.get("rows") or {}).items()} if isinstance(d.get("rows"), dict) else {}}
    for k in KINDS:
        out[k] = _block(d.get(k), nb)
    b = out[kind]
    for a in ages:
        if a is None:
            b["unknown"] += 1
            continue
        a = max(0.0, float(a))
        b["counts"][bucket(a, edges)] += 1
        b["n"] += 1
        b["max_s"] = int(a) if b["max_s"] is None else max(int(b["max_s"]), int(a))
    for st in stamps:
        if not isinstance(st, dict):
            continue
        ahead = st.get("ahead_s")
        if ahead is not None:
            b["ahead"] += 1
            b["ahead_max_s"] = float(ahead) if b["ahead_max_s"] is None else max(float(b["ahead_max_s"]), float(ahead))
        distinct = st.get("updated_distinct")
        if distinct == 1:
            b["one_stamp"] += 1
        elif isinstance(distinct, int) and distinct > 1:
            b["many_stamps"] += 1
    for src, n in (rows or {}).items():
        out["rows"][src] = out["rows"].get(src, 0) + int(n)
    for k in KINDS:
        out[k]["summary"] = summary(out[k], edges)
    return out
