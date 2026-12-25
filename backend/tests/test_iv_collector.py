"""The daily IV capture runs only while the regular session is open (live two-sided quotes)."""
from __future__ import annotations

import asyncio
from datetime import date, datetime

from radar import calendar_nyse as cal
from services import iv_collector as ivc
from services import run_log
from services.iv_collector import capture_skip_reason


def _et(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=cal.ET)


def test_regular_session_afternoon_captures() -> None:
    assert capture_skip_reason(_et("2026-11-25T15:00")) is None


def test_holiday_and_weekend_skip() -> None:
    assert capture_skip_reason(_et("2026-11-26T15:00")) == "not a trading day"    # Thanksgiving
    assert capture_skip_reason(_et("2026-11-28T15:00")) == "not a trading day"    # Saturday


def test_early_close_day_skips_the_afternoon_capture() -> None:
    assert capture_skip_reason(_et("2026-11-27T12:30")) is None                   # still open
    assert capture_skip_reason(_et("2026-11-27T15:00")) == "regular session closed"


def test_capture_stops_at_the_close() -> None:
    assert capture_skip_reason(_et("2026-11-25T15:59")) is None
    assert capture_skip_reason(_et("2026-11-25T16:00")) == "regular session closed"


class _Session:
    async def commit(self): ...
    async def rollback(self): ...
    async def close(self): ...


def _capture(monkeypatch, answers, skip=lambda now: None):
    """run_iv_capture over fake readings: answers[ticker] = what each try returns."""
    stored, waits, runs = [], [], []

    def measure(client, ticker, today):
        got = answers[ticker].pop(0)
        if isinstance(got, Exception):
            raise got
        return {"ticker": ticker} if got else None

    async def upsert(session, row):
        stored.append(row["ticker"])

    async def start(**kw):
        return 1

    async def finish(run_id, **kw):
        runs.append(kw["status"])

    async def sleep(s):
        waits.append(s)
    monkeypatch.setattr(ivc, "measure", measure)
    monkeypatch.setattr(ivc, "upsert_reading", upsert)
    monkeypatch.setattr(ivc, "async_session", _Session)
    monkeypatch.setattr(ivc, "DataSourceClient", object)
    monkeypatch.setattr(ivc, "capture_skip_reason", skip)
    monkeypatch.setattr(ivc.asyncio, "sleep", sleep)
    monkeypatch.setattr(run_log, "record_run_start", start)
    monkeypatch.setattr(run_log, "record_run_finish", finish)
    return asyncio.run(ivc.run_iv_capture(list(answers))), stored, waits, runs


def test_names_without_a_reading_get_a_second_try(monkeypatch) -> None:
    s, stored, waits, runs = _capture(monkeypatch, {"A": [1], "B": [0, 1], "C": [ValueError(), 0], "D": [0, ValueError()]})
    assert stored == ["A", "B"] and waits == [ivc.RETRY_WAIT] and ivc.RETRY_WAIT > ivc.TTL_OPTIONS_CHAIN
    assert (s["stored"], s["second_try"], s["no_reading"], s["errors"], s["missing"]) == (2, 1, 1, 1, ["C", "D"])
    s, stored, waits, _ = _capture(monkeypatch, {"A": [1]})
    assert waits == [] and s["missing"] == []


def test_the_close_ends_both_tries(monkeypatch) -> None:
    calls = iter([None, None, None, "regular session closed", "regular session closed"])
    s, stored, _, _ = _capture(monkeypatch, {"A": [1], "B": [0], "C": [1]}, lambda now: next(calls))
    assert stored == ["A"] and s["after_close"] == 2 and s["missing"] == ["B", "C"]


def test_half_days_are_captured_at_noon_and_other_days_are_not(monkeypatch) -> None:
    async def capture():
        return {"stored": 1}
    monkeypatch.setattr(ivc, "run_iv_capture", capture)
    for day, want in ((date(2026, 11, 27), {"stored": 1}), (date(2026, 11, 25), {"skipped": "not an early-close day"})):
        monkeypatch.setattr(ivc, "et_today", lambda d=day: d)
        assert asyncio.run(ivc.run_iv_capture_early_close()) == want
