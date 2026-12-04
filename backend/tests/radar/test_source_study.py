"""The MarketData-vs-Yahoo source study: shadow reads in the full refresh (radar/shadow.py), the quote-age histogram
(radar/quote_ages.py) and the report (radar/source_compare.py). MarketData and Yahoo are fakes behind their fetch
seams; the store is the real RadarStore on SQLite. Nothing here touches the network."""
from __future__ import annotations

import copy
import random
from datetime import date, datetime, timedelta, timezone

import pytest

from radar import option_lag, options, quote_ages, shadow, source_compare
from radar import calendar_nyse as cal
from radar.config import QUOTE_AGE_EDGES_S, SOURCE_STUDY
from tests.radar.test_marketdata import MD, NOW, TOKEN, commit, state_doc
from tests.radar.test_api_alerts import client_for  # noqa: F401 - fixture
from tests.radar.test_options import Yahoo, call, result

UTC = timezone.utc
TODAY = options.et_date(NOW)


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    monkeypatch.setattr(options.time, "sleep", lambda s: None)


@pytest.fixture
def md_on(radar_store, monkeypatch):
    """MarketData on, the radar's state committed (AAA member up, BBB warming up down, MMM a mover), the store's
    wall clock pinned to NOW."""
    commit(radar_store, state_doc())
    monkeypatch.setenv("MARKETDATA_TOKEN", TOKEN)
    from radar import store as store_mod
    monkeypatch.setattr(store_mod, "_now", lambda: datetime.fromtimestamp(NOW, UTC))
    return radar_store


def run(store, yahoo=None, md=None, at=NOW) -> dict:
    return options.refresh(store, fetch=yahoo or Yahoo(at), clock=lambda: at, md_fetch=md or MD())


def strip(doc: dict) -> dict:
    return {k: v for k, v in doc.items() if k not in ("source_study", "quote_ages")}


# ---------------------------------------------------------------- shadow reads in the full refresh

def test_shadow_reads_record_pairs_and_leave_everything_else_as_without_the_study(md_on, radar_store, tmp_path,
                                                                                 monkeypatch):
    yahoo = Yahoo(NOW)
    res = run(radar_store, yahoo)
    assert res["shadow"]["status"] == "ok" and res["shadow"]["recorded"] == 3 and res["shadow"]["failed"] == 0
    assert {u.rsplit("/", 1)[-1] for u, _, _ in yahoo.calls} == {"AAA", "BBB", "MMM"}
    pairs = radar_store.load_option_shadow()
    assert [(p["ticker"], p["tier"], p["direction"]) for p in pairs] == [("AAA", "radar", "up"), ("BBB", "radar", "down"),
                                                                       ("MMM", "mover", None)]
    for p in pairs:
        assert p["md"]["source"] == "marketdata" and p["yahoo"]["source"] == "yahoo" and p["yahoo"]["delayed"] is True
        assert "fallback" not in p["yahoo"] and p["yahoo"]["read_at"] and "yahoo_times" in p["yahoo"]
        assert p["md"]["quote_age_s"] == 0 and "iv_clean" in p["md"] and "iv_score_value" in p["md"]
    with_study = (radar_store.load_option_metrics(), radar_store.get_option_feed(), radar_store.load_option_history())

    # The same refresh with the study off, on a fresh store: rows, iv_first, history and feed counters identical.
    from sqlalchemy import create_engine
    from db.models import Base
    from radar.store import RADAR_TABLES, RadarStore
    url = f"sqlite:///{(tmp_path / 'off.db').as_posix()}"
    Base.metadata.create_all(create_engine(url), tables=list(RADAR_TABLES))
    off = RadarStore(url)
    try:
        commit(off, state_doc())
        monkeypatch.setitem(SOURCE_STUDY, "enabled", False)
        yahoo_off = Yahoo(NOW)
        res_off = run(off, yahoo_off)
        assert res_off["shadow"] == {"status": "off"} and yahoo_off.calls == []
        rows, feed, hist = off.load_option_metrics(), off.get_option_feed(), off.load_option_history()
    finally:
        off.close()
    assert with_study[0] == rows                               # the live rows (iv_first included) are untouched
    assert strip(with_study[1]) == strip(feed)                 # credits, by_source, fallbacks, last
    assert [h["metrics"] for h in with_study[2]] == [h["metrics"] for h in hist]
    study = with_study[1]["source_study"]
    assert study["state"] == "running" and study["started"] == TODAY.isoformat() and study["pairs"] == 3
    assert study["ends"] == cal.next_sessions(TODAY, SOURCE_STUDY["trading_days"])[-1].day.isoformat()
    assert study["day"]["recorded"] == 3 and study["day"]["yahoo_requests"] == len(yahoo.calls)


