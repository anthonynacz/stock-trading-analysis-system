"""How much is downloaded from FMP: the plan allows FMP_PLAN_GB over any rolling 30 days, and FMP mails at 90% and 100%.

Every FMP call site hands its response to `count(use, response)`. The sums live in memory and go to the `fmp_usage` table
(one row per UTC day and use) every FLUSH_S and when the process ends, so the radar's short subprocesses are counted too.
`bytes` is the size of the JSON text, `wire_bytes` what travelled (compressed) when the client knows it: FMP does not say
which one it bills, so compare both with its dashboard. A lost count never disturbs a download: every failure is
swallowed, and without DATABASE_URL in the environment (tests, offline tools) nothing is written.
"""
from __future__ import annotations

import atexit
import logging
import os
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

logger = logging.getLogger(__name__)

FMP_PLAN_GB = 20.0          # Starter plan, rolling 30 days (FMP pricing page, 2026-12-31)
WINDOW_DAYS = 30
FLUSH_S = 300.0
KEEP_DAYS = 120
PACE_DAYS = 7               # full days needed before a 30-day pace is shown: one whole week, weekend included

_lock = threading.Lock()
_sums: dict[tuple[date, str], list[int]] = defaultdict(lambda: [0, 0, 0])      # requests, bytes, wire bytes
_last = 0.0
_hooked = False


def _int(v: Any) -> int | None:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def count(use: str, response: Any) -> None:
    """Count one FMP response (httpx or curl_cffi). Never raises."""
    global _hooked, _last
    try:
        body = getattr(response, "content", None)
        size = len(body) if isinstance(body, (bytes, bytearray)) else 0
        wire = _int(getattr(response, "num_bytes_downloaded", None)) or _int(getattr(response, "download_size", None)) or size
        with _lock:
            s = _sums[(datetime.now(timezone.utc).date(), use[:32])]
            s[0] += 1
            s[1] += size
            s[2] += wire
            if not _hooked:
                _hooked, _last = True, time.monotonic()
                atexit.register(flush)
            due = time.monotonic() - _last >= FLUSH_S
        if due:
            flush()
    except Exception as e:  # noqa: BLE001 - bookkeeping only
        logger.info("fmp usage not counted: %s", type(e).__name__)


def flush(url: str | None = None) -> bool:
    """Add the sums so far to the table. False when nothing was written; a failed write keeps its sums for the next try."""
    global _last
    url = url or os.environ.get("DATABASE_URL")
    with _lock:
        _last = time.monotonic()
        if not _sums or not url:
            return False
        rows = {k: list(v) for k, v in _sums.items()}
        _sums.clear()
    try:
        _write(url, rows)
        return True
    except Exception as e:  # noqa: BLE001 - the type only: the text can hold the database address
        logger.info("fmp usage not written: %s", type(e).__name__)
        with _lock:
            for k, v in rows.items():
                for i, x in enumerate(v):
                    _sums[k][i] += x
        return False


def _write(url: str, rows: dict[tuple[date, str], list[int]]) -> None:
    from sqlalchemy import create_engine, delete
    from sqlalchemy.dialects import postgresql, sqlite
    from sqlalchemy.pool import NullPool

    from db.models import FmpUsage
    from .store import sync_url

    T, url = FmpUsage.__table__, sync_url(url)
    pg = url.startswith("postgresql")
    engine = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 5} if pg else {})
    try:
        with engine.begin() as c:
            for (day, use), (n, size, wire) in sorted(rows.items()):
                q = (postgresql if pg else sqlite).insert(T).values(day=day, use=use, requests=n, bytes=size, wire_bytes=wire)
                c.execute(q.on_conflict_do_update(index_elements=["day", "use"], set_={
                    k: T.c[k] + q.excluded[k] for k in ("requests", "bytes", "wire_bytes")}))
            c.execute(delete(T).where(T.c.day < datetime.now(timezone.utc).date() - timedelta(days=KEEP_DAYS)))
    finally:
        engine.dispose()


def summary(rows: Iterable[tuple[date, str, int, int, int]], today: date) -> dict[str, Any]:
    """The last WINDOW_DAYS (UTC days, today included) from (day, use, requests, bytes, wire_bytes) rows. `pace_bytes`: 30
    days at the average of the full days so far, None before PACE_DAYS of them (the first and the current day are partial)."""
    rows = [r for r in rows if today - timedelta(days=WINDOW_DAYS) < r[0] <= today]
    uses: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    days: dict[date, int] = defaultdict(int)
    for day, use, n, size, wire in rows:
        for i, x in enumerate((n, size, wire)):
            uses[use][i] += int(x)
        days[day] += int(size)
    first = min(days, default=None)
    full = (today - first).days - 1 if first else 0
    pace = None
    if full >= PACE_DAYS:
        pace = round(sum(v for d, v in days.items() if first < d < today) / full * WINDOW_DAYS)
    return {"limit_bytes": int(FMP_PLAN_GB * 1e9), "window_days": WINDOW_DAYS, "since": first.isoformat() if first else None,
            "whole_window": full >= WINDOW_DAYS - 2, "bytes": sum(v[1] for v in uses.values()),
            "wire_bytes": sum(v[2] for v in uses.values()), "pace_bytes": pace,
            "uses": [{"use": u, "requests": v[0], "bytes": v[1]} for u, v in sorted(uses.items(), key=lambda x: -x[1][1])],
            "days": [{"day": d.isoformat(), "bytes": days[d]} for d in sorted(days)]}
