"""How old the radar's MarketData option quotes are: a per-day histogram kept in radar_runtime.option_feed.

`quote_ages` = {"day": ET date, "edges": [...], "full": block, "fast": block, "rows": {source: n}}, a block being
{"counts": [len(edges) + 1 ints], "n", "unknown", "max_s", "summary": {"n", "median_le_s", "p90_le_s", "max_s"}}.
`full` counts the MarketData rows each full refresh stored (quote_age_s: the refresh's time minus the newest
`updated` of the chain), `fast` the rows each fast refresh updated; `rows` counts the full refreshes' rows by
source (marketdata / yahoo). Bounded: fixed buckets, and a new ET day starts it over. Percentiles come from the
buckets, so they are upper bounds ("median at most 30 s"). Display only.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Iterable

from . import calendar_nyse as cal
from .config import QUOTE_AGE_EDGES_S

KINDS = ("full", "fast")


def _day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).astimezone(cal.ET).date().isoformat()


def _block(raw: Any, n_buckets: int) -> dict:
    b = raw if isinstance(raw, dict) else {}
    counts = b.get("counts") if isinstance(b.get("counts"), list) and len(b["counts"]) == n_buckets else [0] * n_buckets
    return {"counts": [int(c or 0) for c in counts], "n": int(b.get("n") or 0), "unknown": int(b.get("unknown") or 0),
            "max_s": b.get("max_s")}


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
    return {"n": int(block.get("n") or 0), "unknown": int(block.get("unknown") or 0),
            "median_le_s": _quantile_le(counts, 0.5, edges), "p90_le_s": _quantile_le(counts, 0.9, edges),
            "over_last_edge": over, "max_s": block.get("max_s")}


def add(doc: Any, now: float, kind: str, ages: Iterable[float | None], rows: dict[str, int] | None = None,
        edges: tuple[int, ...] = QUOTE_AGE_EDGES_S) -> dict:
    """`doc` (the stored quote_ages, or None) with this refresh's ages added under `kind` (full / fast) and, for
    a full refresh, its rows per source. A different ET day, or other edges, start a fresh document."""
    day = _day(now)
    nb = len(edges) + 1
    d = doc if isinstance(doc, dict) and doc.get("day") == day and list(doc.get("edges") or []) == list(edges) else {}
    out: dict = {"day": day, "edges": list(edges),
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
    for src, n in (rows or {}).items():
        out["rows"][src] = out["rows"].get(src, 0) + int(n)
    for k in KINDS:
        out[k]["summary"] = summary(out[k], edges)
    return out