def test_only_tickers_marketdata_served_are_shadowed_and_the_cap_puts_radar_names_first(md_on, radar_store,
                                                                                       monkeypatch):
    monkeypatch.setitem(SOURCE_STUDY, "per_refresh", 1)
    yahoo = Yahoo(NOW)
    run(radar_store, yahoo, MD({"AAA": [500]}))                # AAA falls back to Yahoo: not a pair
    assert [p["ticker"] for p in radar_store.load_option_shadow()] == ["BBB"]
    assert shadow.pick({"M": {"source": "marketdata"}, "R": {"source": "marketdata"}}, ["R"], 5) == [
        ("R", "radar"), ("M", "mover")]


def test_failed_and_quote_less_yahoo_reads_record_nothing(md_on, radar_store):
    quoteless = [call(100, bid=None, ask=None)]                            # Yahoo before ~09:46 ET
    nobid = {**result(NOW, calls=quoteless), "_calls": quoteless}
    yahoo = Yahoo(NOW, by_symbol={"BBB": nobid}, statuses={"AAA": [429, 429]})
    res = run(radar_store, yahoo)
    assert res["shadow"]["failed"] == 1 and res["shadow"]["no_quotes"] == 1 and res["shadow"]["recorded"] == 1
    assert [p["ticker"] for p in radar_store.load_option_shadow()] == ["MMM"]
    day = radar_store.get_option_feed()["source_study"]["day"]
    assert day["failed"] == 1 and day["no_quotes"] == 1 and day["tried"] == 3


def test_no_shadow_reads_without_marketdata_outside_the_session_or_without_time(radar_store, monkeypatch):
    commit(radar_store, state_doc())
    yahoo = Yahoo(NOW)
    assert "shadow" not in run(radar_store, yahoo)            # no token: Yahoo serves, nothing to compare
    assert radar_store.load_option_shadow() == []
    monkeypatch.setenv("MARKETDATA_TOKEN", TOKEN)
    res = options.refresh(radar_store, ["AAA"], fetch=Yahoo(NOW), clock=lambda: NOW, md_fetch=MD(), marketdata=False)
    assert "shadow" not in res                                  # extended hours: no MarketData, no study
    after = datetime(2026, 11, 25, 17, 0, tzinfo=cal.ET).timestamp()
    assert "shadow" not in run(radar_store, Yahoo(after), at=after)   # after the close
    monkeypatch.setitem(SOURCE_STUDY, "start_by_s", -1)        # the real work used up the time
    yahoo = Yahoo(NOW)
    res = run(radar_store, yahoo)
    assert res["shadow"]["status"] == "no_time" and yahoo.calls == [] and radar_store.load_option_shadow() == []
    assert radar_store.get_option_feed()["source_study"]["day"]["not_started"] == 1


def test_the_study_stops_after_its_end_date(md_on, radar_store, monkeypatch):
    monkeypatch.setitem(SOURCE_STUDY, "end_date", (TODAY - timedelta(days=1)).isoformat())
    yahoo = Yahoo(NOW)
    res = run(radar_store, yahoo)
    assert res["shadow"] == {"status": "ended"} and yahoo.calls == []
    assert radar_store.get_option_feed()["source_study"]["state"] == "ended"
    # Without an end date: trading_days sessions from the first day it collected.
    doc = shadow.study_doc({"started": "2026-11-20"}, NOW, {**SOURCE_STUDY, "end_date": None, "trading_days": 3})
    assert doc["ends"] == "2026-11-24" and doc["state"] == "ended"      # Fri 20, Mon 23, Tue 24
    assert shadow.study_doc(None, NOW, {**SOURCE_STUDY, "enabled": False})["state"] == "off"


