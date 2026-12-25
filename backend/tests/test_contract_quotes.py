"""Suggested contracts: every expiry in the window, priced on the real quote, and never replaced by a worse one."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from services.options_analyzer import OptionsAnalyzer, contract_price
from services.recommendation_engine import choose_contracts
from utils.data_sources import window_expirations
from utils.marketdata_options import select_expiries

T = date(2026, 12, 25)
WEEKLY = [(T + timedelta(days=d)).isoformat() for d in (0, 3, 7, 14, 21, 28, 35, 56)]


def test_window_reads_every_expiry_inside_else_the_next_one():
    assert window_expirations(WEEKLY, "dte:21-35", T) == [WEEKLY[4], WEEKLY[5], WEEKLY[6]]   # not the next four
    assert window_expirations(WEEKLY, "dte:36-40", T) == [WEEKLY[7]]
    assert window_expirations(WEEKLY, "dte:60-90", T) == [] and window_expirations(["x"], "dte:1-9", T) == []
    assert window_expirations(WEEKLY, "dte:15-20", T) == [WEEKLY[4]]
    assert select_expiries(WEEKLY, "dte:21-35", T) == window_expirations(WEEKLY, "dte:21-35", T)


def test_price_is_the_middle_of_the_quote_or_says_last():
    assert contract_price({"bid": 4.0, "ask": 4.4, "lastPrice": 9.0}) == (4.2, "mid")
    assert contract_price({"bid": 0, "ask": 0, "lastPrice": 3.0}) == (3.0, "last")
    assert contract_price({"bid": 5.0, "ask": 4.0, "lastPrice": 3.0}) == (3.0, "last")
    assert contract_price({"bid": float("nan"), "ask": None, "lastPrice": None}) == (0.0, None)


class Client:
    def __init__(self, rows, tag=None):
        self.rows, self.tag, self.calls = rows, tag, []

    def get_options_chain(self, ticker, **kw):
        self.calls.append(kw)
        exp = (date.today() + timedelta(days=28)).isoformat()
        return {"chains": {exp: {"calls": self.rows, "puts": []}}, "current_price": 100.0, "quote_source": self.tag}


def row(**kw):
    return {"strike": 100.0, "bid": 4.0, "ask": 4.2, "lastPrice": 7.0, "openInterest": 900, "impliedVolatility": .4, **kw}


def pick(client, **kw):
    return asyncio.run(OptionsAnalyzer(None, client).select_optimal_contracts("AAA", "BULLISH", 40, 100.0, **kw))


def test_the_picker_stores_the_quote_and_its_time():
    c = Client([row()], {"source": "marketdata", "as_of": "2026-12-24T17:59:00Z"})
    [got] = pick(c)
    assert c.calls == [{"mode": "dte:21-35", "source": "marketdata", "consumer": "engine_contracts"}]
    assert (float(got["premium_estimate"]), float(got["bid"]), float(got["ask"])) == (4.1, 4.0, 4.2)
    assert got["price_basis"] == "mid" and got["quote_source"] == "marketdata"
    assert got["quote_at"] == datetime(2026, 12, 24, 17, 59, tzinfo=timezone.utc)
    assert float(got["breakeven_price"]) == 104.1


def test_without_a_quote_the_last_trade_is_labelled_and_a_wide_spread_is_left_out():
    [got] = pick(Client([row(bid=0, ask=0)], {"source": "yahoo", "as_of": "2026-12-24T21:30:00Z"}))
    assert (got["price_basis"], got["bid"], got["ask"], got["quote_source"]) == ("last", None, None, "yahoo")
    assert pick(Client([row(bid=4.0, ask=5.0)])) == [] and pick(Client([row(openInterest=float("nan"))])) == []


@pytest.mark.parametrize("action,new,kept", [
    ("BUY", [{"price_basis": "last"}], True), ("BUY", [], True), ("STRONG_SELL", [{"price_basis": "last"}], False),
    ("HOLD", [], False), ("BUY", [{"price_basis": "mid"}], False)])
def test_a_later_run_without_quotes_keeps_the_days_quoted_contracts(action, new, kept):
    old = [{"contract_type": "CALL", "price_basis": "mid", "expiry": T + timedelta(days=28)}]
    assert choose_contracts(new, old, action, T) == (old if kept else new)


def test_old_contracts_without_a_quote_are_not_kept():
    old = [{"contract_type": "CALL", "price_basis": None, "expiry": T + timedelta(days=28)}]
    assert choose_contracts([], old, "BUY", T) == []
