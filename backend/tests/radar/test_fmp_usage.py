"""Counting FMP downloads (radar/fmp_usage.py), the context cache (radar/context.py) and the call sites."""
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select

from db.models import FmpUsage, RadarContextCache
from radar import context, fmp_usage
from radar.store import RadarStore

BACKEND = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc).timestamp()      # 10:00 ET
MIN = 60.0
CAL, NEWS, UPS, FLOAT = "/api/v3/earning_calendar", "/api/v3/stock_news", "/api/v4/upgrades-downgrades", "/api/v4/shares_float"


# ---------------------------------------------------------------- the cache

@pytest.fixture()
def store(tmp_path):
    s = RadarStore(f"sqlite:///{tmp_path}/r.db")
    RadarContextCache.__table__.create(s.engine)
    yield s
    s.close()


class Fmp:
    """A fake FMP: `down` lists endpoints that answer nothing."""
    def __init__(self):
        self.calls, self.down, self.grade_at = [], set(), "2026-12-30T14:00:00.000Z"

    def __call__(self, path, params):
        name = path if path in (CAL, NEWS, UPS, FLOAT) else path.rsplit("/", 1)[0]
        self.calls.append((name, (params or {}).get("symbol") or path.rsplit("/", 1)[1]))
        if name in self.down:
            return None
        if name == CAL:
            return [{"symbol": "AAA", "date": "2027-01-20", "time": "amc", "epsEstimated": 1.0}]
        if name == UPS:
            return [{"symbol": params["symbol"], "publishedDate": self.grade_at, "gradingCompany": "Baird", "action": "upgrade",
                     "previousGrade": "Neutral", "newGrade": "Outperform"},
                    {"symbol": params["symbol"], "publishedDate": "2020-01-01T00:00:00.000Z", "gradingCompany": "Old"}]
        if name == FLOAT:
            return [{"floatShares": 5_000_000, "freeFloat": 50.0}]
        return []

    def n(self, name, sym=None):
        return sum(c[0] == name and (sym is None or c[1] == sym) for c in self.calls)


def run(fmp, store, minutes=0, syms=("AAA",), radar=("AAA",)):
    docs = {s: {"expiry": "2027-01-29"} for s in syms}
    assert context.add_context(docs, NOW + minutes * MIN, get=fmp, store=store, radar_names=set(radar)) == len(syms)
    return docs


def test_news_every_refresh_the_rest_hourly_or_daily(store):
    f = Fmp()
    first = run(f, store)["AAA"]
    for m in range(5, 60, 5):
        assert run(f, store, m)["AAA"] == first                     # the page shows the same as with fresh reads
    assert f.n(NEWS) == f.n("/api/v3/press-releases") == f.n("/api/v3/sec_filings") == 12
    assert f.n(CAL) == f.n(UPS) == f.n(FLOAT) == 1
    assert first["earnings_date"] == "2027-01-20" and first["earnings_before_expiry"] and first["float"]["low"]
    assert first["catalysts"][0]["title"] == "Baird upgrades Neutral → Outperform"
    run(f, store, 60)
    assert f.n(UPS) == 2 and f.n(CAL) == 1
    run(f, store, 24 * 60)
    assert f.n(CAL) == 2                                            # the next ET day


def test_a_name_that_joins_the_radar_is_read_at_once(store):
    f = Fmp()
    run(f, store, 0, ("AAA", "MOV"), ("AAA",))                      # MOV is only in the movers list
    run(f, store, 5, ("AAA", "MOV"), ("AAA", "MOV"))
    assert f.n(UPS, "MOV") == 2 and f.n(UPS, "AAA") == 1
    run(f, store, 10, ("AAA", "MOV"), ("AAA", "MOV"))
    assert f.n(UPS, "MOV") == 2
    run(f, store, 15, ("AAA",), ("AAA",))                           # it leaves ...
    run(f, store, 20, ("AAA", "MOV"), ("AAA", "MOV"))               # ... and comes back
    assert f.n(UPS, "MOV") == 3


def test_a_joined_name_not_read_yet_stays_new(store):
    f = Fmp()
    run(f, store, 0, ("AAA", "MOV"), ("AAA",))
    run(f, store, 5, ("AAA",), ("AAA", "MOV"))                      # joined, but its option chain failed this time
    run(f, store, 10, ("AAA", "MOV"), ("AAA", "MOV"))
    assert f.n(UPS, "MOV") == 2
    f.down = {UPS}
    run(f, store, 15, ("NEW", "AAA"), ("AAA", "NEW"))
    f.down = set()
    assert run(f, store, 20, ("NEW", "AAA"), ("AAA", "NEW"))["NEW"]["catalysts"]


def test_a_failed_read_keeps_the_last_good_copy_and_is_tried_again(store):
    f = Fmp()
    first = run(f, store)["AAA"]
    f.down = {UPS, FLOAT, CAL}
    a = run(f, store, 24 * 60)["AAA"]
    assert a["earnings_date"] == first["earnings_date"] and a["float"] == first["float"] and a["catalysts"]
    run(f, store, 24 * 60 + 5)
    assert f.n(UPS) == 3 and f.n(CAL) == 3
    f.down = {FLOAT}                                                # a refused float never brings the big download back
    run(f, store, 24 * 60 + 10)
    run(f, store, 24 * 60 + 15)
    assert f.n(UPS) == 4


