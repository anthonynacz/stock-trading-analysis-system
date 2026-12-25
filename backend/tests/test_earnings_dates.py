"""Moved earnings dates (services/earnings_calendar.py): the old date goes, everything uncertain stays."""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

from services.earnings_calendar import moved_row_ids, pick_relevant, report_before_expiry

T = date(2026, 12, 25)


def row(days, eps=None):
    return SimpleNamespace(earnings_date=T + timedelta(days=days), actual_eps=eps)


def test_only_a_replaced_date_without_a_result_is_removed():
    new = date(2027, 1, 28)
    stored = [
        (1, date(2027, 1, 21), False),     # the same report, moved
        (2, new, False),                   # still listed
        (3, date(2027, 1, 20), True),      # has a result: kept whatever the provider says
        (4, date(2027, 4, 29), False),     # the next quarter
        (5, date(2026, 10, 28), False),    # the quarter before
    ]
    assert moved_row_ids(stored, [new]) == [1]
    assert moved_row_ids(stored, []) == []


def test_window_skips_a_past_date_that_moved():
    moved, real = row(-3), row(5)
    assert pick_relevant([moved, real], T) is real
    reported = row(-3, eps=1.2)
    assert pick_relevant([reported, row(88)], T) is reported
    unreported = row(-1)                                              # the result is not in yet
    assert pick_relevant([unreported, row(90)], T) is unreported
    assert pick_relevant([], T) is None


def test_report_before_expiry():
    exp = date(2027, 1, 15)
    assert report_before_expiry(exp, date(2027, 1, 14), None)
    assert report_before_expiry(exp, exp, "BMO") and report_before_expiry(exp, exp, None)
    assert not report_before_expiry(exp, exp, "AMC") and not report_before_expiry(exp, date(2027, 1, 16), "BMO")
