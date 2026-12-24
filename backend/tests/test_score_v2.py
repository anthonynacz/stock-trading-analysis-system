"""services/score_v2.py: the rule by hand, no result before a look is due, and fixed samples at each look."""
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import create_engine

from db.models import IvDaily
from services import score_review as sv
from services import score_v2 as v2
from services import signal_report as sr
from tests.test_signal_report import build_db, weekdays

REPO = Path(__file__).resolve().parents[2]
UTC = timezone.utc


@pytest.mark.parametrize("flow, names, want", [
    (15, set(), 1), (37, set(), 1), (-7.5, set(), -0.5), (-30, {"High Short Interest"}, -2),
    (0, {"High Short Interest", "Stock Already Moved"}, -1), (10, {"RSI Oversold"}, 10 / 15)])
def test_direction_score(flow, names, want):
    assert v2.direction_score({**dict.fromkeys(sv.FAMILIES, 9.0), "options_flow": flow}, names) == pytest.approx(want)


def world(n_dates: int, effect: float, seed: int = 4, names: int = 30):
    """Recs whose flow points move the return and whose unusual news widens it, in proportion to `effect`."""
    rng = np.random.default_rng(seed)
    days = weekdays(date(2026, 11, 23), 25 + n_dates + 6)
    first = days.index(v2.START)
    tick = [f"N{i:02d}" for i in range(names)]
    rows = {t: {} for t in tick + ["SPY"]}
    recs, pts, iv = [], {}, {}
    arts = {t: sr.Articles() for t in tick}
    push = {t: np.zeros(len(days) + 6) for t in tick}
    for i, d in enumerate(days):
        gen = datetime.combine(d, time(21, 0), UTC)
        for t in tick:
            flow, n = float(rng.choice([-15, 0, 15])), int(rng.choice([0, 1, 6]))
            if first <= i < first + n_dates:
                rid = len(recs) + 1
                recs.append(sr.Rec(rid, d, t, gen, {}))
                pts[rid] = {**dict.fromkeys(sv.FAMILIES, 0.0), "options_flow": flow, "trend": float(rng.normal(0, 20))}
                iv[(t, d)] = 0.4
                push[t][i + 1] += effect * flow / 15 + effect * n / 2 * rng.choice([-1, 1])
            for _ in range(n):
                ts = (gen - timedelta(hours=float(rng.uniform(1, 20)))).timestamp()
                for col, x in ((arts[t].ts, ts), (arts[t].detected, ts), (arts[t].sent, 0.0), (arts[t].rel, 1.0),
                               (arts[t].key, "")):
                    col.append(x)
    for t in rows:
        px = 100.0
        for i, d in enumerate(days):
            o = px
            px *= 1 + (0 if t == "SPY" else rng.normal(0, 0.01) + push[t][i])
            rows[t][d] = (o, px, px)
    for a in arts.values():
        a.sort()
    bars = sr.Bars(rows)
    sr.forward_returns(recs, bars, {})
    return recs, bars, pts, arts, iv


def test_nothing_is_shown_before_the_first_look():
    recs, bars, pts, arts, iv = world(40, 0.02)
    r = v2.judge(recs, bars, pts, arts, iv)
    text = "\n".join(v2.format_report(r))
    assert r["looks"] == [] and 38 <= r["matured"] <= 41 and "final" not in r
    assert "Next look at 60 dates" in text and "IC" not in text and "PASS" not in text


def test_planted_effects_pass_and_a_look_never_changes_afterwards():
    recs, bars, pts, arts, iv = world(125, 0.02)
    r = v2.judge(recs, bars, pts, arts, iv)
    assert [x["dates"] for x in r["looks"]] == [60, 120] and r["final"]["D"] == "PASS" and r["final"]["M1"] == "PASS"
    assert r["final"]["M2"] == "PASS"
    dates = v2.matured_dates(recs, bars)
    early = v2.judge([x for x in recs if x.date <= dates[69]], bars, pts, arts, iv)
    assert early["looks"][0]["measures"] == r["looks"][0]["measures"] and len(early["looks"]) == 1


def test_no_effect_fails():
    r = v2.judge(*world(125, 0.0))
    assert set(r["final"].values()) == {"FAIL"}
    assert "NOT YET" in "\n".join(v2.format_report(r))


def test_older_recommendations_never_count(tmp_path, capsys):
    url, today = build_db(tmp_path / "a.db", n_days=40, start=date(2026, 11, 30))   # 20 dates before START, 20 after
    eng = create_engine(url)
    IvDaily.__table__.create(eng)
    eng.dispose()
    before = (tmp_path / "a.db").read_bytes()
    r = v2.run(url, today + timedelta(days=30))
    assert r["recs"] == 20 * 12 and r["matured"] == 20 and r["looks"] == []
    assert v2.main([], url=url, today=today) == 0 and "40 to go" in capsys.readouterr().out
    assert (tmp_path / "a.db").read_bytes() == before


def test_run_reaches_a_look_through_the_database(tmp_path, monkeypatch):
    monkeypatch.setattr(v2, "LOOKS", ((20, 2.8), (120, 2.0)))
    url, today = build_db(tmp_path / "b.db", n_days=45, start=date(2026, 11, 30))
    eng = create_engine(url)
    IvDaily.__table__.create(eng)
    with eng.begin() as c:
        c.execute(IvDaily.__table__.insert(), [{"ticker": f"T{i:02d}", "day": d, "iv30": 0.3, "source": "yahoo"}
                                               for i in range(12) for d in weekdays(v2.START, 25)])
    eng.dispose()
    r = v2.run(url, today + timedelta(days=30))
    m = r["looks"][0]["measures"]
    assert r["looks"][0]["dates"] == 20 and m["M1"]["dates"] == 20 and m["M2"]["dates"] == 20
    assert r["final"]["D"] == "OPEN"


def test_the_doc_and_the_deploy_request_match_the_code():
    doc = (REPO / "docs" / "score-v2-test.md").read_text()
    assert str(v2.START) in doc and all(f"first {n}" in doc and f"t >= {b}" in doc for n, b in v2.LOOKS)
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert sh.count("score-v2-report") >= 4 and yml.count("score-v2-report") >= 2
