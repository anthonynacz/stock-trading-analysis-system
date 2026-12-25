"""MarketData.app for the on-demand option menus (utils/marketdata_options.py), Yahoo the fallback.

Fixtures are real AAPL responses (the tokenless sample, the 2026-12-02 session, fetched 2026-12-04), trimmed by
the request filters. No test touches the network: MarketData is a fake behind the fetch seam, Yahoo a lambda or a
fake yfinance. tests/conftest.py clears MARKETDATA_TOKEN and the process-wide feed around every test.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import MARKETDATA_ONDEMAND
from radar import calendar_nyse as cal
from radar.config import MARKETDATA as RADAR_MD
from utils import marketdata_options as mdo
from utils.data_sources import DataSourceClient
from utils.iv_measure import iv_from_chains

FX = Path(__file__).parent / "fixtures" / "marketdata"
TOKEN = "md-ondemand-secret-456"
OFF = datetime(2026, 12, 3, 8, 0, tzinfo=cal.ET).timestamp()       # pre-market: the 16:00 Dec 2 chain is accepted
IN_STALE = datetime(2026, 12, 3, 10, 30, tzinfo=cal.ET).timestamp()  # in session: an 18 h old chain is stale
IN_FRESH = datetime(2026, 12, 2, 15, 59, tzinfo=cal.ET).timestamp()  # in session, the chain says 16:00
RESET = int(datetime(2026, 12, 3, 9, 30, tzinfo=cal.ET).timestamp())
SPOT = 351.075
SPREAD = ["2026-12-04", "2026-12-07", "2026-12-09", "2026-12-11", "2026-12-24", "2027-01-22", "2027-03-19",
          "2027-06-17"]
YAHOO = {"ticker": "AAPL", "current_price": 350.0, "expirations": ["2026-12-04"],
         "chains": {"2026-12-04": {"calls": [{"strike": 350.0}], "puts": []}}}


def load(name: str) -> dict:
    return json.loads((FX / f"{name}.json").read_text())


def hdr(consumed: int, remaining: int = 80_000, limit: int = 100_000) -> dict:
    return {"x-api-ratelimit-consumed": str(consumed), "x-api-ratelimit-remaining": str(remaining),
            "x-api-ratelimit-limit": str(limit), "x-api-ratelimit-reset": str(RESET)}


class MD:
    """The fetch seam: AAPL fixtures; `cached` is the cached request's status, `status` a queue of statuses
    for the next requests (any endpoint); records every call."""

    def __init__(self, *, cached: int = 203, status: list | None = None, remaining: int = 80_000,
                 raise_exc: Exception | None = None):
        self.cached, self.status, self.remaining, self.raise_exc = cached, list(status or []), remaining, raise_exc
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, url: str, params: dict, timeout: float):
        self.calls.append((url, dict(params)))
        if self.raise_exc is not None:
            raise self.raise_exc
        st = self.status.pop(0) if self.status else None
        if st is not None and st not in (200, 203):
            return st, hdr(0, self.remaining), (None if st == 204 else {"s": "error", "errmsg": "x"})
        if "/quotes/" in url:
            sym = url.rstrip("/").rsplit("/", 1)[-1]
            body = {"AAPL261218C00350000": load("quote_aapl_call"),
                    "AAPL261218P00352500": load("quote_aapl_put")}.get(sym)
            if body is None:
                return 404, hdr(0, self.remaining), load("quote_error")
            return 203, hdr(1, self.remaining), body
        if "/expirations/" in url:
            return 203, hdr(1, self.remaining), load("expirations_aapl")
        if params.get("mode") == "cached":
            if self.cached != 203:
                return self.cached, hdr(0, self.remaining), None
            return 203, hdr(1, self.remaining), load("chain_aapl_all")
        exp = params["expiration"]
        name = f"chain_aapl_atm_{exp}" if "delta" not in params else f"chain_aapl_band_{exp}"
        if not (FX / f"{name}.json").exists():
            return 404, hdr(0, self.remaining), load("no_data")
        body = load(name)
        return 203, hdr(len(body["optionSymbol"]), self.remaining), body


class Store:
    def __init__(self, doc: dict | None = None):
        self.doc, self.saves = doc, 0

    def load(self):
        return self.doc

    def save(self, doc):
        self.doc, self.saves = json.loads(json.dumps(doc)), self.saves + 1


def feed(md: MD, now: float = OFF, store: Store | None = None, **p) -> mdo.OnDemandFeed:
    return mdo.OnDemandFeed(TOKEN, fetch=md, store=store or Store(), params={**MARKETDATA_ONDEMAND, **p},
                            clock=lambda: now)


def yahoo():
    return dict(YAHOO)


# ---------------------------------------------------------------- translation per mode (cached)

def test_cached_read_serves_every_mode_in_the_yahoo_shape_for_one_credit():
    md = MD()
    f = feed(md)
    spread = f.chain("AAPL", "spread", "options_lab", yahoo)
    assert len(md.calls) == 1
    url, params = md.calls[0]
    assert url.endswith("/options/chain/AAPL/")
    assert params == {"mode": "cached", "maxage": "5min", "expiration": "all"}
    assert spread["current_price"] == SPOT and spread["ticker"] == "AAPL"
    want = [e for e in mdo.spread_expirations(spread["expirations"], date(2026, 12, 3)) if e in spread["chains"]]
    assert list(spread["chains"]) == want and "2026-12-04" in want and "2027-06-17" in want
    c = spread["chains"]["2026-12-11"]["calls"][0]
    assert set(c) == {"strike", "bid", "ask", "lastPrice", "volume", "openInterest", "impliedVolatility"}
    assert all(isinstance(spread["chains"][e]["puts"], list) for e in want)
    tag = spread["quote_source"]
    assert tag["source"] == "marketdata" and tag["mode"] == "cached" and tag["credits"] == 1
    assert tag["delayed"] is True and tag["quote_age_s"] > 3600 and tag["as_of"] == "2026-12-02T21:00:00Z"
    # The other modes reuse the cached chain (60 s memo): no further request.
    iv30 = f.chain("AAPL", "iv30", "research", yahoo)
    default = f.chain("AAPL", "default", "research", yahoo)
    assert len(md.calls) == 1
    assert sorted(iv30["chains"]) == ["2026-12-11", "2026-12-31", "2027-01-08"]
    assert sorted(default["chains"]) == ["2026-12-04", "2026-12-07", "2026-12-09", "2026-12-11"]
    iv = iv_from_chains(iv30["chains"], iv30["current_price"], date(2026, 12, 3))
    assert iv["iv30"] and 0.1 < iv["iv30"] < 0.6
    assert f.day["credits_used"] == 1 and f.day["by_consumer"] == {"options_lab": 1}


def test_in_session_a_fresh_cached_chain_is_real_time():
    res = feed(MD(), now=IN_FRESH).chain("AAPL", "default", "strikes", yahoo)
    assert res["quote_source"]["delayed"] is False and res["quote_source"]["quote_age_s"] == 0


# ---------------------------------------------------------------- live read on a miss

def test_cache_miss_reads_only_the_modes_expiries_live_in_the_delta_band():
    md = MD(cached=204)
    f = feed(md)
    res = f.chain("AAPL", "spread", "options_lab", yahoo)
    urls = [(u.split("/v1/")[1], p) for u, p in md.calls]
    assert urls[0][1]["mode"] == "cached" and urls[1][0] == "options/expirations/AAPL/"
    live = urls[2:]
    assert [p["expiration"] for _, p in live] == SPREAD
    assert all(p["delta"] == ".05-.95" and p["strikeLimit"] == 60 for _, p in live)
    assert sorted(res["chains"]) == [e for e in SPREAD if e != "2027-01-22"]   # 404 no_data: left out
    contracts = sum(len(ch["calls"]) + len(ch["puts"]) for ch in res["chains"].values())
    assert contracts == 283
    assert res["quote_source"]["mode"] == "live" and res["quote_source"]["credits"] == 1 + 283
    assert f.day["credits_used"] == 284


def test_iv30_live_read_takes_the_at_the_money_strikes_only():
    md = MD(cached=204)
    res = feed(md).chain("AAPL", "iv30", "research", yahoo)
    live = [p for u, p in md.calls if "/chain/" in u and "mode" not in p]
    assert [p["expiration"] for p in live] == ["2026-12-11", "2026-12-31", "2027-01-08"]
    assert all(p == {"expiration": p["expiration"], "strikeLimit": 4} for p in live)
    assert res["quote_source"]["credits"] == 1 + 24
    assert iv_from_chains(res["chains"], res["current_price"], date(2026, 12, 3))["iv30"]


def test_watchlist_scan_never_reads_live():
    md = MD(cached=204)
    res = feed(md).chain("AAPL", "spread", "watchlist_strikes", yahoo)
    assert len(md.calls) == 1 and res["quote_source"]["source"] == "yahoo"
    assert res["quote_source"]["fallback_reason"] == "cache_miss" and res["chains"] == YAHOO["chains"]


# ---------------------------------------------------------------- fallbacks

@pytest.mark.parametrize("status,reason", [(500, "http_500"), (401, "unauthorized"), (402, "plan"),
                                           (403, "ip_blocked"), (429, "rate_limited")])
def test_http_failures_fall_back_to_yahoo_with_the_reason(status, reason):
    f = feed(MD(status=[status]))
    res = f.chain("AAPL", "spread", "options_lab", yahoo)
    assert res["current_price"] == 350.0 and res["quote_source"] == {
        "source": "yahoo", "delayed": True, "quote_age_s": None, "as_of": mdo._iso(OFF), "mode": None,
        "fallback": True, "fallback_reason": reason}
    assert f.day["fallbacks"] == {reason: 1} and f.last_error["reason"] == reason


def test_401_and_402_stop_until_the_reset_and_403_for_five_minutes():
    md = MD(status=[401])
    f = feed(md)
    f.chain("AAPL", "spread", "options_lab", yahoo)
    f._memo.clear()
    assert f.chain("AAPL", "spread", "options_lab", yahoo)["quote_source"]["fallback_reason"] == "unauthorized"
    assert len(md.calls) == 1                                  # no request while disabled
    now = [OFF]
    md2 = MD(status=[403])
    f2 = mdo.OnDemandFeed(TOKEN, fetch=md2, store=Store(), clock=lambda: now[0])
    f2.chain("AAPL", "spread", "options_lab", yahoo)
    assert f2.chain("AAPL", "spread", "options_lab", yahoo)["quote_source"]["fallback_reason"] == "ip_blocked"
    assert len(md2.calls) == 1
    now[0] = OFF + 301
    assert f2.chain("AAPL", "spread", "options_lab", yahoo)["quote_source"]["source"] == "marketdata"
    # A new credit day (after 09:30 ET; here the next morning, pre-market) lifts the 401 stop.
    later = mdo.OnDemandFeed(TOKEN, fetch=MD(), store=Store(f.usage()), clock=lambda: OFF + 86_400)
    assert later.chain("AAPL", "default", "strikes", yahoo)["quote_source"]["source"] == "marketdata"


def test_credits_429_marks_the_day_exhausted():
    md = MD(status=[429], remaining=0)
    f = feed(md)
    f.chain("AAPL", "spread", "options_lab", yahoo)
    assert f.exhausted is True
    assert f.chain("AAPL", "default", "strikes", yahoo)["quote_source"]["fallback_reason"] == "budget"
    assert len(md.calls) == 1


def test_network_error_stale_no_data_and_a_translation_bug_fall_back(monkeypatch, caplog):
    assert feed(MD(raise_exc=OSError("boom"))).chain("AAPL", "spread", "options_lab", yahoo)[
        "quote_source"]["fallback_reason"] == "network"
    assert feed(MD(), now=IN_STALE).chain("AAPL", "spread", "options_lab", yahoo)[
        "quote_source"]["fallback_reason"] == "stale"
    assert feed(MD(status=[404])).chain("AAPL", "spread", "options_lab", yahoo)[
        "quote_source"]["fallback_reason"] == "no_data"

    def bad(body):
        raise ValueError(f"cannot read with {TOKEN}")
    monkeypatch.setattr(mdo, "chains_by_date", bad)
    with caplog.at_level(logging.DEBUG):
        res = feed(MD()).chain("AAPL", "spread", "options_lab", yahoo)
    assert res["quote_source"]["fallback_reason"] == "error"
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "cannot read with ***" in text and TOKEN not in text          # the token is masked


def test_budget_stops_at_the_allowance_and_live_needs_room():
    st = {"schema": 1, "reset_at": "2026-12-03T14:30:00Z", "day": {"credits_used": 30_000}}
    md = MD()
    res = feed(md, store=Store(st)).chain("AAPL", "spread", "options_lab", yahoo)
    assert res["quote_source"]["fallback_reason"] == "budget" and md.calls == []
    st["day"]["credits_used"] = 29_500                         # 500 left: cached yes, live no
    md = MD(cached=204)
    res = feed(md, store=Store(st)).chain("AAPL", "spread", "options_lab", yahoo)
    assert res["quote_source"]["fallback_reason"] == "cache_miss+budget_live" and len(md.calls) == 1


def test_the_account_remaining_header_stops_the_backend_too():
    md = MD(remaining=2_500)
    f = feed(md)
    f.chain("AAPL", "spread", "options_lab", yahoo)            # served; the header says 2,500 left
    assert f.left() == 500
    f._memo.clear()
    md.remaining = 1_900
    f.chain("AAPL", "default", "strikes", yahoo)                # served (left 500 > 0), header now 1,900
    f._memo.clear()
    assert f.chain("AAPL", "iv30", "research", yahoo)["quote_source"]["fallback_reason"] == "budget"


def test_shared_daily_cap_arithmetic():
    account = 100_000
    assert RADAR_MD["daily_cap"] + MARKETDATA_ONDEMAND["daily_allowance"] <= account - 10_000
    assert RADAR_MD["live_floor"] < RADAR_MD["daily_cap"] and RADAR_MD["reserve"] < RADAR_MD["movers_floor"]
    # One live Options Lab read is at most 1 + 8 expiries x 60 strikes x 2 sides credits: it fits live_min_left.
    assert 1 + 8 * MARKETDATA_ONDEMAND["strike_limit"] * 2 <= MARKETDATA_ONDEMAND["live_min_left"]


def test_budget_state_round_trips_through_the_store_and_resets_daily():
    store = Store()
    f = feed(MD(), store=store)
    f.chain("AAPL", "spread", "options_lab", yahoo)
    assert store.saves == 1 and store.doc["day"]["credits_used"] == 1 and store.doc["remaining"] == 80_000
    again = feed(MD(), store=store)
    assert again.usage()["day"]["credits_used"] == 1           # same credit day: carried
    nxt = mdo.OnDemandFeed(TOKEN, fetch=MD(), store=store, clock=lambda: RESET + 1)
    assert nxt.usage()["day"]["credits_used"] == 0             # after 09:30 ET: a new day
    assert set(f.usage()) >= {"daily_allowance", "left", "remaining", "limit", "day", "last", "last_error",
                              "disabled", "exhausted", "blocked_until", "reset_at"}


# ---------------------------------------------------------------- opt-in only, no token = no-op

class _FakeYf:
    def __init__(self):
        frame = SimpleNamespace(iterrows=lambda: iter([(0, {"strike": 350.0, "bid": 1.0, "ask": 1.1,
                                                            "lastPrice": 1.05, "volume": 5, "openInterest": 9,
                                                            "impliedVolatility": 0.3})]))
        self.options = ("2026-12-04",)
        self.info = {"currentPrice": 350.0}
        self.option_chain = lambda exp: SimpleNamespace(calls=frame, puts=frame)


def test_a_default_call_never_touches_marketdata_even_with_a_token(monkeypatch):
    import utils.data_sources as ds
    monkeypatch.setenv("MARKETDATA_TOKEN", TOKEN)
    md = MD(raise_exc=AssertionError("MarketData called by a default call"))
    mdo.set_feed(mdo.OnDemandFeed(TOKEN, fetch=md, store=Store()), TOKEN)
    monkeypatch.setattr(ds.yf, "Ticker", lambda t: _FakeYf())
    client = DataSourceClient()
    for mode in ("default", "spread", "iv30"):
        res = client.get_options_chain("AAPL", mode=mode)
        assert "quote_source" not in res and res["current_price"] == 350.0
    assert md.calls == []
    tagged = DataSourceClient().get_options_chain("AAPL", mode="spread", source="marketdata", consumer="strikes")
    assert tagged["quote_source"]["fallback_reason"] == "network" and len(md.calls) == 1


def test_without_a_token_nothing_runs_and_nothing_is_logged(monkeypatch, caplog):
    import utils.data_sources as ds
    monkeypatch.setattr(ds.yf, "Ticker", lambda t: _FakeYf())

    def no_db():
        raise AssertionError("no token: the budget table must not be touched")
    monkeypatch.setattr(mdo, "_DbStore", no_db)
    with caplog.at_level(logging.DEBUG):
        res = DataSourceClient().get_options_chain("AAPL", mode="spread", source="marketdata", consumer="x")
        mark = DataSourceClient().get_option_contract_quote("AAPL", date(2026, 12, 18), "call", 350)
        assert mdo.usage() is None and mdo.get_feed() is None
    assert res["current_price"] == 350.0 and res["quote_source"]["source"] == "yahoo"
    assert res["quote_source"]["fallback"] is False and mark is None
    assert not [r for r in caplog.records if "marketdata" in (r.name + r.getMessage()).lower()]


# ---------------------------------------------------------------- OCC symbols and position marks

@pytest.mark.parametrize("args,want", [
    (("AAPL", date(2026, 12, 18), "call", 350), "AAPL261218C00350000"),       # monthly (3rd Friday)
    (("AAPL", date(2026, 12, 11), "put", 352.5), "AAPL261211P00352500"),      # weekly, half strike
    (("F", date(2027, 1, 15), "call", 12.5), "F270115C00012500"),
    (("SNDL", date(2027, 1, 15), "put", 0.5), "SNDL270115P00000500"),
    (("XYZ", date(2027, 1, 15), "call", 2.125), "XYZ270115C00002125"),
    (("BRK.B", date(2027, 1, 15), "call", 500), "BRKB270115C00500000"),
    (("BRK-B", date(2027, 1, 15), "put", 500), "BRKB270115P00500000"),
    (("AAPL", date(2026, 12, 18), "call", 33.3333), None),                    # adjusted-style strike
    (("TOOLONGX", date(2026, 12, 18), "call", 10), None),
    (("AAPL", date(2026, 12, 18), "calls", 10), None),
])
def test_occ_symbol(args, want):
    assert mdo.occ_symbol(*args) == want


def test_mark_rules_mid_then_last():
    q = {k: v[0] for k, v in load("quote_aapl_call").items() if k != "s"}
    mark, why = mdo.mark_from_quote(q, OFF)
    assert why is None and mark["basis"] == "mid" and mark["price"] == pytest.approx(7.575)
    assert mark["as_of"] == "2026-12-02T21:00:00Z" and mark["source"] == "marketdata"
    wide = {**q, "bid": 1.0, "ask": 2.0}                       # (2 - 1) / 1.5 = 67% > 40%
    assert mdo.mark_from_quote(wide, OFF)[0]["basis"] == "last"
    no_bid = {**q, "bid": 0}
    assert mdo.mark_from_quote(no_bid, OFF)[0] == {**mark, "bid": 0, "price": 7.74, "basis": "last"}
    assert mdo.mark_from_quote({**no_bid, "last": None}, OFF) == (None, "no_quote")
    assert mdo.mark_from_quote(q, IN_STALE) == (None, "stale")


def test_contract_quote_requests_the_occ_symbol_for_one_credit():
    md = MD()
    f = feed(md)
    mark, why = f.contract_quote("AAPL", date(2026, 12, 18), "put", 352.5, "positions")
    assert why is None and mark["basis"] == "mid" and mark["price"] == pytest.approx(6.9)
    assert md.calls[0][0].endswith("/options/quotes/AAPL261218P00352500/") and md.calls[0][1] == {}
    assert f.day["by_consumer"] == {"positions": 1}
    assert f.contract_quote("AAPL", date(2026, 12, 18), "call", 351, "positions") == (None, "no_data")
    assert f.contract_quote("AAPL", date(2026, 12, 18), "call", 33.3333, "positions") == (None, "symbol")
    assert len(md.calls) == 2


class _Client:
    """mark_option_positions' client: MarketData marks for `md` contracts, Yahoo chains for the rest."""

    def __init__(self, md: dict):
        self.md, self.calls = md, []

    def get_option_contract_quote(self, ticker, expiry, side, strike, *, consumer):
        self.calls.append(("md", ticker, consumer))
        return self.md.get((ticker, side, strike))

    def get_options_chain(self, ticker, *, mode="default"):
        self.calls.append(("yahoo", ticker, mode))
        return {"chains": {"2026-12-18": {"calls": [{"strike": 100.0, "lastPrice": 2.5}], "puts": []}}}

    def get_option_contract_price(self, *a):
        return None


