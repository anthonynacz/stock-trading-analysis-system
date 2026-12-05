"""The fast option refresh between scans (radar.options.refresh_fast, the worker's _maybe_fast_options).

MarketData and Yahoo are fakes behind their fetch seams (tests/radar/test_marketdata.py); the store is the real
RadarStore on SQLite. Nothing here touches the network.
"""
from __future__ import annotations

import copy
import sys
from datetime import date, datetime, timezone

import pytest

from radar import calendar_nyse as cal
from radar import options
from radar import worker as worker_mod
from radar.config import MARKETDATA, OPTIONS
from radar.marketdata import MarketDataFeed
from radar.tick import iso
from tests.radar.test_marketdata import MD, NOW, TOKEN, commit, metrics, state_doc
from tests.radar.test_options import Yahoo
from tests.radar.test_tick import scan_rows
from tests.radar.test_worker import MON, Options, RunLog, at, make, run_until

FAST = OPTIONS["fast"]
LATER = NOW + 120                                      # the fast refresh, 2 minutes after the full one


# ---------------------------------------------------------------- the slots

def slot(now: str, s=MON) -> str | None:
    got = worker_mod.fast_slot(at(now), s)
    return iso(int(got)) if got is not None else None


def test_two_fast_slots_per_cycle_two_and_four_minutes_after_each_scan_start():
    # Scan of the 14:05 boundary starts at 14:05:50; the next at 14:10:50.
    assert slot("2026-09-28T14:05:55Z") is None and slot("2026-09-28T14:07:49Z") is None
    assert slot("2026-09-28T14:07:50Z") == slot("2026-09-28T14:09:49Z") == "2026-09-28T14:07:50Z"
    assert slot("2026-09-28T14:09:50Z") == slot("2026-09-28T14:10:49Z") == "2026-09-28T14:09:50Z"
    assert slot("2026-09-28T14:10:50Z") is None                     # the next scan's start
    # A third slot (+6:00) would not end before the next scan: never planned.
    assert worker_mod.fast_slot(at("2026-09-28T14:10:40Z"), MON, {**FAST, "interval_s": 90}) is None


def test_regular_session_only():
    assert slot("2026-09-28T13:33:00Z") is None                     # before the first scan (09:35:50 ET)
    assert slot("2026-09-28T13:37:50Z") == "2026-09-28T13:37:50Z"   # 2 minutes after it
    assert slot("2026-09-28T19:59:50Z") == "2026-09-28T19:59:50Z"   # the last one, before the 16:00 close
    assert slot("2026-09-28T20:01:50Z") is None                     # after the close
    half = cal.session_for(date(2026, 11, 27))
    assert slot("2026-11-27T18:01:00Z", half) is None               # 13:01 ET on a half day


# ---------------------------------------------------------------- the stored feed decides whether it runs

def test_fast_feed_block():
    now = at("2026-09-28T14:07:50Z")
    ok = {"reset_at": "2026-09-29T13:30:00Z", "left": 40_000, "disabled": None, "exhausted": False,
          "blocked_until": None}
    block = worker_mod.fast_feed_block
    assert block(None, now) == "no_feed" and block(ok, now) is None
    assert block({**ok, "disabled": "unauthorized"}, now) == "unauthorized"
    assert block({**ok, "exhausted": True}, now) == "budget"
    assert block({**ok, "blocked_until": "2026-09-28T14:09:00Z"}, now) == "ip_blocked"
    assert block({**ok, "left": MARKETDATA["fast_floor"]}, now) == "budget_fast"
    assert block({**ok, "disabled": "plan", "reset_at": "2026-09-28T13:30:00Z"}, now) is None   # a new credit day
    assert block(ok, now, {**MARKETDATA, "mode": "live"}) == "mode"


def test_floors_stop_fast_refreshes_first_then_live_reads_then_movers_then_everything():
    assert MARKETDATA["fast_floor"] > MARKETDATA["live_floor"] > MARKETDATA["movers_floor"] > MARKETDATA["reserve"]
    assert MARKETDATA["fast_floor"] < MARKETDATA["daily_cap"]