def test_the_deadline_abandons_slow_reads_and_the_refresh_returns(radar_store):
    """collect() on its own: a monotonic clock past the deadline after the first request."""
    clock = {"t": 0.0}

    def mono() -> float:
        return clock["t"]

    def slow(url, params, timeout):
        clock["t"] += 100.0                                   # every request "takes" 100 s
        return Yahoo(NOW)(url, params, timeout)

    got = {"AAA": {"source": "marketdata", "sides": {}}, "BBB": {"source": "marketdata", "sides": {}}}
    doc, res = shadow.collect(radar_store, state={}, got=got, radar_list=["AAA", "BBB"], now=NOW, t0=0.0, fetch=slow,
                              base={}, histories={}, prev_study=None, cfg={**SOURCE_STUDY, "workers": 1}, mono=mono)
    assert res["recorded"] == 0 and res["cut_short"] + res["failed"] == 2 and res["yahoo_requests"] == 1
    assert radar_store.load_option_shadow() == []


def test_fast_refreshes_never_shadow(md_on, radar_store, monkeypatch):
    run(radar_store)
    def boom(*a, **k):
        raise AssertionError("a fast refresh ran the source study")
    monkeypatch.setattr(shadow, "collect", boom)
    monkeypatch.setattr(options, "_get", boom)                 # and never reads Yahoo
    res = options.refresh_fast(radar_store, clock=lambda: NOW + 120, md_fetch=MD())
    assert res["status"] == "ok" and res["updated"] == 3
    doc = radar_store.get_option_feed()
    assert doc["source_study"]["pairs"] == 3                    # carried by the fast refresh's write
    assert doc["quote_ages"]["fast"]["n"] == 3 and doc["quote_ages"]["full"]["n"] == 3


def test_option_lag_pairing_is_unchanged_by_the_study(md_on, radar_store):
    """option_lag reads radar_option_history only; the shadow rows live elsewhere and its Yahoo pairing rule
    (Yahoo-served rows only) is what it was."""
    t0 = datetime(2026, 11, 25, 15, 0, tzinfo=UTC)
    def row(minutes, source):
        return {"ticker": "AAA", "as_of": t0 + timedelta(minutes=minutes), "direction": "up",
                "metrics": {"sides": {}, "source": source}}
    hist = [row(0, "yahoo"), row(15, "yahoo"), row(20, "marketdata"), row(35, "marketdata")]
    assert len(option_lag.pairs(hist)) == 1
    run(radar_store, Yahoo(NOW))
    run(radar_store, Yahoo(NOW - 900), at=NOW - 900)
    assert len(radar_store.load_option_shadow()) == 6
    assert {h["metrics"]["source"] for h in radar_store.load_option_history()} == {"marketdata"}
    assert option_lag.pairs(radar_store.load_option_history()) == []      # shadow Yahoo readings never pair


# ---------------------------------------------------------------- the quote-age histogram

def test_quote_age_histogram_is_bounded_and_starts_over_each_day():
    doc = None
    for _ in range(50):
        doc = quote_ages.add(doc, NOW, "full", [3, 12, 40, 400, 5000, None], {"marketdata": 5, "yahoo": 1})
    full = doc["full"]
    assert len(full["counts"]) == len(QUOTE_AGE_EDGES_S) + 1 and sum(full["counts"]) == full["n"] == 250
    assert full["unknown"] == 50 and full["max_s"] == 5000 and doc["rows"] == {"marketdata": 250, "yahoo": 50}
    s = full["summary"]
    assert s["median_le_s"] == 45 and s["p90_le_s"] is None and s["over_last_edge"] is True
    doc = quote_ages.add(doc, NOW, "fast", [1, 2, 100])
    assert doc["fast"]["summary"]["median_le_s"] == 5 and doc["full"]["n"] == 250
    tomorrow = quote_ages.add(doc, NOW + 86_400, "fast", [7])
    assert tomorrow["full"]["n"] == 0 and tomorrow["fast"]["n"] == 1 and tomorrow["rows"] == {}
    assert tomorrow["day"] == (TODAY + timedelta(days=1)).isoformat()
    assert len(str(doc)) < 2000