def _pos(ticker, kind="CALL", strike=100):
    return SimpleNamespace(ticker=ticker, position_type=kind, status="OPEN", expiry=date(2026, 12, 18),
                           strike_price=Decimal(strike), current_price=None, price_source=None,
                           price_basis=None, price_as_of=None)


def test_positions_marks_marketdata_first_then_yahoo_and_tags_both():
    from services.pnl import mark_option_positions
    client = _Client({("AAA", "call", 100.0): {"price": 3.125, "basis": "mid", "as_of": "2026-12-03T15:00:00Z"}})
    a, b = _pos("AAA"), _pos("BBB")
    n = asyncio.run(mark_option_positions([a, b], client, use_marketdata=True, consumer="positions"))
    assert n == 2
    assert (a.current_price, a.price_source, a.price_basis) == (Decimal("3.12"), "marketdata", "mid")
    assert a.price_as_of == datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)
    assert (b.current_price, b.price_source, b.price_basis) == (Decimal("2.5"), "yahoo", "last")
    assert ("yahoo", "AAA", "spread") not in client.calls      # no Yahoo chain for a contract MarketData priced
    c = _pos("AAA")
    client2 = _Client({})
    asyncio.run(mark_option_positions([c], client2, use_marketdata=False, consumer="pnl_snapshot"))
    assert [x[0] for x in client2.calls] == ["yahoo"] and c.price_source == "yahoo"


