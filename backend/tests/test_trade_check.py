"""Trade check (services/trade_check.py): every rule that refuses a trade, and what it only warns about."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from services import scoreboard as sb
from services import trade_check as tc
from utils.labels import action_label

TODAY = date(2026, 12, 28)
RULES = sb.rules_of({"account_size": 10_000, "max_loss_pct": 2, "max_gap_pct": 5, "max_open": 3, "stop_below": 400})
CASH = {"now": 800.0, "free": 800.0, "stopped": False}


def check(**kw):
    base = dict(side="CALL", strike=100.0, expiry=date(2027, 1, 22), contracts=1, bid=1.45, ask=1.50, spot=100.0,
                rules=RULES, cash=CASH, open_options=0, held=0, earnings=None, earnings_first=False, iv=None,
                drop_pct=20, closes=[], today=TODAY, session_open=True)
    return tc.evaluate(**{**base, **kw})


def level(out, key):
    return next((c["level"] for c in out["checks"] if c["key"] == key), None)


def test_a_trade_inside_every_rule():
    out = check()
    assert out["verdict"] == "ok" and {c["level"] for c in out["checks"]} == {"ok"}
    n = out["numbers"]
    assert (n["cost"], n["max_loss"], n["round_trip"], n["gap_pct"]) == (150, 150, 5, 3.4)
    assert (n["break_even"], n["break_even_move_pct"], n["exit_price"], n["exit_loss"]) == (101.5, 1.5, 1.2, 30)


@pytest.mark.parametrize("key,kw", [
    ("gap", {"bid": 1.40}),                                                  # 6.9%
    ("size", {"contracts": 2}),                                              # $300 against $200
    ("cash", {"cash": {"now": 800.0, "free": 100.0, "stopped": False}}),
    ("stopped", {"cash": {"now": 400.0, "free": 400.0, "stopped": True}}),
    ("open", {"open_options": 3}),
    ("quote", {"bid": 0}),
    ("quote", {"bid": None, "ask": None}),
    ("quote", {"bid": 1.6}),                                                 # crossed
])
def test_each_rule_refuses_on_its_own(key, kw):
    out = check(**kw)
    assert out["verdict"] == "stop" and level(out, key) == "stop" and out["checks"][0]["key"] == key


@pytest.mark.parametrize("key,kw", [
    ("earnings", {"earnings": (date(2027, 1, 14), "AMC"), "earnings_first": True}),
    ("time", {"expiry": date(2027, 1, 4)}),
    ("iv", {"iv": {"score": 72, "label": "pricey"}}),
    ("closed", {"session_open": False}),
    ("held", {"held": 1}),
    ("size", {"rules": sb.rules_of({})}),
    ("cash", {"cash": None}),
    ("exit", {"rules": {**RULES, "max_gap_pct": 50.0}, "bid": 1.34}),
])
def test_facts_warn_but_do_not_refuse(key, kw):
    out = check(**kw)
    assert out["verdict"] == "warn" and level(out, key) == "warn"


def test_size_text_says_how_many_would_fit():
    text = lambda out: next(c["detail"] for c in out["checks"] if c["key"] == "size")
    assert text(check(contracts=2)).endswith("1 contract would fit.")
    assert text(check(bid=2.95, ask=3.0)).endswith("Even one contract is too big.")


def test_fees_are_part_of_the_cost_and_the_round_trip():
    n = check(rules={**RULES, "order_fee": 2.0, "value_fee_pct": 1.0})["numbers"]
    assert n["cost"] == 153.5 and n["fees"] == 6.95 and n["round_trip"] == pytest.approx(150 - 145 + 6.95)


def test_put_break_even_is_below_the_strike():
    n = check(side="PUT")["numbers"]
    assert n["break_even"] == 98.5 and n["break_even_move_pct"] == -1.5


def test_break_even_history_counts_past_stretches_and_needs_enough_of_them():
    closes = [100.0 * (1.01 if i % 2 else 1.0) for i in range(300)]
    assert tc.reach_share(closes, 1, 0.009, True) == {"share_pct": 50, "windows": 299, "sessions": 1}
    assert tc.reach_share(closes, 2, 0.009, True)["share_pct"] == 0
    assert tc.reach_share(closes[:200], 1, 0.0, True) is None
    assert tc.reach_share(closes, 0, 0.0, True) is None


def test_sessions_skip_weekends_and_holidays():
    assert tc.sessions_to(TODAY, date(2027, 1, 4)) == 4          # Tue Wed Thu, New Year off, Mon
    assert tc.sessions_to(TODAY, TODAY) == 0


def test_market_hours():
    assert tc.in_regular_session(datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc))
    assert not tc.in_regular_session(datetime(2026, 12, 27, 15, 0, tzinfo=timezone.utc))


def test_no_check_calls_a_trade_good_and_labels_are_not_orders():
    text = " ".join(c["title"] + c["detail"] for c in check()["checks"]).lower()
    assert not any(w in text for w in ("good trade", "recommend", "should buy"))
    assert [action_label(a) for a in ("STRONG_BUY", "HOLD", "SELL", None, "X_Y")] == [
        "Strongly positive", "Mixed", "Negative", "?", "X Y"]