def test_full_refresh_counts_marketdata_ages_and_rows_per_source(md_on, radar_store, monkeypatch):
    monkeypatch.setitem(SOURCE_STUDY, "enabled", False)
    run(radar_store, md=MD({"BBB": [500]}))
    qa = radar_store.get_option_feed()["quote_ages"]
    assert qa["rows"] == {"marketdata": 2, "yahoo": 1} and qa["full"]["n"] == 2
    assert qa["full"]["summary"]["median_le_s"] == 5            # the fixture chain is 0 s old


def test_the_api_serves_the_quote_ages_and_the_study(md_on, radar_store, client_for):
    run(radar_store)
    body = client_for(radar_store).get("/api/radar").json()
    feed = body["option_feed"]
    assert feed["quote_ages"]["full"]["summary"]["n"] == 3
    assert feed["source_study"]["pairs"] == 3 and feed["source_study"]["state"] == "running"


# ---------------------------------------------------------------- the report

T0 = datetime(2026, 11, 23, 15, 0, tzinfo=UTC)                 # Monday 10:00 ET


def reading(price: float, mid: float, iv: float, *, strike: float = 100.0, spread: float = 6.0, liq: str = "good",
            source: str = "marketdata", label: str = "fair", age: int | None = 5) -> dict:
    atm = {"strike": strike, "bid": round(mid * (1 - spread / 200), 4), "ask": round(mid * (1 + spread / 200), 4),
           "mid": mid, "iv_pct": iv, "spread_pct": spread}
    side = {"atm": atm, "liquidity": liq, "ntm_oi": 5000, "ntm_volume": 900}
    return {"price": price, "expiry": "2026-12-04", "dte": 11, "iv_pct": iv, "iv_label": label,
            "earnings_before_expiry": False, "sides": {"call": side, "put": copy.deepcopy(side)},
            "source": source, "delayed": source == "yahoo", "quote_age_s": age if source == "marketdata" else None,
            "read_at": None}


def synthetic(lag_min: int, *, tickers: int = 12, steps: int = 40, seed: int = 7) -> tuple[list[dict], list[dict]]:
    """Every 5 minutes, per ticker: a MarketData reading (random-walk mid and IV) in the history, and a pair whose
    Yahoo reading shows MarketData's mid / IV from `lag_min` minutes earlier."""
    rnd = random.Random(seed)
    shadows, history = [], []
    for k in range(tickers):
        t = f"T{k:02d}"
        mids, ivs = [2.0], [40.0]
        for _ in range(steps + 10):
            mids.append(max(0.2, mids[-1] * (1 + rnd.gauss(0, 0.04))))
            ivs.append(max(10.0, ivs[-1] + rnd.gauss(0, 0.8)))
        for i in range(5, steps + 5):
            at = T0 + timedelta(minutes=5 * i)
            md = reading(100.0 + 0.01 * i, round(mids[i], 4), round(ivs[i], 2))
            history.append({"ticker": t, "as_of": at, "direction": "up", "metrics": md})
            j = i - lag_min // 5
            y = reading(100.0 + 0.01 * i, round(mids[j], 4), round(ivs[j], 2), source="yahoo")
            shadows.append({"ticker": t, "as_of": at, "direction": "up", "tier": "radar" if k < 8 else "mover",
                            "md": md, "yahoo": y})
    return shadows, history