# ---------------------------------------------------------------- scheduled paths stay on Yahoo

class _Spy:
    """A DataSourceClient stand-in that fails the test when anything but the suggested contracts' prices
    (consumer "engine_contracts", cache only) asks for MarketData."""

    def __init__(self):
        self.calls = []

    def get_options_chain(self, ticker, **kw):
        prices = kw.get("consumer") == "engine_contracts" and kw["mode"].startswith("dte:")
        assert prices or set(kw) <= {"mode"}, f"scheduled path asked for {kw}"
        self.calls.append((ticker, kw.get("mode", "default")))
        exp = (date.today() + timedelta(days=21)).isoformat()
        row = {"strike": 100.0, "bid": 1.0, "ask": 1.05, "lastPrice": 1.02, "volume": 900,
               "openInterest": 1000, "impliedVolatility": 0.3}
        return {"ticker": ticker, "current_price": 100.0, "chains": {exp: {"calls": [row], "puts": [row]}}}

    def get_option_contract_quote(self, *a, **k):
        raise AssertionError("scheduled path asked for a MarketData quote")

    def get_daily_closes(self, ticker, period):
        return [(i, 100.0 + i % 3) for i in range(80)]


class _Session:
    def add(self, x):
        self.added = x

    async def commit(self):
        pass

    async def refresh(self, x):
        pass

    async def rollback(self):
        pass


