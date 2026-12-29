"""services/ops_audit.py: the rules by hand, a small database with planted faults, and nothing private in the output."""
import logging
import re
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, insert

from db.models import AlertLog, MarketdataBudget, PipelineRunLog, RadarRuntime, RadarScanLog, Recommendation
from services import ops_audit as oa

REPO = Path(__file__).resolve().parents[2]
UTC = timezone.utc
NOW = datetime(2026, 12, 29, 23, 0, tzinfo=UTC)
DAYS = [date(2026, 12, 22), date(2026, 12, 23)]


@pytest.fixture(autouse=True)
def _logging_back():
    yield
    logging.disable(logging.NOTSET)


def et(d, h, m, s=0):
    return datetime.combine(d, time(h, m, s), tzinfo=oa.ET).astimezone(UTC)


def good_day(d):
    return [(p, "SUCCESS", et(d, t.hour, t.minute), et(d, t.hour, t.minute) + timedelta(seconds=60)) for p, t in oa.SLOTS]


def test_slots_are_the_ones_the_scheduler_runs():
    src = (REPO / "backend" / "services" / "scheduler.py").read_text()
    jobs = re.findall(r'run_pipeline_phase, "cron", args=\["(\w+)"\],\s+hour=(\d+), minute=(\d+), day_of_week=weekdays', src)
    assert sorted((p, time(int(h), int(m))) for p, h, m in jobs) == sorted(oa.SLOTS) and src.count('run_pipeline_phase, "cron"') == len(jobs)


def test_the_window_is_finished_trading_days_only():
    days = oa.sessions(NOW)
    assert len(days) == 20 and days[-1] == date(2026, 12, 28) and date(2026, 12, 25) not in days and days == sorted(days)


def test_jobs_late_failed_and_out_of_order():
    c, info = oa.job_checks([r for d in DAYS for r in good_day(d)], DAYS)
    assert c["J1"]["share"] == 1 and c["J2"]["ok"] == c["J3"]["ok"] == 2 and not info
    assert c["J1"]["verdict"] == "OK" and c["J2"]["verdict"] == "NOT ENOUGH DATA"
    rows = good_day(DAYS[0])
    i = {(p, t): k for k, (p, t) in enumerate(oa.SLOTS)}
    rows[i[("options", time(9, 35))]] = ("options", "SUCCESS", et(DAYS[0], 9, 35), et(DAYS[0], 10, 1))     # still running at 10:00
    rows[i[("recommendations", time(10, 0))]] = ("recommendations", "SUCCESS", et(DAYS[0], 10, 0), et(DAYS[0], 10, 25))
    rows[i[("industries", time(10, 45))]] = ("industries", "FAILED", et(DAYS[0], 10, 45), et(DAYS[0], 10, 46))
    rows[i[("ratings", time(14, 0))]] = ("ratings", "SUCCESS", et(DAYS[0], 14, 5), et(DAYS[0], 14, 6))     # five minutes late
    c, info = oa.job_checks(rows, DAYS[:1])
    assert c["J1"]["n"] - c["J1"]["ok"] == 2 and c["J2"]["ok"] == 0 and c["J3"]["ok"] == 0
    assert info == {"industries 10:45 ended failed": 1, "ratings 14:00 did not start on time": 1}


def test_radar_scans_missing_late_and_half_days():
    half = date(2026, 12, 24)
    ticks = [et(half, 9, 40) + timedelta(minutes=5 * k) for k in range(41)]      # 09:40 .. 13:00
    rows = [(t, "ok", t + timedelta(seconds=70)) for t in ticks]
    c, lags, info = oa.radar_checks(rows, [half])
    assert c["R1"]["n"] == 41 and c["R1"]["share"] == c["R2"]["share"] == 1 and max(lags) == 70 and not info
    rows[0] = (ticks[0], "error", ticks[0] + timedelta(seconds=70))
    rows[1] = (ticks[1], "ok", ticks[1] + timedelta(seconds=400))
    c, _, info = oa.radar_checks(rows, [half])
    assert c["R1"]["ok"] == 40 and c["R2"]["ok"] == 39 and info["days with a missed radar scan"] == 1