def test_the_lag_test_finds_a_planted_15_minute_delay():
    rep = source_compare.report(*synthetic(15, tickers=24))
    lt = rep["lag_test"]["mid"]
    assert lt["mode_lag"] == 15 and lt["best_lag_pct"][15] >= 99 and lt["informative"] > 300
    assert lt["median_diff"][15] == 0 and lt["median_diff"][0] > 0
    assert rep["lag_test"]["iv"]["mode_lag"] == 15
    assert lt["closer_at_15_than_0"]["pct"] == 100.0
    assert rep["enough"] is True and any("15 min earlier" in c for c in rep["conclusions"])
    assert rep["all"]["sizes"]["mid_pct"]["median"] > 0


def test_without_a_delay_the_same_moment_matches_best():
    rep = source_compare.report(*synthetic(0))
    lt = rep["lag_test"]["mid"]
    assert lt["mode_lag"] == 0 and lt["best_lag_pct"][0] >= 99
    a = rep["all"]
    assert a["sizes"]["mid_pct"]["median"] == 0 and a["disagree"]["option_verdict"]["differ_pct"] == 0
    assert any("no sign of a delay" in c for c in rep["conclusions"])


def test_counts_splits_and_disagreements():
    shadows, history = synthetic(0, tickers=2, steps=8)
    # One pair: Yahoo's spread is wide (avoid), its strike differs, IV label differs, liquidity thin.
    p = shadows[0]
    p["yahoo"] = reading(100.0, 2.0, 40.0, strike=105.0, spread=18.0, liq="thin", source="yahoo", label="pricey")
    p["yahoo"]["yahoo_times"] = {"quote_time": int(p["as_of"].timestamp()) - 20, "call_last_trade": None,
                                 "put_last_trade": None}
    p["yahoo"]["read_at"] = p["as_of"].strftime("%Y-%m-%dT%H:%M:%SZ")
    rep = source_compare.report(shadows, history)
    a = rep["all"]
    assert (a["pairs"], a["tickers"], a["sessions"], a["ticker_sessions"]) == (16, 2, 1, 2)
    d = a["disagree"]
    for k in ("atm_strike", "liquidity", "iv_label", "spread_bucket", "option_verdict", "option_side_verdict"):
        assert d[k]["compared"] == 16 and d[k]["differ_pct"] == 6.2, k
    assert d["option_verdict"]["yahoo_worse"] == 1 and d["option_verdict"]["yahoo_better"] == 0
    assert a["sizes"]["mid_pct"]["n"] == 15                     # the different strike is not compared
    assert rep["by_tier"]["radar"]["pairs"] == 16 and rep["by_tier"]["mover"]["pairs"] == 0
    assert rep["by_time"]["first_30"]["pairs"] + rep["by_time"]["midday"]["pairs"] == 16
    assert rep["ages"]["marketdata_s"]["median"] == 5 and rep["ages"]["yahoo_stock_quote_s"]["median"] == 20
    assert rep["enough"] is False and rep["conclusions"][0].startswith("Not enough data yet")
    txt = source_compare.text(rep)
    assert "too few for percentages" in txt and len(txt.splitlines()) <= 150


def test_fast_names_use_the_marketdata_price_15_minutes_earlier():
    shadows, history = synthetic(0, tickers=1, steps=10)
    for p in shadows[5:]:
        p["md"] = {**p["md"], "price": 103.0}                   # a 3% jump: fast once 15 min of history exist
    rep = source_compare.report(shadows, [h for h in history if h["as_of"] < shadows[5]["as_of"]])
    assert rep["fast"]["pairs"] >= 1 and rep["fast"]["move_unknown"] >= 1