def test_an_old_analyst_action_drops_out_of_the_cached_copy(store):
    f = Fmp()
    f.grade_at = "2026-12-27T15:30:00.000Z"                         # three days old in half an hour
    assert run(f, store)["AAA"]["catalysts"]
    assert not run(f, store, 45)["AAA"]["catalysts"] and f.n(UPS) == 1


def test_without_or_with_a_broken_cache_everything_is_read():
    class Broken:
        def load_context_cache(self, keys):
            raise RuntimeError

        put_context_cache = load_context_cache
    for s in (None, Broken()):
        f = Fmp()
        assert run(f, s)["AAA"]["catalysts"] and run(f, s, 5)["AAA"]["float"]
        assert f.n(CAL) == f.n(UPS) == 2


def test_the_cache_is_pruned(store):
    store.put_context_cache({"t:OLD": {"grades": []}}, NOW - 8 * 86400)
    store.put_context_cache({"t:NEW": {"grades": []}}, NOW)
    assert list(store.load_context_cache(["t:OLD", "t:NEW"])) == ["t:NEW"]


# ---------------------------------------------------------------- the counter

class Reply:
    def __init__(self, size, wire=None):
        self.content = b"x" * size
        if wire:
            self.num_bytes_downloaded = wire


@pytest.fixture()
def usage(tmp_path, monkeypatch):
    monkeypatch.setattr(fmp_usage, "_sums", type(fmp_usage._sums)(fmp_usage._sums.default_factory))
    monkeypatch.setattr(fmp_usage.atexit, "register", lambda f: None)
    monkeypatch.setattr(fmp_usage, "_hooked", False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    url = f"sqlite:///{tmp_path}/u.db"
    e = create_engine(url)
    FmpUsage.__table__.create(e)
    yield url, lambda: sorted(tuple(r)[1:] for r in e.connect().execute(select(FmpUsage.__table__)))
    e.dispose()


def test_counts_add_up_across_processes_and_survive_a_failed_write(usage):
    url, rows = usage
    fmp_usage.count("radar news", Reply(1000, 200))
    fmp_usage.count("radar news", Reply(500))
    fmp_usage.count("news", object())                               # a response without a body still counts as a request
    assert fmp_usage.flush() is False and rows() == []              # no DATABASE_URL: kept, not written
    assert fmp_usage.flush("sqlite:////nowhere/at/all.db") is False
    assert fmp_usage.flush(url) and rows() == [("news", 1, 0, 0), ("radar news", 2, 1500, 700)]
    fmp_usage.count("radar news", Reply(100))
    assert fmp_usage.flush(url) and ("radar news", 3, 1600, 800) in rows()
    assert fmp_usage.flush(url) is False


def test_a_long_running_process_writes_every_few_minutes(usage, monkeypatch):
    url, rows = usage
    monkeypatch.setenv("DATABASE_URL", url)
    fmp_usage.count("news", Reply(10))
    assert rows() == []
    monkeypatch.setattr(fmp_usage, "_last", fmp_usage._last - fmp_usage.FLUSH_S)
    fmp_usage.count("news", Reply(10))
    assert rows() == [("news", 2, 20, 20)]


def test_summary_window_and_pace():
    today = date(2026, 12, 31)
    assert fmp_usage.summary([], today)["bytes"] == 0 and fmp_usage.summary([], today)["since"] is None
    day = lambda n, size, use="news": (today - timedelta(days=n), use, 1, size, size // 4)      # noqa: E731
    r = fmp_usage.summary([day(0, 5), day(1, 10), day(3, 10, "radar news"), day(40, 999)], today)
    assert r["bytes"] == 25 and r["since"] == "2026-12-28" and r["pace_bytes"] is None and not r["whole_window"]
    assert r["uses"][0] == {"use": "news", "requests": 2, "bytes": 15}
    r = fmp_usage.summary([day(n, 100) for n in range(1, 8)] + [day(0, 1), day(8, 1)], today)
    assert r["pace_bytes"] == 3000                                   # seven full days of 100; the partial ends are left out
    assert fmp_usage.summary([day(n, 1) for n in range(60)], today)["whole_window"]


def test_every_call_to_fmp_is_counted():
    """A file that asks FMP directly must count it."""
    for p in [*BACKEND.glob("radar/**/*.py"), *BACKEND.glob("services/*.py"), *BACKEND.glob("quant/*.py"), *BACKEND.glob("utils/*.py")]:
        src = p.read_text()
        if re.search(r"https://financialmodelingprep\.com", src) and re.search(r"\.get\(", src):
            assert "fmp_usage.count(" in src, p


def test_extended_hours_scan_every_half_hour():
    from radar.config import EXTENDED
    assert EXTENDED["interval_s"] == 1800