def test_pipeline_options_phase_and_scored_reads_stay_on_yahoo(monkeypatch):
    import services.options_analyzer as oa

    async def no_score(*a, **k):
        return None
    monkeypatch.setattr(oa, "score_for_ticker", no_score)
    spy = _Spy()
    analyzer = oa.OptionsAnalyzer(_Session(), spy)
    snaps = asyncio.run(analyzer.analyze_all(["AAA"]))            # the scheduler's options phase
    assert len(snaps) == 1
    asyncio.run(analyzer.get_chain_greeks_summary("AAA", 100.0))   # Greek signals
    asyncio.run(analyzer.select_optimal_contracts("AAA", "BULLISH", 40, 100.0))
    asyncio.run(analyzer.recommend_strikes_all("AAA"))             # no consumer: Yahoo
    # The contract prices alone come through the adapter (its cache only); nothing that is scored does.
    assert spy.calls == [("AAA", "default"), ("AAA", "default"), ("AAA", "dte:21-35"), ("AAA", "spread")]
    assert "engine_contracts" in MARKETDATA_ONDEMAND["cached_only"]


def test_the_1500_iv_capture_measures_from_yahoo():
    from services.iv_collector import measure
    spy = _Spy()
    measure(spy, "AAA", date.today())
    assert spy.calls == [("AAA", "iv30")]