# ---------------------------------------------------------------- the worker

FEED_OK = {"schema": 1, "reset_at": "2026-09-29T13:30:00Z", "left": 50_000, "disabled": None, "exhausted": False,
           "blocked_until": None}


class Fast(Options):
    """Stands in for `python -m radar.options --fast`; records the time and what else was running."""

    def __init__(self, clock, fake, took: float = 3.0):
        super().__init__(clock)
        self.fake, self.took = fake, took

    def __call__(self) -> dict:
        self.calls.append(iso(self.clock()))
        self.clock.t += self.took
        return {"status": "ok", "tickers": 3, "updated": 2, "kept": 1, "kept_reasons": {"cache_miss": 1},
                "duration_ms": 3000, "marketdata": {"credits_used": 2, "left": 49_000}}


def fast_worker(store, start: str, *, token: bool = True, feed: dict | None = FEED_OK, **kw):
    env = {"PATH": "x", **({"MARKETDATA_TOKEN": TOKEN} if token else {})}
    run_log = RunLog()
    w, clock, fake = make(store, start, env=env, run_log=run_log, **kw)
    w.refresh_options = Options(clock)
    w.fast_options = Fast(clock, fake)
    if feed is not None:
        store.put_option_feed(feed)
    return w, clock, fake, run_log


def within(calls: list[str], expected: list[str], slack_s: int = 10) -> bool:
    return len(calls) == len(expected) and all(0 <= at(c) - at(e) <= slack_s for c, e in zip(calls, expected))


def test_the_worker_runs_two_fast_refreshes_between_scans_and_nothing_else(radar_store):
    w, clock, fake, run_log = fast_worker(radar_store, "2026-09-28T14:05:20Z")
    run_until(w, clock, "2026-09-28T14:16:20Z")
    assert fake.ids == ["2026-09-28T14:05:00Z", "2026-09-28T14:10:00Z", "2026-09-28T14:15:00Z"]
    assert w.refresh_options.calls == ["2026-09-28T14:06:10Z", "2026-09-28T14:11:10Z", "2026-09-28T14:16:10Z"]
    # Scan at boundary + 0:50, its full refresh right after it, fast refreshes at + 2:50 and + 4:50.
    assert within(w.fast_options.calls, ["2026-09-28T14:07:50Z", "2026-09-28T14:09:50Z",
                                         "2026-09-28T14:12:50Z", "2026-09-28T14:14:50Z"])
    # Never during a scan: each ran between two ticks, and every one ended before the next scan started.
    for c in w.fast_options.calls:
        nxt = min(r.at for r in fake.runs if r.at > at(c))
        assert at(c) + FAST["timeout_s"] + FAST["guard_s"] <= nxt
    # No alerts, no scan_log or pipeline_run_log rows, no counter moved by the fast refreshes.
    assert len(scan_rows(radar_store)) == 3 and [r["meta"]["kind"] for r in run_log.rows] == ["tick"] * 3
    assert w.ticks_today == 3 and w.dispatch_alerts.batches == []


@pytest.mark.parametrize("token, feed", [(False, FEED_OK), (True, None), (True, {**FEED_OK, "disabled": "plan"}),
                                         (True, {**FEED_OK, "exhausted": True}),
                                         (True, {**FEED_OK, "left": MARKETDATA["fast_floor"] - 1}),
                                         (True, {**FEED_OK, "blocked_until": "2026-09-28T15:00:00Z"})])
def test_no_fast_refresh_without_a_token_or_while_the_feed_is_off(radar_store, caplog, token, feed):
    w, clock, fake, _ = fast_worker(radar_store, "2026-09-28T14:03:00Z", token=token, feed=feed)
    with caplog.at_level("DEBUG", logger="radar.worker"):
        run_until(w, clock, "2026-09-28T14:12:00Z")
    assert w.fast_options.calls == [] and len(fake.runs) == 2
    assert not [r for r in caplog.records if "fast" in r.getMessage()]


