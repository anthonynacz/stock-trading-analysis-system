"""Exit watch rules (services/exit_watch.py): when an alert fires, what it says, and what never sets one off."""
from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from radar import calendar_nyse as cal
from services import exit_watch as ew
from services.alerts import _format_alert
from services.preferences import _validate_alerts

NOW = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 28)
LIM = ew.limits({})


def pos(**kw):
    base = dict(id=7, user_id=1, ticker="NVDA", position_type="CALL", status="OPEN", quantity=2, entry_price=190.0,
                premium_paid=5.0, strike_price=190.0, expiry=date(2027, 1, 15), stop_loss=None, peak_price=None,
                peak_at=None)
    return SimpleNamespace(**{**base, **kw})


def keys(p, price, report=None, lim=LIM, today=TODAY):
    return [k.split(":")[0] for k, _ in ew.checks(p, price, "mid", lim, report, today)]


def test_defaults_are_the_owners_limits_and_settings_are_clamped():
    assert LIM == ew.Limits(True, 20, 3)
    v = _validate_alerts({"exit_watch": False, "exit_drop_pct": 400, "exit_days_left": -3})
    assert (v["exit_watch"], v["exit_drop_pct"], v["exit_days_left"]) == (False, 90, 0)
    assert ew.limits(v) == ew.Limits(False, 90, 0)


def test_loss_limit_from_the_premium_paid_not_the_stock_price():
    assert ew.exit_level(pos(), 20) == 4.0
    assert keys(pos(), 4.01) == [] and keys(pos(), 4.0) == ["exit_price"]


def test_the_limit_trails_the_best_price():
    p = pos(peak_price=10.0)
    assert ew.exit_level(p, 20) == 8.0
    assert keys(p, 8.5) == [] and keys(p, 7.9) == ["exit_price"]       # still +58% on the price paid


def test_without_a_premium_only_the_observed_best_price_counts():
    p = pos(premium_paid=None)
    assert ew.exit_level(p, 20) is None and keys(p, 4.0) == []         # 190 is the stock's price
    assert keys(pos(premium_paid=None, peak_price=6.0), 4.0) == ["exit_price"]


def test_saved_stop_counts_only_when_it_can_be_an_option_price():
    assert ew.exit_level(pos(stop_loss=4.5), 20) == 4.5
    assert ew.exit_level(pos(stop_loss=176.7), 20) == 4.0              # a stock stop copied into the form


def test_best_price_moves_only_on_a_tight_two_sided_quote():
    p = pos()
    assert not ew.update_peak(p, {"price": 9.0, "basis": "last"}, NOW)
    assert not ew.update_peak(p, {"price": 9.0, "basis": "mid", "bid": 7.0, "ask": 11.0}, NOW)
    assert ew.update_peak(p, {"price": 6.0, "basis": "mid", "bid": 5.9, "ask": 6.1}, NOW)
    assert not ew.update_peak(p, {"price": 5.5, "basis": "mid", "bid": 5.4, "ask": 5.6}, NOW)
    assert float(p.peak_price) == 6.0 and p.peak_at == NOW


def test_time_check_counts_calendar_days_and_repeats_daily():
    assert keys(pos(expiry=date(2027, 1, 1)), 5.0) == []
    got = ew.checks(pos(expiry=date(2026, 12, 31)), 5.0, "mid", LIM, None, TODAY)
    assert [k for k, _ in got] == ["exit_time:7:2026-12-28"]
    assert keys(pos(expiry=date(2026, 12, 27)), 5.0) == []             # already expired


@pytest.mark.parametrize("report,fires", [
    ((date(2027, 1, 14), "AMC"), True), ((date(2027, 1, 15), "BMO"), True), ((date(2027, 1, 15), "AMC"), False),
    ((date(2027, 1, 16), None), False), (None, False)])
def test_earnings_only_when_the_report_comes_before_the_expiry(report, fires):
    assert (keys(pos(), 5.0, report) == ["exit_earnings"]) is fires


def test_earnings_is_said_when_known_and_again_on_the_last_session():
    def stage(day, timing):
        return ew.checks(pos(), 5.0, "mid", LIM, (date(2027, 1, 11), timing), day)[0][0].rsplit(":", 1)[1]
    assert stage(date(2027, 1, 7), "BMO") == "known"
    assert stage(date(2027, 1, 8), "BMO") == "last"                    # Friday, for a report before Monday's open
    assert stage(date(2027, 1, 8), "AMC") == "known" and stage(date(2027, 1, 11), "AMC") == "last"


def test_messages_are_plain_and_complete():
    [(_, p)] = ew.checks(pos(), 3.9, "mid", LIM, None, TODAY)
    assert _format_alert("exit_watch", "NVDA", p) == (
        "🔔 **NVDA** $190 call, 15 Jan 2027: now $3.90, down 22% from what you paid ($5.00). Your limit is 20%.\n"
        "Result so far: -22% (-$220). Check the live price and decide whether to sell.")
    [(_, p)] = ew.checks(pos(peak_price=10), 7.5, "last", LIM, None, TODAY)
    text = ew.message("NVDA", p)
    assert "(last trade, may be out of date)" in text and "from its best price ($10.00)" in text and "+50% (+$500)" in text
    [(_, p)] = ew.checks(pos(premium_paid=None, peak_price=6), 4.0, "mid", LIM, None, TODAY)
    assert "Result so far" not in ew.message("NVDA", p)
    [(_, p)] = ew.checks(pos(stop_loss=4.5), 4.4, "mid", LIM, None, TODAY)
    assert "at or below your saved stop of $4.50" in ew.message("NVDA", p)


def at(d, h, m):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=cal.ET).timestamp()


def test_it_only_looks_during_the_session():
    day = date(2026, 12, 28)
    assert not ew.watching(at(day, 9, 33)) and ew.watching(at(day, 9, 38)) and not ew.watching(at(day, 16, 3))
    assert not ew.watching(at(date(2026, 12, 25), 11, 0))              # Christmas
    half = date(2026, 12, 24)
    assert ew.watching(at(half, 12, 58)) and not ew.watching(at(half, 13, 3))