def test_scheduled_callers_never_name_the_adapter():
    """Source-level guard next to the behaviour tests: the scheduled modules never opt in."""
    root = Path(__file__).resolve().parents[1]
    for rel in ("services/scheduler.py", "services/iv_collector.py", "services/intraday_news.py",
                "services/unusual_options.py", "quant/chains.py"):
        path = root / rel
        if path.exists():
            text = path.read_text()
            assert 'source="marketdata"' not in text and "chain_source=" not in text, rel
            assert "consumer=" not in text, rel
    routes = (root / "api/routes.py").read_text()
    rotation = routes[routes.index("async def _run_rotation_analysis_background"):
                      routes.index("@router.post(\"/watchlist/rotate-out/preview\"")]
    assert "engine.analyze_single(ticker)" in rotation and "chain_source" not in rotation


def test_options_lab_and_strikes_opt_in_and_carry_the_tag(monkeypatch):
    """The on-demand callers pass source="marketdata" with their consumer; the tag reaches their result."""
    import services.deep_options_analyzer as doa
    from services.options_analyzer import OptionsAnalyzer

    md = MD()
    mdo.set_feed(feed(md, now=OFF), TOKEN)
    monkeypatch.setenv("MARKETDATA_TOKEN", TOKEN)

    class Client:
        def __init__(self):
            self.kw = []

        def get_options_chain(self, ticker, **kw):
            self.kw.append(kw)
            assert kw.get("source") == "marketdata"
            return mdo.on_demand_chain(ticker, kw["mode"], kw["consumer"], lambda: dict(YAHOO))

        def get_daily_closes(self, ticker, period):
            return [(i, 350.0 * (1 + 0.01 * ((i % 5) - 2))) for i in range(80)]

    async def hist(session, tickers, before):
        return {t: [0.25] * 200 for t in tickers}
    monkeypatch.setattr(doa, "load_histories", hist)
    monkeypatch.setattr(doa, "date", SimpleNamespace(today=lambda: date(2026, 12, 3)))
    client = Client()
    report = asyncio.run(doa.DeepOptionsAnalyzer(None, client).analyze("AAPL", consumer="options_lab"))
    assert client.kw == [{"mode": "spread", "source": "marketdata", "consumer": "options_lab"}]
    assert report["quote_source"]["source"] == "marketdata" and report["stock_price"] == SPOT
    assert report["greeks_detail"]["expirations"] and report["positioning"]["max_pain_by_expiry"]
    assert any("MarketData" in n for n in report["iv_score"]["notes"])
    strikes = asyncio.run(OptionsAnalyzer(None, client).recommend_strikes_all("AAPL", consumer="strikes"))
    assert strikes["quote_source"]["source"] == "marketdata" and len(md.calls) == 1    # one cached credit for both
    assert client.kw[-1] == {"mode": "spread", "source": "marketdata", "consumer": "strikes"}