def test_the_config_switch_turns_it_off(radar_store, monkeypatch):
    monkeypatch.setitem(OPTIONS["fast"], "enabled", False)
    w, clock, fake, _ = fast_worker(radar_store, "2026-09-28T14:03:00Z")
    run_until(w, clock, "2026-09-28T14:12:00Z")
    assert w.fast_options.calls == []


def test_a_long_scan_skips_the_slot_it_ran_over_and_never_queues_it(radar_store):
    # The 14:05 scan takes 150 s: its full refresh starts at 14:08:20, past the 14:07:50 slot.
    w, clock, fake, _ = fast_worker(radar_store, "2026-09-28T14:05:40Z", durations={"2026-09-28T14:05:00Z": 150})
    run_until(w, clock, "2026-09-28T14:10:40Z")
    assert w.refresh_options.calls == ["2026-09-28T14:08:20Z"]
    assert within(w.fast_options.calls, ["2026-09-28T14:09:50Z"])


def test_a_scan_now_takes_precedence_and_the_fast_slot_after_it_is_skipped(radar_store):
    w, clock, fake, _ = fast_worker(radar_store, "2026-09-28T14:07:40Z")
    radar_store.put_scan_request({"id": "r1", "status": "pending", "requested_at": "2026-09-28T14:07:35Z",
                                  "requested_by": "u@example.com"})
    run_until(w, clock, "2026-09-28T14:10:40Z")
    # The request (picked up at 14:07:40) ran its tick and its full refresh (14:08:00): the 14:07:50 slot,
    # reached then, is skipped (an option refresh just started), never queued; 14:09:50 runs.
    assert fake.runs[0].run_id.endswith("-manual-140740")
    assert w.refresh_options.calls == ["2026-09-28T14:08:00Z"]
    assert within(w.fast_options.calls, ["2026-09-28T14:09:50Z"])


def test_a_fast_refresh_that_reports_off_or_raises_never_stops_the_radar(radar_store):
    w, clock, fake, _ = fast_worker(radar_store, "2026-09-28T14:06:30Z")
    def boom():
        raise RuntimeError("down")
    w.fast_options = boom
    run_until(w, clock, "2026-09-28T14:11:30Z")
    assert fake.ids == ["2026-09-28T14:10:00Z"]


# ---------------------------------------------------------------- refresh_fast (the subprocess's body)

@pytest.fixture
def full(radar_store, monkeypatch):
    """A full refresh at NOW with MarketData on (AAA, BBB radar names, MMM a mover); the wall clock pinned."""
    commit(radar_store, state_doc())
    monkeypatch.setenv("MARKETDATA_TOKEN", TOKEN)
    from radar import store as store_mod
    monkeypatch.setattr(store_mod, "_now", lambda: datetime.fromtimestamp(LATER, timezone.utc))

    def run(md: MD | None = None) -> dict:
        return options.refresh(radar_store, fetch=Yahoo(NOW), clock=lambda: NOW, md_fetch=md or MD())
    return run


@pytest.fixture
def no_yahoo_no_fmp(monkeypatch):
    """Armed by fast(): from then on any Yahoo or FMP call fails the test."""
    def boom(*a, **k):
        raise AssertionError("a fast refresh called Yahoo or FMP")

    def arm() -> None:
        import radar.context
        monkeypatch.setattr(options, "_yahoo_fetch", boom)
        monkeypatch.setattr(options, "_get", boom)
        monkeypatch.setattr(radar.context, "add_context", boom)
    _ARM.append(arm)
    yield
    _ARM.clear()


_ARM: list = []


