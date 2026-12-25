"""services/source_audit.py: the rules by hand, a small database with planted faults, and no key in the output."""
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, insert

from db.models import (AnalystRating, EarningsCalendar, IvDaily, OptionsSnapshot, QuantChainSnapshot, QuantDailyBar,
                       Recommendation)
from services import source_audit as sa

REPO = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 16)      # a Wednesday
UTC = timezone.utc


@pytest.fixture(autouse=True)
def _logging_back():
    yield
    logging.disable(logging.NOTSET)


def et(*a):
    return datetime(*a, tzinfo=sa.ET)


def test_firms_dates_and_sessions():
    assert sa.same_firm("RBC Capital", "RBC Capital Markets") and sa.same_firm("B of A Securities", "BofA")
    assert not sa.same_firm("Barclays", "Baird") and not sa.same_firm("", "")
    d = date(2027, 1, 28)
    assert sa.agreed_date([d, d + timedelta(days=1), None]) == d
    assert sa.agreed_date([d, d + timedelta(days=5), None]) is None
    assert sa.session_of(et(2026, 11, 17, 16, 0)) == "AMC" and sa.session_of(et(2026, 11, 17, 7, 0)) == "BMO"


def test_a_stale_earnings_date_wins_the_engine_pick():
    assert sa.engine_pick([TODAY - timedelta(days=4), TODAY + timedelta(days=9)], TODAY) == TODAY - timedelta(days=4)


def test_a_friday_rating_found_on_monday_is_seen():
    friday = datetime(2026, 12, 11, tzinfo=UTC)
    assert sa.seen_by_a_run(friday, et(2026, 12, 14, 6, 0))              # 48 hours used to look back to Saturday only
    assert sa.seen_by_a_run(friday, et(2026, 12, 11, 11, 0))             # found the same day: the 16:30 run sees it
    assert sa.seen_by_a_run(friday, et(2026, 12, 11, 17, 0))
    assert not sa.seen_by_a_run(datetime(2026, 12, 4, tzinfo=UTC), et(2026, 12, 14, 6, 0))      # found six sessions late


@pytest.fixture
def db(tmp_path):
    url = f"sqlite:///{tmp_path / 's.db'}"
    eng = create_engine(url)
    models = (AnalystRating, EarningsCalendar, IvDaily, OptionsSnapshot, QuantChainSnapshot, QuantDailyBar, Recommendation)
    for m in models:
        m.__table__.create(eng)
    d = TODAY - timedelta(days=1)
    rows = {
        Recommendation: [{"recommendation_date": d, "ticker": "AAA", "action": "BUY", "rationale": "x", "revision_number": 0,
                          "current_price": 100, "signals": [{"signal": "Insider Selling", "points": -5, "detail": ""}]},
                         {"recommendation_date": d, "ticker": "BBB", "action": "BUY", "rationale": "x", "revision_number": 0,
                          "current_price": 120, "signals": []}],
        QuantDailyBar: [{"ticker": t, "bar_date": d, "open": 100, "high": 102, "low": 98, "close": 101, "source": "fmp"} for t in ("AAA", "BBB")],
        EarningsCalendar: [
            {"ticker": "AAA", "earnings_date": date(2026, 10, 20), "actual_eps": 1, "earnings_time": "AMC"},
            {"ticker": "AAA", "earnings_date": date(2026, 10, 27), "actual_eps": None, "earnings_time": None},   # moved
            {"ticker": "AAA", "earnings_date": date(2027, 1, 20), "actual_eps": None, "earnings_time": None}],
        AnalystRating: [
            {"ticker": "AAA", "analyst_firm": "RBC Capital Markets", "rating_type": "TIER_CHANGE", "published_at": datetime(2026, 12, 8, tzinfo=UTC),
             "detected_at": datetime(2026, 12, 8, 16, tzinfo=UTC), "new_pt": None},
            {"ticker": "AAA", "analyst_firm": "", "rating_type": "INITIATION", "published_at": datetime(2026, 12, 9, 11, tzinfo=UTC),
             "detected_at": datetime(2026, 12, 9, 11, tzinfo=UTC), "new_pt": None}],
        IvDaily: [{"ticker": "AAA", "day": d, "iv30": 0.40, "source": "yahoo"}],
        OptionsSnapshot: [
            {"ticker": "AAA", "snapshot_time": et(2026, 12, 14, 16, 20).astimezone(UTC), "total_call_volume": 900, "total_put_volume": 100, "unusual_activity": False},
            {"ticker": "AAA", "snapshot_time": et(2026, 12, 15, 9, 36).astimezone(UTC), "total_call_volume": 905, "total_put_volume": 100, "unusual_activity": False}],
        QuantChainSnapshot: [{"ticker": "AAA", "snapshot_date": d, "expiry": d + timedelta(days=n), "dte": n, "n_contracts": 1, "atm_iv": 0.41,
                              "snapshot_at": datetime(2026, 12, 15, 20, 40, tzinfo=UTC), "contracts": {}} for n in (25, 35)],
    }
    with eng.begin() as c:
        for m, r in rows.items():
            c.execute(insert(m.__table__), r)
    eng.dispose()
    return url, tmp_path / "s.db"


