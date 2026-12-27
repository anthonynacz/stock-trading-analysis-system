"""Scoreboard (services/scoreboard.py): fees, the fund on the same days, option money, and when a verdict is allowed."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services import scoreboard as sb

TODAY = date(2026, 12, 28)
D0 = date(2026, 12, 1)
# 100, 101, 102 ... one step per calendar day
FUND = sb.FundPrices([D0 + timedelta(days=i) for i in range(28)], [100.0 + i for i in range(28)])
FREE = sb.rules_of({})
FEES = sb.rules_of({"order_fee": 2.0, "value_fee_pct": 0.1})
_ids = iter(range(1, 10_000))


def at(d: date, hour: int = 17) -> datetime:
    return datetime(d.year, d.month, d.day, hour, tzinfo=timezone.utc)


def pos(**kw):
    base = dict(id=next(_ids), ticker="NVDA", position_type="CALL", status="CLOSED", quantity=1, entry_price=190.0,
                premium_paid=5.0, current_price=None, close_price=6.0, opened_at=at(D0), closed_at=at(D0 + timedelta(days=10)))
    return SimpleNamespace(**{**base, **kw})


def test_fees_both_ways_and_the_fund_gets_the_same_money_on_the_same_days():
    t = sb.trade_result(pos(), FEES, FUND, TODAY)
    assert t["money"] == pytest.approx(502.5)                       # 500 + 2 + 0.1% of 500
    assert t["result"] == pytest.approx(600 - 2.6 - 502.5)
    assert t["fees"] == pytest.approx(5.1)
    assert t["fund"] == pytest.approx(502.5 * 0.10)                 # 100 -> 110


def test_worthless_expiry_has_no_selling_fee_and_loses_all_of_it():
    t = sb.trade_result(pos(close_price=0.0), FEES, FUND, TODAY)
    assert t["result"] == pytest.approx(-502.5) and t["fees"] == pytest.approx(2.5)


def test_an_option_without_its_premium_is_left_out_not_priced_from_the_stock():
    g = sb.group([pos(premium_paid=None), pos()], FREE, FUND, TODAY)
    assert g["incomplete"] == 1 and g["closed"]["trades"] == 1


def test_stock_and_open_trades():
    t = sb.trade_result(pos(position_type="STOCK", quantity=3, entry_price=10, close_price=12), FREE, FUND, TODAY)
    assert t["money"] == 30 and t["result"] == 6
    o = pos(status="OPEN", closed_at=None, close_price=None, current_price=4.0)
    t = sb.trade_result(o, FREE, FUND, TODAY)
    assert t["result"] == -100 and t["closed"] is None
    assert t["fund"] == pytest.approx(500 * 0.27)                   # to the newest close, not beyond it
    assert sb.trade_result(pos(status="OPEN", current_price=None), FREE, FUND, TODAY) is None


def test_the_day_is_new_yorks():
    assert sb.et_date(datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc)) == date(2026, 12, 1)
    assert sb.et_date(datetime(2026, 12, 2, 2, 0)) == date(2026, 12, 1)       # a naive database value is UTC


def test_fund_uses_dividend_prices_only_when_every_row_has_them():
    rows = [(D0, 100.0, 90.0), (D0 + timedelta(days=1), 100.0, 99.0)]
    assert sb.FundPrices.from_rows(rows).change(D0, TODAY) == pytest.approx(0.1)
    assert sb.FundPrices.from_rows([rows[0], (rows[1][0], 100.0, None)]).change(D0, TODAY) == 0
    assert sb.FundPrices.from_rows([]).change(D0, TODAY) is None


def test_missing_fund_prices_never_turn_into_a_zero_comparison():
    g = sb.group([pos()], FREE, sb.FundPrices([], []), TODAY)
    assert g["closed"]["fund"] is None and g["curve"] == [] and g["verdict"]["state"] == "too_few"


def test_no_verdict_before_thirty_trades_however_good():
    trades = [{"result": 100.0, "fund": 1.0} for _ in range(29)]
    assert sb.verdict(trades)["state"] == "too_few"


@pytest.mark.parametrize("shift,state", [(100, "ahead"), (-100, "behind"), (0, "not_clear")])
def test_verdict_needs_a_difference_larger_than_luck(shift, state):
    trades = [{"result": shift + (50 if i % 2 else -50), "fund": 0.0} for i in range(40)]
    v = sb.verdict(trades)
    assert v["state"] == state and v["low"] < v["average"] < v["high"]


def test_curve_adds_up_and_merges_one_day():
    a, b, c = pos(), pos(close_price=4.0), pos(closed_at=at(D0 + timedelta(days=12)))
    g = sb.group([c, a, b], FREE, FUND, TODAY)
    assert [r["date"] for r in g["curve"]] == ["2026-12-11", "2026-12-13"]
    assert g["curve"][-1]["you"] == g["closed"]["result"] == 100
    assert (g["wins"], g["average_win"], g["average_loss"], g["without_best"]) == (2, 100, -100, 0)


def test_option_money_moves_only_with_trades_closed_after_it_was_saved():
    saved = at(D0 + timedelta(days=11))
    rules = sb.merge_rules({}, {"option_money": 1000, "stop_below": 900}, saved)
    before, after = pos(), pos(close_price=3.0, closed_at=at(D0 + timedelta(days=12)))
    live = pos(status="OPEN", closed_at=None, close_price=None, current_price=9.0)
    c = sb.option_cash([before, after, live, pos(position_type="STOCK")], rules)
    assert (c["now"], c["in_open_trades"], c["free"], c["stopped"]) == (800, 500, 300, True)
    assert sb.option_cash([live], FREE) is None


def test_rules_are_clamped_and_unknown_keys_dropped():
    now = at(TODAY)
    r = sb.merge_rules({}, {"account_size": "5000", "max_loss_pct": 900, "max_open": 2.7, "max_gap_pct": "x",
                            "order_fee": -4, "option_money": 700, "option_money_at": "1999-01-01", "hack": 1}, now)
    assert (r["account_size"], r["max_loss_pct"], r["max_open"], r["max_gap_pct"], r["order_fee"]) == (5000, 100, 2, 5.0, 0)
    assert r["option_money_at"] == now.isoformat() and "hack" not in r
    later = now + timedelta(days=3)
    assert sb.merge_rules(r, {"option_money": 700, "max_open": 4}, later)["option_money_at"] == now.isoformat()
    assert sb.merge_rules(r, {"option_money": None}, later)["option_money_at"] is None
    assert sb.merge_rules(r, {"order_fee": float("nan")}, later)["order_fee"] == 0
    assert sb.merge_rules(None, "nonsense", now) == sb.DEFAULT_RULES