class Moved(MD):
    """MarketData whose cached copy moved since the full refresh: every bid / ask `cents` higher and every `updated`
    `stamp_s` later (negative: an older snapshot)."""

    def __init__(self, *a, cents: float = 0.05, stamp_s: int = 120, **k):
        super().__init__(*a, **k)
        self.cents, self.stamp_s = cents, stamp_s

    def __call__(self, url: str, params: dict, timeout: float):
        st, h, body = super().__call__(url, params, timeout)
        if isinstance(body, dict) and isinstance(body.get("optionSymbol"), list):
            body = copy.deepcopy(body)
            for k in ("bid", "ask"):
                body[k] = [None if v is None else round(v + self.cents, 2) for v in body[k]]
            body["updated"] = [None if v is None else v + self.stamp_s for v in body["updated"]]
        return st, h, body


def fast(store, md: MD, at_: float = LATER) -> dict:
    for arm in _ARM:
        arm()
    return options.refresh_fast(store, clock=lambda: at_, md_fetch=md)


def syms(md: MD) -> list[str]:
    return sorted(u.rsplit("/", 2)[-2] for u, _ in md.calls)


def test_fast_refresh_reads_radar_names_and_movers_from_the_cache_only(radar_store, full, no_yahoo_no_fmp):
    full()
    before = radar_store.load_option_metrics()
    hist = len(radar_store.load_option_history())
    md = Moved()
    res = fast(radar_store, md)
    assert res["status"] == "ok" and res["updated"] == 3 and res["kept"] == 0
    assert res["tickers"] == 3 and res["movers"] == 1
    # One cached request per name, maxage 2min, no expiry list (live).
    assert syms(md) == ["AAA", "BBB", "MMM"]
    assert all(p["mode"] == "cached" and p["maxage"] == "2min" for _, p in md.calls)
    assert not [u for u, _ in md.calls if "/expirations/" in u]
    rows = radar_store.load_option_metrics()
    for t in ("AAA", "BBB", "MMM"):
        new, old = rows[t], before[t]
        assert new["as_of"] == iso(int(LATER)) and old["as_of"] == iso(int(NOW))
        assert set(new) == set(old)                             # the same document as the full refresh
        assert new["iv_first"] == old["iv_first"]               # the day's first reading is kept
        assert new["iv_change_pts"] == pytest.approx(new["iv_pct"] - old["iv_first"]["pct"], abs=0.05)
        assert new["source"] == "marketdata" and new["iv_risk"]["level"]
        assert (new["iv_score"] is None) == (old["iv_score"] is None)
    assert len(radar_store.load_option_history()) == hist        # no staleness-log rows


def test_a_cache_miss_keeps_the_row_and_spends_nothing(radar_store, full, no_yahoo_no_fmp):
    full()
    before = radar_store.load_option_metrics()
    md = MD({"AAA": [204], "BBB": [204], "MMM": [204]})
    res = fast(radar_store, md)
    assert res["updated"] == 0 and res["kept_reasons"] == {"cache_miss": 3}
    assert len(md.calls) == 3                                   # one cached request each, no live read
    assert radar_store.load_option_metrics() == before
    feed = radar_store.get_option_feed()
    assert feed["fast"]["last"]["credits_used"] == 0 and feed["fast"]["last"]["cache_misses"] == 3


def test_an_unchanged_quote_is_kept_by_content_whatever_its_stamp(radar_store, full, no_yahoo_no_fmp):
    full()
    before = radar_store.load_option_metrics()
    # The same quotes with a later `updated` (what a serve-time stamp would look like): nothing to write.
    res = fast(radar_store, Moved(cents=0, stamp_s=120))
    assert res["kept_reasons"] == {"unchanged": 3} and radar_store.load_option_metrics() == before
    # Read again 2 minutes on with the same stamp too: still unchanged (the stamp alone decides nothing).
    res = fast(radar_store, MD(), at_=LATER + 120)
    assert res["kept_reasons"] == {"unchanged": 3} and radar_store.load_option_metrics() == before
    # Every reading counts in the fast quote-age histogram, kept or not.
    assert radar_store.get_option_feed()["quote_ages"]["fast"]["n"] == 6