def test_a_slow_or_failing_page_counts_against_it():
    assert oa.page_checks(lambda p: (200, .1, 10))[0]["verdict"] == "OK"
    c, out = oa.page_checks(lambda p: (500, .1, 0) if p == "/radar" else (200, 3.0 if p == "/watchlist" else .1, 10))
    assert c["n"] - c["ok"] == 2 and c["verdict"] == "PROBLEM" and all("?" not in r[0] for r in out)


@pytest.fixture()
def db(tmp_path):
    url = f"sqlite:///{tmp_path}/o.db"
    e = create_engine(url)
    for m in (PipelineRunLog, RadarScanLog, AlertLog, MarketdataBudget, RadarRuntime, Recommendation):
        m.__table__.create(e)
    with e.begin() as c:
        for p, s, a, b in good_day(date(2026, 12, 28)):
            c.execute(insert(PipelineRunLog.__table__).values(phase=p, status=s, started_at=a, finished_at=b))
        c.execute(insert(PipelineRunLog.__table__).values(phase="news", status="FAILED", started_at=et(date(2026, 12, 28), 12, 0),
                                                          error_message="ConnectError: https://x/?apikey=SECRETKEY"))
        c.execute(insert(PipelineRunLog.__table__).values(phase="options", status="RUNNING", started_at=et(date(2026, 12, 28), 3, 0)))
        t = et(date(2026, 12, 28), 10, 0)
        c.execute(insert(RadarScanLog.__table__).values(id=1, tick=t, run_id="a", status="ok", written_at=t + timedelta(seconds=80)))
        for k, ch, ok in (("a", "discord", True), ("b", "email_log_stub", True), ("c", "discord", False)):
            c.execute(insert(AlertLog.__table__).values(user_id=1, alert_type="exit_watch", ticker="SECRETTICKER", key=k,
                                                        fired_at=NOW - timedelta(days=1), delivered=ok, delivery_channel=ch))
        for d in (date(2026, 12, 25), date(2026, 12, 28)):
            c.execute(insert(Recommendation.__table__).values(ticker="AAA", recommendation_date=d, action="HOLD", conviction_score=1, rationale="x"))
    yield url
    e.dispose()


def test_report_from_a_database_with_faults(db, capsys):
    before = Path(db.removeprefix("sqlite:///")).read_bytes()
    r = oa.run(db, lambda p: (200, .1, 2048), NOW)
    assert r["info"]["failed: news (ConnectError)"] == 1 and r["info"]["never finished: options"] == 1
    assert r["info"]["days with signals although the market was closed"] == 1
    assert r["checks"]["A1"] == {"n": 3, "ok": 1, "share": 1 / 3, "verdict": "NOT ENOUGH DATA"}
    assert r["info"]["alert exit_watch: log line only"] == 1 and r["info"]["alert exit_watch: Discord refused"] == 1
    out = "\n".join(oa.format_report(r))
    assert "SECRET" not in out and "apikey" not in out and "watchlist" in out
    assert Path(db.removeprefix("sqlite:///")).read_bytes() == before


def test_a_crash_prints_no_address(db, capsys, monkeypatch):
    monkeypatch.setattr(oa, "host", lambda: (_ for _ in ()).throw(ValueError("https://x/?apikey=SECRETKEY")))
    assert oa.main([], url=db, get=lambda p: (200, .1, 1)) == 1
    out = capsys.readouterr()
    assert "SECRETKEY" not in out.out + out.err and "ValueError" in out.err


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert sh.count("ops-audit") >= 5 and yml.count("ops-audit") >= 2
    block = sh.split('if [ "$want" = ops-audit ]; then', 1)[1].split("fi\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