# ---------------------------------------------------------------- age against the receipt time (2026-12-05)

def test_the_chain_age_is_measured_when_the_answer_arrives_not_when_the_call_started():
    upd = int(datetime(2026, 12, 2, 14, 0, tzinfo=cal.ET).timestamp())     # in session
    t = [upd - 30.0]                                  # the call starts 30 s before the chain's stamp

    class Slow(MD):
        def __call__(self, url, params, timeout):
            t[0] += 700.0                             # ... and the answer arrives 670 s after it
            st, h, body = super().__call__(url, params, timeout)
            if isinstance(body, dict) and isinstance(body.get("updated"), list):
                body = {**body, "updated": [upd] * len(body["updated"])}
            return st, h, body
    f = mdo.OnDemandFeed(TOKEN, fetch=Slow(), store=Store(), clock=lambda: t[0])
    res = f.chain("AAPL", "spread", "options_lab", yahoo)
    # Against the call's start the age was max(0, -30) = 0 and the chain passed; at receipt it is 670 s: stale.
    assert res["quote_source"]["source"] == "yahoo" and res["quote_source"]["fallback_reason"] == "stale"
    t[0] = upd - 30.0
    f = mdo.OnDemandFeed(TOKEN, fetch=Slow(), store=Store(), clock=lambda: t[0], params={**MARKETDATA_ONDEMAND,
                                                                                        "max_age_s": 900})
    res = f.chain("AAPL", "spread", "options_lab", yahoo)
    qs = res["quote_source"]
    assert qs["source"] == "marketdata" and qs["quote_age_s"] == 670 and qs["delayed"] is True
    assert qs["read_at"] == mdo._iso(upd + 670) and qs["as_of"] == mdo._iso(upd)