def test_an_older_snapshot_is_kept_as_not_newer(radar_store, full, no_yahoo_no_fmp):
    full()
    before = radar_store.load_option_metrics()
    res = fast(radar_store, Moved(stamp_s=-60))                 # other quotes, but `updated` before the row's
    assert res["kept_reasons"] == {"not_newer": 3} and radar_store.load_option_metrics() == before


def test_a_changed_quote_is_written_even_when_its_stamp_did_not_move(radar_store, full, no_yahoo_no_fmp):
    full()
    res = fast(radar_store, Moved(stamp_s=0))
    assert res["updated"] == 3 and res["kept"] == 0


def test_yahoo_rows_and_rows_of_another_day_are_left_alone(radar_store, full, no_yahoo_no_fmp):
    full(MD({"BBB": [500]}))                                    # BBB fell back to Yahoo
    md = Moved()
    res = fast(radar_store, md)
    assert res["kept_reasons"] == {"yahoo_row": 1} and syms(md) == ["AAA", "MMM"]
    md = MD()
    res = fast(radar_store, md, at_=NOW + 86_400)               # tomorrow: no row of today yet
    assert res["updated"] == 0 and md.calls == []


def test_movers_rotate_oldest_first_and_stop_before_the_radar_names(radar_store, full, no_yahoo_no_fmp, monkeypatch):
    st = state_doc()
    st["movers"] = [{"ticker": "MMM", "price": 10.0}, {"ticker": "NNN", "price": 10.0}, {"ticker": "OOO", "price": 10.0}]
    commit(radar_store, st)
    full()
    rows = radar_store.load_option_metrics()
    # NNN was read longest ago, OOO has no row from today (the full refresh's rotation reads it later).
    radar_store.put_option_metrics({"NNN": {**rows["NNN"], "as_of": iso(int(NOW) - 600)}},
                                   datetime.fromtimestamp(NOW, timezone.utc))
    radar_store.put_option_metrics({"OOO": {**rows["OOO"], "as_of": iso(int(NOW) - 86_400)}},
                                   datetime.fromtimestamp(NOW, timezone.utc))
    monkeypatch.setitem(OPTIONS["fast"], "movers_per_refresh", 1)
    md = MD()
    res = fast(radar_store, md)
    assert syms(md) == ["AAA", "BBB", "NNN"] and res["movers"] == 1
    # Under the fast movers floor (still above the radar names' one): the movers are kept, the radar names read.
    feed = copy.deepcopy(radar_store.get_option_feed())
    feed["day"]["credits_used"] = MARKETDATA["daily_cap"] - MARKETDATA["fast_movers_floor"]
    radar_store.put_option_feed(feed)
    md = MD()
    res = fast(radar_store, md, at_=LATER + 120)
    assert syms(md) == ["AAA", "BBB"] and res["kept_reasons"]["budget_fast_movers"] == 1


def test_context_and_earnings_are_carried_without_fmp(radar_store, full, no_yahoo_no_fmp):
    full()
    rows = radar_store.load_option_metrics()
    aaa = {**rows["AAA"], "catalysts": [{"kind": "news", "title": "x"}], "float": {"shares": 1},
           "context_source": "fmp", "context_at": iso(int(NOW)), "earnings_date": "2026-12-01",
           "earnings_time": "amc", "days_to_earnings": 6, "earnings_before_expiry": True,
           "last_earnings_date": "2026-10-30"}
    radar_store.put_option_metrics({"AAA": aaa}, datetime.fromtimestamp(NOW, timezone.utc))
    fast(radar_store, Moved())
    new = radar_store.load_option_metrics(["AAA"])["AAA"]
    for k in options.CONTEXT_KEYS:
        assert new.get(k) == aaa.get(k), k
    assert "Earnings 2026-12-01" in " ".join(new["iv_risk"]["reasons"])


