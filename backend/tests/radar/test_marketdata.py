"""MarketData.app as the radar's option-chain source (radar/marketdata.py), Yahoo the fallback.

Fixtures are real AAPL responses (the free, tokenless sample: the 2026-11-25 close), trimmed by the request
filters. No test touches the network: MarketData and Yahoo are both fakes behind their fetch seams.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from radar import calendar_nyse as cal
from radar import option_lag, options
from radar.config import MARKETDATA
from radar.marketdata import MarketDataFeed, http_fetch, marketdata_chains, mask, translate
from tests.radar.test_options import Yahoo

FX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 25, 15, 59, tzinfo=cal.ET).timestamp()      # in session; the chains say 16:00 ET
UPDATED = 1795640400                                                  # 2026-11-25 16:00 ET, every contract
TOKEN = "md-secret-token-123"
RESET = int(datetime(2026, 11, 26, 9, 30, tzinfo=cal.ET).timestamp())   # X-Api-Ratelimit-Reset: the next 09:30 ET


def load(name: str) -> dict:
    return json.loads((FX / f"marketdata_{name}.json").read_text())


def hdr(consumed: int = 1, remaining: int = 90_000, limit: int = 100_000) -> dict:
    return {"x-api-ratelimit-consumed": str(consumed), "x-api-ratelimit-remaining": str(remaining),
            "x-api-ratelimit-limit": str(limit), "x-api-ratelimit-reset": str(RESET)}


class MD:
    """The MarketData fetch seam: AAPL fixtures for any symbol; `status` overrides per symbol (a list is a
    queue, consumed per request); records every call."""

    def __init__(self, status: dict | None = None, *, remaining: int = 90_000, raise_exc: Exception | None = None):
        self.status = status or {}
        self.remaining = remaining
        self.raise_exc = raise_exc
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, params: dict, timeout: float):
        self.calls.append((url, dict(params)))
        if self.raise_exc is not None:
            raise self.raise_exc
        sym = url.rstrip("/").rsplit("/", 1)[-1]
        st = self.status.get(sym, 203)
        if isinstance(st, list):
            st = st.pop(0) if st else 203
        if st not in (200, 203):
            body = None if st == 204 else {"s": "error", "errmsg": "x"}
            return st, hdr(0, self.remaining), body
        if "/expirations/" in url:
            return st, hdr(1, self.remaining), load("expirations_aapl")
        if params.get("mode") == "cached":
            return st, hdr(1, self.remaining), load("chain_aapl_window")
        name = {"2026-12-02": "front", "2026-12-31": "term", "2026-12-09": "swing"}[params["expiration"]]
        body = load(f"chain_aapl_{name}")
        return st, hdr(len(body["optionSymbol"]), self.remaining), body


def feed(md: MD, *, now: float = NOW, state: dict | None = None, **p) -> MarketDataFeed:
    return MarketDataFeed(TOKEN, state, now, fetch=md, params={**MARKETDATA, **p}, clock=lambda: now)


def metrics(f: MarketDataFeed, sym: str = "AAPL", tier: str = "radar", now: float = NOW) -> dict | None:
    return options.ticker_metrics(f.chains(lambda s: tier, lambda s: 355.58), sym, now, {"sigma_d": 0.015})


# ---------------------------------------------------------------- translation (recorded responses)

def test_translate_turns_the_columnar_chain_into_yahoo_shaped_expiries():
    chains, spot, newest = translate(load("chain_aapl_window"))
    assert spot == 355.58 and newest == UPDATED
    dec2 = int(datetime(2026, 12, 2, tzinfo=timezone.utc).timestamp())         # 00:00 UTC, Yahoo's stamp
    assert dec2 in chains and options.exp_date(dec2).isoformat() == "2026-12-02"
    ch = chains[dec2]
    assert len(ch["calls"]) == len(ch["puts"]) == 6
    c = ch["calls"][0]
    assert set(c) >= {"contractSymbol", "strike", "bid", "ask", "lastPrice", "volume", "openInterest",
                      "impliedVolatility", "expiration"}
    assert c["contractSymbol"].startswith("AAPL261202C") and 0.05 < c["impliedVolatility"] < 1.0  # a fraction
    assert [x["strike"] for x in ch["calls"]] == sorted(x["strike"] for x in ch["calls"])


def test_cached_mode_one_request_serves_every_expiry_the_metrics_need():
    md = MD()
    f = feed(md)
    doc = metrics(f)
    assert len(md.calls) == 1                                        # front, ~30-day and swing from one response
    url, params = md.calls[0]
    assert url.endswith("/options/chain/AAPL/") and TOKEN not in url and TOKEN not in json.dumps(params)
    assert params["mode"] == "cached" and params["maxage"] == "5min" and params["dte"] == "0-70"
    assert params["strike"] == "312.91-398.25"                      # ±(10% + 2%) of the radar's price
    assert doc["price"] == 355.58 and doc["expiry"] == "2026-12-02" and doc["dte"] == 7
    assert doc["iv_30d_expiry"] == "2026-12-31" and doc["swing"]["expiry"] == "2026-12-09"
    assert doc["iv_clean"]["iv30_pct"] == pytest.approx(24.6, abs=0.2)
    assert doc["sides"]["call"]["atm"]["strike"] == 355.0 and doc["sides"]["put"]["atm"]["iv_pct"]
    assert doc["weeklies"] is True
    # The radar's own Black-Scholes delta, not the provider's (0.5x either way, but computed the same for both sources).
    assert doc["sides"]["call"]["atm"]["delta"] == options.greeks(355.58, 355.0, doc["iv_pct"], 7, "call")["delta"]
    # The fixture's `updated` (16:00 ET) is 60 s after the pinned receipt time (15:59): counted, age floored at 0.
    assert f.meta["AAPL"] == {"age_s": 0, "delayed": False, "mode": "cached",
                              "stamp": {"received_at": NOW, "server_date": None, "updated_min": UPDATED,
                                        "updated_max": UPDATED, "updated_distinct": 1, "contracts": 156,
                                        "age_s": 0, "ahead_s": 60.0}}
    assert f.run["cache_hits"] == 1 and f.run["credits_used"] == 1 and f.run["stamp_ahead"] == 1


def test_no_radar_price_falls_back_to_the_strike_limit():
    md = MD()
    f = feed(md)
    options.ticker_metrics(f.chains(lambda s: "radar"), "AAPL", NOW, None)
    assert md.calls[0][1]["strikeLimit"] == MARKETDATA["strike_limit"] and "strike" not in md.calls[0][1]


def test_live_mode_reads_the_expiry_list_then_each_expiry_it_needs():
    md = MD()
    f = feed(md, mode="live")
    doc = metrics(f)
    got = [(u.split("/options/")[1], p) for u, p in md.calls]
    assert got == [("expirations/AAPL/", {}),
                   ("chain/AAPL/", {"expiration": "2026-12-02", "strike": "312.91-398.25"}),
                   ("chain/AAPL/", {"expiration": "2026-12-31", "strikeLimit": 2}),
                   ("chain/AAPL/", {"expiration": "2026-12-09", "strikeLimit": 2})]
    assert doc["expiry"] == "2026-12-02" and doc["iv_30d_pct"] and doc["swing"]["call"]["strike"] == 355.0
    assert doc["ntm_call_oi"] > 0 and doc["liquidity"] in ("good", "fair", "thin")
    # Credits from X-Api-Ratelimit-Consumed: 1 for the list, 1 per contract returned.
    assert f.run["credits_used"] == 1 + 62 + 4 + 4 and f.run["live"] == 1
    assert f.remaining == 90_000 and f.limit == 100_000


def test_cache_miss_reads_radar_names_live_and_leaves_movers_to_yahoo():
    md = MD({"AAPL": [204]})
    f = feed(md)
    assert metrics(f, tier="radar") is not None and f.run["cache_misses"] == 1 and f.run["live"] == 1
    md2 = MD({"AAPL": [204]})
    f2 = feed(md2)
    assert metrics(f2, tier="mover") is None and f2.reasons["AAPL"] == "cache_miss" and len(md2.calls) == 1


# ---------------------------------------------------------------- budget

def test_budget_stops_live_then_movers_then_everything():
    p = MARKETDATA
    def state(used: int) -> dict:
        return {"schema": 1, "reset_at": "2026-11-26T14:30:00Z", "day": {"credits_used": used}}
    # Above every floor: a radar miss is read live.
    f = feed(MD({"AAPL": [204]}), state=state(0))
    assert metrics(f) is not None and f.run["live"] == 1
    # At the live floor: cached only, a miss goes to Yahoo.
    f = feed(MD({"AAPL": [204]}), state=state(p["daily_cap"] - p["live_floor"]))
    assert metrics(f) is None and f.reasons["AAPL"] == "cache_miss+budget_live"
    # At the movers floor: radar names still served (cached), movers not.
    f = feed(MD(), state=state(p["daily_cap"] - p["movers_floor"]))
    assert metrics(f, tier="radar") is not None
    assert metrics(f, sym="MMM", tier="mover") is None and f.reasons["MMM"] == "budget_movers"
    # At the reserve: nothing is requested.
    md = MD()
    f = feed(md, state=state(p["daily_cap"] - p["reserve"]))
    assert metrics(f) is None and f.reasons["AAPL"] == "budget" and md.calls == []


def test_the_remaining_header_counts_when_it_is_lower_than_the_cap():
    md = MD(remaining=1_500)                                      # the owner used the token elsewhere today
    f = feed(md)
    assert metrics(f) is not None                                 # this request reports the low balance...
    assert f.left() == 1_500
    assert metrics(f, sym="MSFT") is None and f.reasons["MSFT"] == "budget"     # ...and the next one stops


def test_a_429_on_credits_stops_the_day_and_the_reset_clears_it():
    md = MD({"AAPL": [429]}, remaining=0)
    f = feed(md)
    assert metrics(f) is None and f.reasons["AAPL"] == "rate_limited" and f.exhausted
    doc = f.doc({"AAPL": "yahoo"})
    f2 = feed(MD(), state=doc)                                    # the next refresh, same credit day
    assert metrics(f2) is None and f2.reasons["AAPL"] == "budget"
    after = datetime(2026, 11, 26, 9, 31, tzinfo=cal.ET).timestamp()
    f3 = feed(MD(), state=doc, now=after)                         # past 09:30 ET: a new day
    assert not f3.exhausted and f3.day["credits_used"] == 0


def test_the_feed_document_carries_the_day_and_the_last_refresh():
    f = feed(MD({"MSFT": [500]}))
    metrics(f)
    metrics(f, sym="MSFT")
    doc = f.doc({"AAPL": "marketdata", "MSFT": "yahoo"})
    assert doc["day"]["credits_used"] == 1 and doc["day"]["by_source"] == {"marketdata": 1, "yahoo": 1}
    assert doc["last"]["fallbacks"] == {"http_500": 1} and doc["last"]["by_source"] == {"marketdata": 1, "yahoo": 1}
    assert doc["reset_at"] == "2026-11-26T14:30:00Z"              # the header's reset, 09:30 ET
    nxt = feed(MD(), state=doc)
    assert nxt.day["credits_used"] == 1                           # carried within the credit day


def test_next_reset_is_0930_et_across_the_dst_change():
    from radar.marketdata import next_reset
    assert datetime.fromtimestamp(next_reset(NOW), cal.ET).strftime("%Y-%m-%d %H:%M") == "2026-11-26 09:30"
    before = datetime(2026, 11, 1, 1, 0, tzinfo=cal.ET).timestamp()     # DST ends at 02:00 that night
    assert datetime.fromtimestamp(next_reset(before), cal.ET).strftime("%Y-%m-%d %H:%M %Z") == "2026-11-01 09:30 EST"


# ---------------------------------------------------------------- failures fall back per ticker

@pytest.mark.parametrize("status,reason", [(500, "http_500"), (503, "http_503"), (404, "no_data"),
                                           (401, "unauthorized"), (402, "plan"), (403, "ip_blocked")])
def test_each_failure_class_falls_back(status, reason):
    f = feed(MD({"AAPL": [status]}))
    assert metrics(f) is None and f.reasons["AAPL"] == reason


def test_401_and_402_switch_marketdata_off_for_the_day_403_for_five_minutes():
    for st, gate in ((401, "unauthorized"), (402, "plan")):
        md = MD({"AAPL": [st]})
        f = feed(md)
        metrics(f)
        assert metrics(f, sym="MSFT") is None and f.reasons["MSFT"] == gate and len(md.calls) == 1
    md = MD({"AAPL": [403]})
    f = feed(md)
    metrics(f)
    assert f.blocked_until == NOW + 300
    doc = f.doc({})
    assert feed(MD(), state=doc, now=NOW + 120)._gate("radar") == "ip_blocked"
    assert feed(MD(), state=doc, now=NOW + 301)._gate("radar") is None


def test_network_errors_and_bad_bodies_fall_back():
    f = feed(MD(raise_exc=ConnectionError("reset")))
    assert metrics(f) is None and f.reasons["AAPL"] == "network"


def test_breaker_opens_after_three_failures_probes_and_closes():
    md = MD({s: [500] for s in ("A", "B", "C")})
    f = feed(md)
    for s in ("A", "B", "C"):
        metrics(f, sym=s)
    assert f.breakers["chain"]["open"]
    calls = len(md.calls)
    assert metrics(f, sym="D") is None and f.reasons["D"] == "breaker_open"
    assert metrics(f, sym="E") is None
    assert len(md.calls) == calls                                 # not sent while open
    assert metrics(f, sym="F") is not None                        # the 3rd call is a probe
    doc = f.doc({})
    f2 = feed(md, state=doc)                                      # persisted between refreshes
    assert f2.breakers["chain"]["open"] and f2.breakers["chain"]["good_probes"] == 1
    for s in ("G", "H", "I"):
        metrics(f2, sym=s)
    assert not f2.breakers["chain"]["open"]                       # the second good probe closed it


# ---------------------------------------------------------------- freshness

def test_a_stale_chain_during_the_session_falls_back():
    friday = datetime(2026, 11, 27, 10, 0, tzinfo=cal.ET).timestamp()      # half day, open; chain from Wednesday
    f = feed(MD(), now=friday)
    assert metrics(f, now=friday) is None and f.reasons["AAPL"] == "stale"


def test_outside_the_session_the_last_chain_is_served_marked_delayed():
    saturday = datetime(2026, 11, 28, 12, 0, tzinfo=cal.ET).timestamp()
    f = feed(MD(), now=saturday)
    doc = metrics(f, now=saturday)
    assert doc is not None and f.meta["AAPL"]["delayed"] is True and f.meta["AAPL"]["age_s"] > 86_400


def test_a_few_minutes_old_cached_chain_is_shown_as_delayed():
    later = UPDATED + MARKETDATA["delayed_after_s"] + 60          # 16:06 ET: past the close, guard off
    f = feed(MD(), now=later)
    metrics(f, now=later)
    assert f.meta["AAPL"]["delayed"] is True
    within = datetime(2026, 11, 25, 15, 59, tzinfo=cal.ET).timestamp()
    f = feed(MD(), now=within)
    metrics(f, now=within)
    assert f.meta["AAPL"]["delayed"] is False


# ---------------------------------------------------------------- age against the receipt time (2026-12-05)

class Slow(MD):
    """MD whose answers arrive `took` seconds after the request (the feed's clock advances), with a Date header
    `date_skew` seconds off our clock, and optional per-contract `updated` values."""

    def __init__(self, clock: list[float], took: float, *, date_skew: float = 0.0, spread_stamps: bool = False, **k):
        super().__init__(**k)
        self.clock, self.took, self.date_skew, self.spread_stamps = clock, took, date_skew, spread_stamps

    def __call__(self, url: str, params: dict, timeout: float):
        st, h, body = super().__call__(url, params, timeout)
        self.clock[0] += self.took
        h = {**h, "date": __import__("email.utils").utils.formatdate(self.clock[0] + self.date_skew, usegmt=True)}
        if self.spread_stamps and isinstance(body, dict):
            body = {**body, "updated": [UPDATED - 7 * (i % 3) for i in range(len(body["updated"]))]}
        return st, h, body


def slow_feed(md: Slow, clock: list[float], now: float) -> MarketDataFeed:
    return MarketDataFeed(TOKEN, None, now, fetch=md, params=dict(MARKETDATA), clock=lambda: clock[0])


def test_age_is_receipt_time_minus_updated_not_the_refresh_start():
    # The refresh starts 30 s before the snapshot stamp; the answer arrives 45 s later: 15 s after `updated`.
    start = UPDATED - 30
    clock = [start]
    f = slow_feed(Slow(clock, 45.0, date_skew=-1.0), clock, start)
    metrics(f, now=start)
    m = f.meta["AAPL"]
    assert m["age_s"] == 15 and m["stamp"]["received_at"] == start + 45 and m["stamp"]["ahead_s"] is None
    assert m["stamp"]["server_date"] == start + 44                    # the server's Date header, raw
    assert f.run["stamp_ahead"] == 0
    # The old measurement (refresh start minus `updated`, clamped) would have said 0 here.
    assert max(0.0, start - UPDATED) == 0


def test_a_stamp_ahead_of_the_receipt_is_counted_floored_and_kept_raw():
    start = UPDATED - 100
    clock = [start]
    f = slow_feed(Slow(clock, 1.0), clock, start)                     # arrives 99 s before its own `updated`
    doc = metrics(f, now=start)
    options.tag_source(doc, "marketdata", f, "AAPL")
    assert doc["quote_age_s"] == 0 and doc["quote_mode"] == "cached"
    assert doc["quote_stamp"]["ahead_s"] == 99.0 and doc["quote_stamp"]["updated_max"] == UPDATED
    assert f.run["stamp_ahead"] == 1 and f.day["stamp_ahead"] == 1
    out = f.doc({"AAPL": "marketdata"})
    assert out["last"]["stamp_ahead"] == 1 and out["day"]["stamp_ahead"] == 1
    # Within the tolerance (2 s) it is ordinary clock noise: not counted.
    clock = [UPDATED - 2]
    f = slow_feed(Slow(clock, 1.0), clock, UPDATED - 2)
    metrics(f, now=UPDATED - 2)
    assert f.run["stamp_ahead"] == 0 and f.meta["AAPL"]["stamp"]["ahead_s"] is None


def test_distinct_updated_values_are_counted():
    from radar.marketdata import stamp_stats
    clock = [UPDATED + 5]
    f = slow_feed(Slow(clock, 0.5, spread_stamps=True), clock, UPDATED + 5)
    metrics(f, now=UPDATED + 5)
    st = f.meta["AAPL"]["stamp"]
    assert (st["updated_min"], st["updated_max"], st["updated_distinct"]) == (UPDATED - 14, UPDATED, 3)
    assert stamp_stats(load("chain_aapl_window"))["distinct"] == 1     # the recorded sample: one snapshot time
    assert stamp_stats({"updated": []}) is None and stamp_stats(None) is None


def test_the_history_doc_carries_the_mode_and_the_raw_stamp():
    clock = [UPDATED + 20]
    f = slow_feed(Slow(clock, 1.0), clock, UPDATED + 20)
    doc = options.tag_source(metrics(f, now=UPDATED + 20), "marketdata", f, "AAPL")
    h = options.history_doc(doc)
    assert h["quote_mode"] == "cached" and h["quote_stamp"]["received_at"] == UPDATED + 21 and h["quote_age_s"] == 21


# ---------------------------------------------------------------- the refresh

def state_doc() -> dict:
    day = options.et_date(NOW).isoformat()
    return {"schema": 1, "session": {"date": day},
            "members": [{"ticker": "AAA", "intensity": 90, "direction": "up", "last_price": 355.0}],
            "heating": [{"ticker": "BBB", "direction": "down", "price": 350.0}],
            "movers": [{"ticker": "MMM", "price": 10.0}]}


def commit(store, state: dict) -> None:
    store.commit_tick(state=state, engine_doc={"schema": 1}, member_rows=[], events=[],
                      scan_row={"v": 1, "tick": "2026-11-25T20:55:00Z", "run_id": "local"})


def test_without_a_token_no_marketdata_code_runs(radar_store, monkeypatch, caplog):
    commit(radar_store, state_doc())
    sys.modules.pop("radar.marketdata", None)
    def boom(*a, **k):
        raise AssertionError("MarketData called without a token")
    with caplog.at_level(logging.DEBUG):
        res = options.refresh(radar_store, fetch=Yahoo(NOW), clock=lambda: NOW, md_fetch=boom)
    assert "radar.marketdata" not in sys.modules                 # not even imported
    assert res["ok"] == 3 and res["sources"] == {"yahoo": 3} and "marketdata" not in res
    assert radar_store.get_option_feed() is None
    rows = radar_store.load_option_metrics()
    for d in rows.values():
        assert d["source"] == "yahoo" and d["delayed"] is True and "fallback" not in d
        assert "source" not in (d.get("iv_first") or {})       # iv_first exactly as before
    assert not [r for r in caplog.records if "marketdata" in r.getMessage().lower()]
    import radar.marketdata  # noqa: F401 - restore for the other tests


def test_with_a_token_marketdata_serves_first_and_yahoo_the_rest(radar_store, monkeypatch):
    commit(radar_store, state_doc())
    monkeypatch.setenv("MARKETDATA_TOKEN", TOKEN)
    # put_option_metrics prunes rows older than 7 days by the wall clock: pin it to the test's NOW.
    from radar import store as store_mod
    monkeypatch.setattr(store_mod, "_now", lambda: datetime.fromtimestamp(NOW, timezone.utc))
    # The source study's Yahoo shadow reads would add AAA / MMM to the Yahoo calls: tests/radar/test_source_study.py.
    from radar.config import SOURCE_STUDY
    monkeypatch.setitem(SOURCE_STUDY, "enabled", False)
    md = MD({"BBB": [500]})
    yahoo = Yahoo(NOW)
    res = options.refresh(radar_store, fetch=yahoo, clock=lambda: NOW, md_fetch=md)
    assert res["sources"] == {"marketdata": 2, "yahoo": 1} and res["marketdata"]["fallbacks"] == {"http_500": 1}
    rows = radar_store.load_option_metrics()
    assert rows["AAA"]["source"] == "marketdata" and rows["AAA"]["delayed"] is False
    assert rows["AAA"]["quote_age_s"] == 0 and rows["AAA"]["iv_first"]["source"] == "marketdata"
    assert rows["BBB"]["source"] == "yahoo" and rows["BBB"]["fallback"] is True
    assert rows["BBB"]["fallback_reason"] == "http_500" and rows["BBB"]["delayed"] is True
    assert rows["MMM"]["source"] == "marketdata"                  # a mover, served cached
    assert {u.rsplit("/", 1)[-1] for u, _, _ in yahoo.calls} == {"BBB"}
    # The strike window follows each name's radar price.
    assert {p["strike"] for _, p in md.calls} == {"312.40-397.60", "308.00-392.00", "8.80-11.20"}
    feed_doc = radar_store.get_option_feed()
    assert feed_doc["last"]["by_source"] == {"marketdata": 2, "yahoo": 1} and feed_doc["day"]["credits_used"] == 2
    # The staleness log keeps the source, so option_lag can pair Yahoo rows only.
    hist = radar_store.load_option_history()
    assert {h["ticker"]: h["metrics"]["source"] for h in hist} == {"AAA": "marketdata", "BBB": "yahoo"}


def test_extended_hours_stay_on_yahoo(radar_store, monkeypatch):
    commit(radar_store, state_doc())
    monkeypatch.setenv("MARKETDATA_TOKEN", TOKEN)
    md = MD()
    res = options.refresh(radar_store, ["AAA"], fetch=Yahoo(NOW), clock=lambda: NOW, md_fetch=md, marketdata=False)
    assert md.calls == [] and res["sources"] == {"yahoo": 1} and radar_store.get_option_feed() is None
    src = (Path(options.__file__).parent / "extended.py").read_text()
    assert "options.refresh(store, picks, marketdata=False)" in src


def test_a_source_switch_resets_the_first_iv_reading():
    prev = {"iv_first": {"day": "2026-11-25", "expiry": "2026-12-02", "pct": 30.0, "at": "2026-11-25T15:00:00Z"}}
    md_doc = {"as_of": "2026-11-25T20:00:00Z", "expiry": "2026-12-02", "iv_pct": 24.0, "source": "marketdata"}
    out = options.carry_iv_first(dict(md_doc), prev, NOW)
    assert out["iv_first"]["pct"] == 24.0 and out["iv_first"]["source"] == "marketdata" and out["iv_change_pct"] == 0
    same = options.carry_iv_first(dict(md_doc), {"iv_first": out["iv_first"]}, NOW)
    assert same["iv_first"]["at"] == "2026-11-25T20:00:00Z"
    back = options.carry_iv_first({**md_doc, "source": "yahoo", "iv_pct": 25.0}, {"iv_first": out["iv_first"]}, NOW)
    assert back["iv_first"]["pct"] == 25.0 and "source" not in back["iv_first"]


def test_earnings_dates_are_kept_when_marketdata_has_none():
    prev = {"earnings_date": "2026-12-01", "earnings_time": "amc", "earnings_estimate": False}
    doc = {"expiry": "2026-12-02", "earnings_date": None}
    options.carry_earnings(doc, prev, NOW)
    assert doc["earnings_date"] == "2026-12-01" and doc["earnings_before_expiry"] is True and doc["days_to_earnings"] == 6
    old = {"expiry": "2026-12-02", "earnings_date": None}
    options.carry_earnings(old, {"earnings_date": "2026-11-20"}, NOW)
    assert old["earnings_date"] is None


def test_the_iv_score_says_when_todays_iv_is_from_marketdata():
    doc = {"iv_clean": {"iv30_pct": 25.0, "front_pct": 25.0}, "hv_pct": 20.0, "source": "marketdata",
           "as_of": "2026-11-25T20:00:00Z"}
    score = options.score_iv(doc, [0.24] * 30)
    assert any("MarketData" in n for n in score["notes"])
    assert not any("MarketData" in n for n in options.score_iv({**doc, "source": "yahoo"}, [0.24] * 30)["notes"])


def test_option_lag_pairs_only_yahoo_readings():
    t0 = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)
    def row(minutes: float, source: str | None) -> dict:
        m = {"sides": {}} if source is None else {"sides": {}, "source": source}
        return {"ticker": "AAA", "as_of": t0 + timedelta(minutes=minutes), "direction": "up", "metrics": m}
    assert len(option_lag.pairs([row(0, None), row(15, "yahoo")])) == 1
    assert option_lag.pairs([row(0, "yahoo"), row(15, "marketdata")]) == []
    assert option_lag.pairs([row(0, "marketdata"), row(15, "marketdata")]) == []


# ---------------------------------------------------------------- the token stays secret

def test_the_token_is_masked_and_never_logged(caplog):
    assert mask(f"bad {TOKEN} here", TOKEN) == "bad *** here"
    f = feed(MD(raise_exc=ConnectionError(f"proxy said {TOKEN}")))
    with caplog.at_level(logging.DEBUG):
        metrics(f)
        f2 = feed(MD({"AAPL": [401]}))
        metrics(f2)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "marketdata" in text and TOKEN not in text
    assert TOKEN not in json.dumps(f2.doc({"AAPL": "yahoo"}))


def test_http_fetch_sends_the_token_in_a_header_not_the_url(monkeypatch):
    seen = {}

    class Client:
        def __init__(self, headers=None, timeout=None):
            seen["headers"] = headers

        def get(self, url, params=None, timeout=None):
            seen["url"], seen["params"] = url, params

            class R:
                status_code, content, headers = 204, b"", {}
            return R()

    import httpx
    monkeypatch.setattr(httpx, "Client", Client)
    fetch = http_fetch(TOKEN)
    assert fetch("https://api.marketdata.app/v1/options/chain/AAPL/", {"mode": "cached"}, 5) == (204, {}, None)
    assert seen["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in seen["url"] and TOKEN not in json.dumps(seen["params"])
    http_fetch("")                                                # the free sample: no header at all
    assert "Authorization" not in seen["headers"]


def test_marketdata_chains_is_a_plain_chains_provider():
    get = marketdata_chains(MD(), TOKEN, now=NOW)
    res = get("AAPL", None)
    assert res["quote"]["regularMarketPrice"] == 355.58 and res["options"][0]["calls"]


def test_store_round_trip_of_the_feed_document(radar_store):
    assert radar_store.get_option_feed() is None
    radar_store.put_option_feed({"schema": 1, "left": 5})
    radar_store.put_extended({"x": 1})                            # other runtime fields leave it alone
    assert radar_store.get_option_feed() == {"schema": 1, "left": 5}