def test_option_side_verdict_adds_the_iv_and_earnings_cautions():
    m = reading(100.0, 2.0, 40.0)
    assert source_compare.option_verdict(m, "up") == "ok" == source_compare.option_side_verdict(m, "up")
    assert source_compare.option_side_verdict({**m, "iv_label": "expensive"}, "up") == "caution"
    assert source_compare.option_side_verdict({**m, "reported_earnings": True}, "down") == "caution"
    assert source_compare.option_side_verdict({**m, "dte": 2}, "up") == "caution"
    wide = reading(100.0, 2.0, 40.0, spread=20.0)
    assert source_compare.option_side_verdict({**wide, "iv_label": "pricey"}, "up") == "avoid"
    assert source_compare.spread_bucket(10.0) == "<=10%" and source_compare.spread_bucket(15.0) == "10-15%"
    assert source_compare.spread_bucket(15.1) == ">15%" and source_compare.spread_bucket(None) == "none"


def test_empty_report_and_cli(radar_store, monkeypatch, capsys):
    rep = source_compare.report([], [])
    assert rep["all"]["pairs"] == 0 and "No pairs yet" in rep["conclusions"][0]
    monkeypatch.setattr("radar.store.RadarStore", lambda *a, **k: radar_store)
    monkeypatch.setattr(radar_store, "close", lambda: None)
    assert source_compare.main([]) == 0
    assert "MarketData vs Yahoo" in capsys.readouterr().out
    assert source_compare.main(["--json"]) == 0


# ---------------------------------------------------------------- engine isolation

def test_the_study_cannot_reach_the_engine_snapshot_events_or_scan_log(md_on, radar_store):
    from tests.radar.test_fast_options import Recorder
    from tests.radar.test_tick import scan_rows
    state, engine = radar_store.load_state(), radar_store.load_engine_doc()
    scans = scan_rows(radar_store)
    rec = Recorder(radar_store)
    res = run(rec)
    assert res["shadow"]["recorded"] == 3
    # Exactly what the full refresh already used, plus the study's own table.
    assert rec.used <= {"get_option_feed", "load_state", "load_option_metrics", "load_pack", "load_iv_histories",
                        "put_option_metrics", "put_option_history", "put_option_feed", "put_option_shadow"}
    assert radar_store.load_state() == state and radar_store.load_engine_doc() == engine
    assert scan_rows(radar_store) == scans
    # None of the study's modules imports the engine: the replay scorecard (tests/radar/test_replay.py) cannot move.
    for mod in (shadow, quote_ages, source_compare):
        src = open(mod.__file__).read()
        assert "from .engine" not in src and "radar.engine" not in src and "from . import engine" not in src
    # And radar.tick stays import-light: it does not import them.
    tick_src = open(options.__file__.replace("options.py", "tick.py")).read()
    assert "shadow" not in tick_src and "source_compare" not in tick_src and "quote_ages" not in tick_src


# ---------------------------------------------------------------- the deploy request

def test_radar_compare_is_a_fixed_deploy_request_and_unknown_ones_are_refused():
    import os
    import re
    import shutil
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parents[3]
    script = (root / "scripts" / "deploy.sh").read_text()
    allowed = re.search(r"^\s*(auto \|[^)]*)\) ;;", script, re.M).group(1)
    requests = [x.strip() for x in allowed.split("|")]
    workflow = (root / ".github" / "workflows" / "deploy.yml").read_text()
    options_line = re.search(r"options: \[([^\]]*)\]", workflow).group(1)
    assert "radar-compare" in requests and [x.strip() for x in options_line.split(",")] == requests
    branch = script.split('if [ "$want" = radar-compare ]; then', 1)[1].split("fi", 1)[0]
    assert "docker compose exec -T radar python -m radar.source_compare" in branch and "exit 0" in branch
    assert "git pull" not in branch and "build" not in branch          # read-only: no pull, no rebuild
    assert "radar-compare" in (root / "docs" / "deploy.md").read_text()
    if shutil.which("bash"):
        for bad in ("x; rm -rf y", "radar-compare; ls", "radar-compare x"):
            r = subprocess.run(["bash", str(root / "scripts" / "deploy.sh")], env={**os.environ, "SSH_ORIGINAL_COMMAND": bad},
                               capture_output=True, text=True, timeout=30)
            assert r.returncode == 2 and "unknown request" in r.stderr
