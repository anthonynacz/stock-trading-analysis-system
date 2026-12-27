"""The day of a trade recorded after the fact: noon New York time, never in the future, never closed before it opened."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from api.routes import _trade_time
from radar.calendar_nyse import ET
from services.scoreboard import et_date


def test_no_date_or_today_means_now():
    for day in (None, et_date(datetime.now(timezone.utc))):
        assert abs((datetime.now(timezone.utc) - _trade_time(day, "opening")).total_seconds()) < 5


def test_an_earlier_day_is_kept_as_that_new_york_day():
    day = et_date(datetime.now(timezone.utc)) - timedelta(days=9)
    at = _trade_time(day, "opening")
    assert et_date(at) == day and at.astimezone(ET).hour == 12


def test_future_days_and_closing_before_opening_are_refused():
    today = et_date(datetime.now(timezone.utc))
    with pytest.raises(HTTPException) as e:
        _trade_time(today + timedelta(days=1), "opening")
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        _trade_time(today - timedelta(days=5), "closing", datetime.now(timezone.utc) - timedelta(days=2))
    assert e.value.status_code == 400


def test_a_trade_closed_on_its_opening_day_does_not_close_before_it_opened():
    opened = datetime.now(timezone.utc) - timedelta(days=3)
    late = opened.astimezone(ET).replace(hour=15, minute=30)
    assert _trade_time(et_date(late), "closing", late) >= late
