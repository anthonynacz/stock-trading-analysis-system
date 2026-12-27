"""The earnings list of the News & earnings page: what is coming, what is out, and the first move after a report."""

from datetime import date
from types import SimpleNamespace

from services.earnings_calendar import report_reaction, split_reports

TODAY = date(2027, 1, 28)


def row(ticker, day, actual=None):
    return SimpleNamespace(ticker=ticker, earnings_date=day, actual_eps=actual)


def test_a_report_moves_from_coming_to_out_once_its_result_is_in():
    waiting, done = row("AAA", TODAY), row("BBB", TODAY, 1.2)
    up, out = split_reports([waiting, done], TODAY)
    assert (up, out) == ([waiting], [done])


def test_only_the_next_date_of_a_name_is_listed():
    first, second = row("AAA", date(2027, 2, 2)), row("AAA", date(2027, 2, 9))
    assert split_reports([first, second], TODAY)[0] == [first]


def test_a_past_date_without_a_result_shows_for_three_days_unless_it_moved():
    fresh, old, moved, new = (row("AAA", date(2027, 1, 26)), row("BBB", date(2027, 1, 20)), row("CCC", date(2027, 1, 27)),
                              row("CCC", date(2027, 2, 3)))
    up, out = split_reports([old, fresh, moved, new], TODAY)
    assert out == [fresh] and up == [new]


def test_out_is_newest_first():
    a, b = row("AAA", date(2027, 1, 20), 1.0), row("BBB", date(2027, 1, 27), 1.0)
    assert split_reports([a, b], TODAY)[1] == [b, a]


CLOSES = [(date(2027, 1, 25), 100.0), (date(2027, 1, 26), 110.0), (date(2027, 1, 27), 99.0)]


def test_reaction_reads_the_session_that_first_knew_the_report():
    assert report_reaction(CLOSES, date(2027, 1, 26), "BMO") == 10.0
    assert report_reaction(CLOSES, date(2027, 1, 26), "AMC") == -10.0


def test_reaction_is_unknown_rather_than_guessed():
    assert report_reaction(CLOSES, date(2027, 1, 26), None) is None
    assert report_reaction(CLOSES, date(2027, 1, 27), "AMC") is None      # the next session has not closed
    assert report_reaction(CLOSES, date(2027, 1, 25), "BMO") is None
    assert report_reaction([], date(2027, 1, 26), "BMO") is None