def test_the_feed_document_keeps_the_full_refresh_and_counts_the_fast_ones(radar_store, full, no_yahoo_no_fmp):
    full()
    full_doc = radar_store.get_option_feed()
    fast(radar_store, Moved())
    doc = radar_store.get_option_feed()
    assert doc["last"] == full_doc["last"] and doc["day"]["by_source"] == full_doc["day"]["by_source"]
    assert doc["day"]["credits_used"] == full_doc["day"]["credits_used"] + 3
    f = doc["fast"]
    assert f["enabled"] is True and f["interval_s"] == FAST["interval_s"] and f["maxage_min"] == 2
    assert f["last"]["at"] == iso(int(LATER)) and f["last"]["updated"] == 3 and f["last"]["kept"] == 0
    assert f["day"] == {"runs": 1, "credits_used": 3, "updated": 3, "kept": 0}
    # The next full refresh carries the fast block.
    _ARM.clear()
    options.refresh(radar_store, fetch=Yahoo(NOW), clock=lambda: LATER + 60, md_fetch=MD())
    assert radar_store.get_option_feed()["fast"]["day"]["runs"] == 1


def test_fast_refresh_is_off_without_a_token_in_live_mode_or_under_its_floor(radar_store, full, monkeypatch):
    full()
    before = radar_store.get_option_feed()
    md = MD()
    feed = copy.deepcopy(before)
    feed["day"]["credits_used"] = MARKETDATA["daily_cap"] - MARKETDATA["fast_floor"]
    radar_store.put_option_feed(feed)
    assert fast(radar_store, md) == {"status": "off", "reason": "budget_fast"} and md.calls == []
    radar_store.put_option_feed({**before, "disabled": "unauthorized"})
    assert fast(radar_store, md)["reason"] == "unauthorized" and md.calls == []
    monkeypatch.setitem(MARKETDATA, "mode", "live")
    assert fast(radar_store, md)["reason"] == "mode" and md.calls == []
    monkeypatch.setitem(MARKETDATA, "mode", "cached")
    monkeypatch.delenv("MARKETDATA_TOKEN")
    sys.modules.pop("radar.marketdata", None)
    assert fast(radar_store, md) == {"status": "off", "reason": "no_token"}
    assert "radar.marketdata" not in sys.modules and md.calls == []
    import radar.marketdata  # noqa: F401 - restore for the other tests


def test_the_feed_in_fast_mode_never_reads_live():
    md = MD({"AAPL": [204]})
    f = MarketDataFeed(TOKEN, None, NOW, fetch=md, fast=True)
    assert metrics(f) is None and f.reasons["AAPL"] == "cache_miss" and f.run["live"] == 0 and len(md.calls) == 1
    md = MD()
    f = MarketDataFeed(TOKEN, None, NOW, fetch=md, fast=True, params={**MARKETDATA, "mode": "live"})
    assert metrics(f) is None and f.reasons["AAPL"] == "mode" and md.calls == []


class Recorder:
    """A store proxy that records every method a fast refresh calls."""

    def __init__(self, inner):
        self.inner, self.used = inner, set()

    def __getattr__(self, name):
        self.used.add(name)
        return getattr(self.inner, name)


def test_the_fast_path_cannot_reach_the_engine_snapshot_events_or_scan_log(radar_store, full, no_yahoo_no_fmp):
    full()
    state, engine = radar_store.load_state(), radar_store.load_engine_doc()
    scans = scan_rows(radar_store)
    rec = Recorder(radar_store)
    fast(rec, Moved())
    assert rec.used <= {"get_option_feed", "load_state", "load_option_metrics", "load_pack", "load_iv_histories",
                        "put_option_metrics", "put_option_feed"}
    assert radar_store.load_state() == state and radar_store.load_engine_doc() == engine
    assert scan_rows(radar_store) == scans
    # Neither module imports the engine: the replay scorecard (tests/radar/test_replay.py) cannot move.
    for mod in (options, sys.modules["radar.marketdata"]):
        src = open(mod.__file__).read()
        assert "from .engine" not in src and "radar.engine" not in src and "from . import engine" not in src
