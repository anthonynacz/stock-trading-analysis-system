"""Fast stock prices between scans (radar/live.py): the ring, the 2 / 4 minute moves, expiry, the FMP batch,
the GET /api/radar merge and the worker's slots with both fast jobs. No network: FMP is a fake."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from api import routes
from radar import live
from radar.config import LIVE, OPTIONS
from radar.tick import iso
from tests.radar.test_fast_options import FEED_OK, Fast, within
from tests.radar.test_tick import scan_rows
from tests.radar.test_worker import Options, RunLog, at, make, run_until

T0 = at("2026-09-28T14:06:15Z")          # 10:06:15 ET, in session
W2, W4 = LIVE["windows"]["2m"], LIVE["windows"]["4m"]


# ---------------------------------------------------------------- the moves

def test_two_and_four_minute_moves_use_the_point_nearest_the_target_inside_the_window():
    pts = [[T0 - 300, 100.0], [T0 - 240, 101.0], [T0 - 125, 102.0], [T0 - 100, 103.0], [T0, 104.04]]
    assert live.move(pts, W2) == pytest.approx(2.0)          # 125 s old (target 120) beats 100 s
    assert live.move(pts, W4) == pytest.approx(3.01)         # 240 s old
    # Irregular spacing: only a point 90 s old is in the 2-minute window; none is 180-300 s old.
    pts = [[T0 - 400, 99.0], [T0 - 90, 100.0], [T0, 101.0]]
    assert live.move(pts, W2) == pytest.approx(1.0) and live.move(pts, W4) is None


@pytest.mark.parametrize("age", [W2["min_s"] - 1, W2["max_s"] + 1])
def test_no_reference_inside_the_window_means_no_value(age):
    assert live.move([[T0 - age, 100.0], [T0, 101.0]], W2) is None
    assert live.move([[T0, 101.0]], W2) is None and live.move([], W2) is None


def test_the_ring_keeps_recent_points_only_and_drops_names_without_any():
    doc = None
    for k, px in enumerate([100.0, 101.0, 102.0, 103.0]):
        doc = live.update(doc, {"AAA": {"price": px, "prev_close": 95.0}, "BBB": {"price": 50.0, "prev_close": None}},
                          T0 + 120 * k)
    assert [p[0] - T0 for p in doc["tickers"]["AAA"]["pts"]] == [120, 240, 360]   # 0 is older than ring_s (330)
    assert doc["tickers"]["AAA"]["prev_close"] == 95.0 and doc["at"] == iso(int(T0 + 360))
    # AAA no longer quoted: its points age out; then the name is gone.
    doc = live.update(doc, {"BBB": {"price": 51.0}}, T0 + 700)
    assert "AAA" not in doc["tickers"] and doc["tickers"]["BBB"]["pts"] == [[int(T0 + 700), 51.0]]
    assert len(live.update(None, {}, T0)["tickers"]) == 0


def state(members=(), movers=(), generated=T0 - 60) -> dict:
    return {"schema": 1, "generated_at": iso(int(generated)), "tick_id": iso(int(generated) - 50),
            "members": list(members), "heating": [], "trending": [], "recent_exits": [], "movers": list(movers)}


def test_overlay_rows_today_since_entry_and_moves():
    doc = live.update(None, {"AAA": {"price": 100.0, "prev_close": 90.0}, "MMM": {"price": 20.0, "prev_close": 19.0}},
                      T0 - 120)
    doc = live.update(doc, {"AAA": {"price": 102.0, "prev_close": 90.0}, "MMM": {"price": 21.0, "prev_close": 19.0}},
                      T0)
    st = state(members=[{"ticker": "AAA", "entry_price": 96.0}], movers=[{"ticker": "MMM", "prev_close": 20.0}])
    out = live.overlay(doc, st, T0 + 5)
    a, m = out["rows"]["AAA"], out["rows"]["MMM"]
    assert a == {"price": 102.0, "at": iso(int(T0)), "chg_day_pct": 13.33, "since_entry_pct": 6.25,
                 "chg_2m_pct": 2.0, "chg_4m_pct": None}
    assert m["chg_day_pct"] == 5.0                    # against the mover's own previous close in the snapshot
    assert m["since_entry_pct"] is None and out["age_s"] == 5 and out["max_age_s"] == LIVE["max_age_s"]


def test_the_overlay_ages_out_and_never_shows_a_price_older_than_the_scan():
    doc = live.update(None, {"AAA": {"price": 100.0}}, T0)
    assert live.overlay(doc, state(), T0 + LIVE["max_age_s"]) is not None
    assert live.overlay(doc, state(), T0 + LIVE["max_age_s"] + 1) is None        # after the close / a failed refresh
    assert live.overlay(doc, state(generated=T0 + 10), T0 + 20) is None           # the scan is newer
    assert live.overlay(None, state(), T0) is None and live.overlay({"schema": 9}, state(), T0) is None


# ---------------------------------------------------------------- the refresh

class FMP:
    def __init__(self, status: int = 200, prices: dict | None = None):
        self.status, self.prices, self.calls = status, prices or {}, []

    def __call__(self, url: str, timeout: float):
        self.calls.append(url)
        syms = url.rsplit("/", 1)[-1].split(",")
        if self.status != 200:
            return self.status, None
        return 200, [{"symbol": s, "price": self.prices.get(s, 10.0), "previousClose": 9.5} for s in syms]


def seed_state(store, st: dict) -> None:
    store.commit_tick(state=st, engine_doc={"schema": 1}, member_rows=[], events=[],
                      scan_row={"v": 1, "tick": st["tick_id"], "run_id": "local"})


def test_one_batch_request_for_radar_names_and_movers(radar_store, monkeypatch):
    monkeypatch.setenv("FMP_API_KEY", "fmp-key-123")
    st = state(members=[{"ticker": "AAA", "entry_price": 9.0}], movers=[{"ticker": f"M{i}"} for i in range(350)])
    st["heating"] = [{"ticker": "HHH"}]
    seed_state(radar_store, st)
    before = (radar_store.load_state(), radar_store.load_engine_doc(), scan_rows(radar_store))
    fmp = FMP()
    res = live.refresh(radar_store, clock=lambda: T0, get=fmp)
    assert res == {"status": "ok", "tickers": 352, "quoted": 352, "duration_ms": res["duration_ms"]}
    assert len(fmp.calls) == 1 and fmp.calls[0].startswith(live.FMP_QUOTE_URL.format("AAA,HHH,M0,"))
    assert "fmp-key-123" not in fmp.calls[0]
    doc = radar_store.get_fast_quotes()
    assert doc["tickers"]["AAA"]["pts"] == [[int(T0), 10.0]] and len(doc["tickers"]) == 352
    # Display only: the snapshot, the engine document and the scan log are untouched.
    assert (radar_store.load_state(), radar_store.load_engine_doc(), scan_rows(radar_store)) == before


def test_a_failed_request_stores_nothing(radar_store, monkeypatch):
    monkeypatch.setenv("FMP_API_KEY", "k")
    seed_state(radar_store, state(members=[{"ticker": "AAA"}]))
    assert live.refresh(radar_store, clock=lambda: T0, get=FMP(status=429))["status"] == "error"
    assert radar_store.get_fast_quotes() is None


def test_without_a_key_or_switched_off_nothing_is_requested(radar_store, monkeypatch):
    seed_state(radar_store, state(members=[{"ticker": "AAA"}]))
    fmp = FMP()
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    assert live.refresh(radar_store, get=fmp) == {"status": "off", "reason": "no_key"}
    monkeypatch.setenv("FMP_API_KEY", "k")
    assert live.refresh(radar_store, get=fmp, params={**LIVE, "enabled": False})["status"] == "off"
    assert fmp.calls == [] and radar_store.get_fast_quotes() is None


# ---------------------------------------------------------------- GET /api/radar

class Store:
    def __init__(self, st: dict, fq: dict | None):
        self.st, self.fq = st, fq

    def load_state(self):
        return self.st

    def get_scan_request(self):
        return None

    def get_extended(self):
        return None

    def get_option_feed(self):
        return None

    def load_option_metrics(self, tickers=None):
        return {}

    def get_fast_quotes(self):
        return self.fq


@pytest.mark.asyncio
async def test_the_api_serves_the_overlay_under_its_own_key_and_leaves_the_snapshot_as_scanned(monkeypatch):
    now = datetime.now(timezone.utc).timestamp()
    st = state(members=[{"ticker": "AAA", "entry_price": 9.0, "last_price": 9.5, "chg_day_pct": 1.0}],
               movers=[{"ticker": "MMM", "prev_close": 9.0, "change_pct": 3.0, "price": 9.27}], generated=now - 100)
    doc = live.update(live.update(None, {"AAA": {"price": 9.9}, "MMM": {"price": 9.9}}, now - 120),
                      {"AAA": {"price": 10.0}, "MMM": {"price": 9.9}}, now - 2)
    out = await routes.radar_snapshot(store=Store(copy.deepcopy(st), doc), user=SimpleNamespace(id=1, role="USER"))
    assert out["members"] == st["members"] and out["movers"] == st["movers"]       # the scan's record
    rows = out["fast_quotes"]["rows"]
    assert rows["AAA"]["since_entry_pct"] == 11.11 and rows["AAA"]["chg_2m_pct"] == 1.01
    assert rows["MMM"]["chg_day_pct"] == 10.0
    stale = await routes.radar_snapshot(store=Store(st, live.update(None, {"AAA": {"price": 1.0}}, now - 400)),
                                        user=SimpleNamespace(id=1, role="USER"))
    assert stale["fast_quotes"] is None


# ---------------------------------------------------------------- the worker: both fast jobs in each slot

class Prices:
    def __init__(self, clock, took: float = 1.0):
        self.clock, self.took, self.calls = clock, took, []

    def __call__(self) -> dict:
        self.calls.append(iso(self.clock()))
        self.clock.t += self.took
        return {"status": "ok", "tickers": 3, "quoted": 3}


def test_prices_after_each_scan_and_both_fast_jobs_in_each_slot(radar_store):
    env = {"PATH": "x", "FMP_API_KEY": "k", "MARKETDATA_TOKEN": "t"}
    run_log = RunLog()
    w, clock, fake = make(radar_store, "2026-09-28T14:05:20Z", env=env, run_log=run_log)
    w.refresh_options = Options(clock)
    w.fast_options = Fast(clock, fake)
    w.refresh_prices = Prices(clock)
    radar_store.put_option_feed(FEED_OK)
    run_until(w, clock, "2026-09-28T14:11:30Z")
    # Scan 14:05:50 (20 s) -> prices 14:06:10 -> full options 14:06:11; slots 14:07:50 and 14:09:50: prices,
    # then options; scan 14:10:50 -> prices 14:11:10.
    assert within(w.refresh_prices.calls, ["2026-09-28T14:06:10Z", "2026-09-28T14:07:50Z", "2026-09-28T14:09:50Z",
                                           "2026-09-28T14:11:10Z"])
    assert w.refresh_options.calls == ["2026-09-28T14:06:11Z", "2026-09-28T14:11:11Z"]
    # Options right after prices in the same slot, never at the same time.
    assert [at(c) for c in w.fast_options.calls] == [at(c) + 1 for c in w.refresh_prices.calls[1:3]]
    assert len(scan_rows(radar_store)) == 2 and [r["meta"]["kind"] for r in run_log.rows] == ["tick", "tick"]


def test_prices_run_without_a_marketdata_token(radar_store):
    w, clock, fake = make(radar_store, "2026-09-28T14:05:40Z", env={"PATH": "x", "FMP_API_KEY": "k"})
    w.refresh_options, w.fast_options, w.refresh_prices = Options(clock), Fast(clock, fake), Prices(clock)
    run_until(w, clock, "2026-09-28T14:10:40Z")
    assert within(w.refresh_prices.calls, ["2026-09-28T14:06:10Z", "2026-09-28T14:07:50Z", "2026-09-28T14:09:50Z"])
    assert w.fast_options.calls == []


def test_no_fmp_key_no_price_refresh_and_no_log(radar_store, caplog):
    w, clock, fake = make(radar_store, "2026-09-28T14:05:20Z", env={"PATH": "x"})
    w.refresh_prices = Prices(clock)
    with caplog.at_level("DEBUG", logger="radar.worker"):
        run_until(w, clock, "2026-09-28T14:10:40Z")
    assert w.refresh_prices.calls == [] and not [r for r in caplog.records if "price" in r.getMessage()]


def test_no_price_refresh_after_the_final_tick(radar_store):
    w, clock, fake = make(radar_store, "2026-09-28T19:59:00Z", env={"PATH": "x", "FMP_API_KEY": "k"})
    w.refresh_prices = Prices(clock)
    run_until(w, clock, "2026-09-28T20:02:00Z")
    assert w.refresh_prices.calls == ["2026-09-28T19:59:50Z"]          # the last slot; none after the close
    assert OPTIONS["fast"]["enabled"] and LIVE["enabled"]               # both default on
