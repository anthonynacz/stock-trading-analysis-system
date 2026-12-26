"""services/earnings_data_check.py: vendor formats, planted faults, and nothing secret printed."""
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import httpx
from sqlalchemy import create_engine

from db.models import QuantDailyBar
from services import earnings_data_check as e

REPO = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 26)


def quarters(first=date(2018, 1, 30), n=35):
    out = [first + timedelta(days=91 * i) for i in range(n)]
    return [d - timedelta(days=max(d.weekday() - 4, 0)) for d in out]              # never a weekend


def fmp_rows(days, **kw):
    return [{"date": d.isoformat(), "epsEstimated": 1.0, "eps": 1.1, "time": "amc", "updatedFromDate": (d + timedelta(days=5)).isoformat(),
             **kw} for d in days]


def sessions(days):
    first = date(2017, 12, 15)
    rest = [d for i in range(3300) if (d := first + timedelta(days=i)).weekday() < 5]
    hot = {next(x for x in rest if x > d) for d in days}                              # after the close: the next session is busy
    return [(d, 5.0 if d in hot else 1.0) for d in rest]


def test_fmp_format():
    rows = e.parse_reports([{"date": "2026-01-29", "epsEstimated": "2.5", "eps": None, "time": "--"}, {"date": None}, {"x": 1},
                            {"date": "2025-10-30", "epsEstimated": 1, "eps": 2, "time": "BMO", "updatedFromDate": "2025-11-02"}])
    assert [r["d"] for r in rows] == [date(2025, 10, 30), date(2026, 1, 29)]
    assert rows[0] == {"d": date(2025, 10, 30), "est": 1.0, "eps": 2.0, "when": "bmo", "updated": date(2025, 11, 2)}
    assert rows[1]["est"] == 2.5 and rows[1]["eps"] is None and rows[1]["when"] is None and rows[1]["updated"] is None
    assert e.parse_reports({"Error Message": "x"}) == [] and e.parse_reports(None) == []


def test_busiest_session():
    d = date(2024, 5, 1)
    assert e.busiest_is_report(d, sessions([d])) is True
    assert e.busiest_is_report(d + timedelta(days=2), sessions([d])) is False         # the vendor's date is two sessions late
    assert e.busiest_is_report(date(2030, 1, 1), sessions([d])) is None and e.busiest_is_report(d, []) is None


def test_good_data_passes_and_planted_faults_fail():
    q = quarters()
    bars = {t: sessions(q) for t in ("A", "B")}
    good = e.parse_reports(fmp_rows(q))
    yahoo = {t: [(d, 1.0, 1.1, "AMC") for d in q] for t in ("A", "B")}
    gone = {t: {"days": [last - timedelta(days=i) for i in range(300)],
                "reports": e.parse_reports(fmp_rows([last - timedelta(days=30 + 91 * i) for i in range(8)]))} for t, last in e.GONE.items()}
    T, lags = e.check({"A": good, "B": good}, yahoo, bars, gone, TODAY)
    share = {k: T.ok[k] / T.n[k] for k in e.BARS}
    assert e.expected_reports(TODAY) == 35 and T.n["H1"] == 70 and all(share[k] >= bar for k, bar in e.BARS.items()), share
    assert set(lags) == {5}
    bad = e.parse_reports(fmp_rows([d + timedelta(days=4) for d in q[::2]], eps=0.9, time=None))
    half = {t: {"days": g["days"][60:], "reports": g["reports"][:3]} for t, g in gone.items()}   # both stop too early
    T, _ = e.check({"A": bad, "B": bad}, yahoo, bars, half, TODAY)
    share = {k: T.ok[k] / T.n[k] for k in e.BARS}
    assert share.pop("H2") == 1 and all(v < e.BARS[k] for k, v in share.items()), share


def test_report_and_errors_print_no_key(tmp_path, capsys, monkeypatch):
    url = f"sqlite:///{tmp_path / 'e.db'}"
    eng = create_engine(url)
    QuantDailyBar.__table__.create(eng)
    with eng.begin() as c:
        c.execute(QuantDailyBar.__table__.insert(), [{"ticker": "AAPL", "bar_date": date(2018, 1, 2), "open": 1, "high": 1,
                                                     "low": 1, "close": 1, "volume": 5, "source": "fmp"}])
    from utils import data_sources as ds

    def refuse(self, path, params=None):
        req = httpx.Request("GET", f"https://x{path}?apikey=SECRETKEY")
        raise httpx.HTTPStatusError(f"402 for {req.url}", request=req, response=httpx.Response(402, request=req))
    monkeypatch.setattr(ds.DataSourceClient, "_fmp_get", refuse)
    monkeypatch.setattr(e._time, "sleep", lambda s: None)
    import yfinance as yf
    monkeypatch.setattr(yf, "Ticker", lambda t: (_ for _ in ()).throw(ValueError("SECRETKEY")))
    assert e.main([], url=url, today=TODAY) == 0
    out = capsys.readouterr()
    assert "SECRETKEY" not in out.out + out.err
    assert "FMP report history: HTTP 402: 40" in out.out and "H1 past reports FMP has: 0.0% of 0" in out.out
    assert "G1" in out.out and "since early 2018: 1" in out.out and "gave up after 6" in out.out

    def crash(info: Counter):
        raise ValueError("SECRETKEY")
    assert e.main([], url=url, ask=crash) == 1
    out = capsys.readouterr()
    assert "SECRETKEY" not in out.out + out.err


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    w = "earnings-data-check"
    assert w in re.search(r"options: \[(.*)\]", yml)[1].split(", ") and w in (REPO / "docs" / "deploy.md").read_text()
    assert f"| {w} |" in sh and f"|{w}|" in sh and f", {w}, " in sh
    block = sh.split(f'if [ "$want" = {w} ]; then', 1)[1].split("exit 0\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