def fetchers():
    def yahoo(t):
        if t == "BBB":
            raise RuntimeError("https://x/?apikey=SECRETKEY")
        return {"earnings": [(et(2027, 1, 28, 16, 0), False), (et(2026, 10, 20, 16, 0), True)],
                "grades": [(date(2026, 12, 8), "RBC Capital", "up"), (date(2026, 12, 1), "Baird", "down"), (date(2026, 12, 1), "Citi", "main")],
                "closes": {date(2026, 12, 15): 101.0}}
    return {"yahoo": yahoo, "finnhub": lambda t: {"next": date(2027, 1, 28)},
            "fmp": lambda t: {"next": date(2027, 1, 20), "insider": ["P-Purchase", "S-Sale", "S", "A-Award"]}}


def test_planted_faults_are_found(db):
    url, path = db
    before = path.read_bytes()
    r = sa.run(url, fetchers(), TODAY)
    assert path.read_bytes() == before
    got = {k: (c["ok"], c["n"]) for k, c in r["checks"].items()}
    assert got == {"E1": (0, 1), "E2": (1, 2), "E3": (1, 1), "R1": (1, 2), "R2": (0, 2), "R3": (1, 2), "R4": (1, 1),
                   "I1": (6, 6), "P1": (1, 2), "P2": (1, 1), "V1": (1, 1), "V2": (1, 2), "F1": (0, 1)}
    assert r["info"]["E1 wrong: too early"] == 1 and r["info"]["yahoo failed: RuntimeError"] == 1
    assert r["info"]["recommendations with 'Insider Selling'"] == 1
    assert all(c["verdict"] == "NOT ENOUGH DATA" for c in r["checks"].values())
    assert "SECRETKEY" not in "\n".join(sa.format_report(r))


def test_live_answers_are_read_in_the_providers_formats(monkeypatch):
    """Frames as Yahoo returned them on 2026-12-25; FMP and Finnhub as documented."""
    pd = pytest.importorskip("pandas")
    yf = pytest.importorskip("yfinance")
    from utils.data_sources import DataSourceClient

    class Ticker:
        def __init__(self, t):
            pass

        def get_earnings_dates(self, limit):
            return pd.DataFrame({"EPS Estimate": [2.87, 2.48], "Reported EPS": [float("nan"), 2.68], "Surprise(%)": [None, 8.28]},
                                index=pd.DatetimeIndex(["2027-02-24 16:00", "2026-11-17 16:00"], tz="America/New_York"))
        upgrades_downgrades = pd.DataFrame({"Firm": ["Melius Research"], "ToGrade": ["Hold"], "FromGrade": ["Buy"], "Action": ["down"]},
                                           index=pd.DatetimeIndex(["2026-11-12 18:17:25"], name="GradeDate"))

        def history(self, period, auto_adjust):
            return pd.DataFrame({"Close": [345.67]}, index=pd.DatetimeIndex(["2026-12-24"], tz="America/New_York"))
    ahead = (datetime.now(sa.ET) + timedelta(days=30)).date().isoformat()
    recent = (datetime.now(sa.ET) - timedelta(days=5)).date().isoformat()
    monkeypatch.setattr(yf, "Ticker", Ticker)
    monkeypatch.setattr(sa._time, "sleep", lambda s: None)
    monkeypatch.setattr(DataSourceClient, "_finnhub_get", lambda self, p, params: {"earningsCalendar": [{"date": ahead, "hour": "amc"}]})
    monkeypatch.setattr(DataSourceClient, "_fmp_get", lambda self, p, params=None: (
        [{"date": ahead}, {"date": "2020-01-01"}] if "earning" in p else
        [{"transactionType": "P-Purchase", "transactionDate": recent}, {"transactionType": "S-Sale", "transactionDate": "2020-01-01"}]))
    f = sa.live_fetchers()
    y = f["yahoo"]("NVDA")
    assert [d for _, d in y["earnings"]] == [False, True] and sa.session_of(y["earnings"][1][0]) == "AMC"
    assert y["grades"] == [(date(2026, 11, 12), "Melius Research", "down")] and y["closes"] == {date(2026, 12, 24): 345.67}
    assert f["finnhub"]("NVDA")["next"].isoformat() == ahead
    assert f["fmp"]("NVDA") == {"next": date.fromisoformat(ahead), "insider": ["P-Purchase"]}


def test_verdicts_follow_the_bars():
    t = sa.Tally()
    for i in range(100):
        t.add("E1", i < 95)
        t.add("P2", i < 98)
    assert t.result("E1")["verdict"] == "OK" and t.result("P2")["verdict"] == "PROBLEM"
    assert set(sa.BARS) == set(sa.TEXT)


def test_a_crash_prints_no_address(db, capsys, monkeypatch):
    monkeypatch.setattr(sa, "ask", lambda *a: (_ for _ in ()).throw(ValueError("https://x/?apikey=SECRETKEY")))
    assert sa.main([], url=db[0], fetchers={}) == 1
    out = capsys.readouterr()
    assert "SECRETKEY" not in out.out + out.err


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert sh.count("source-audit") >= 4 and yml.count("source-audit") >= 2
    block = sh.split('if [ "$want" = source-audit ]; then', 1)[1].split("fi\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
