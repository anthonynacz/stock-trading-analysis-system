"""services/score_review.py: hand-made cases for each statistic, then the whole report with and without a planted effect."""
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from services import score_review as sv
from services import signal_report as sr
from tests.test_signal_report import build_db, weekdays

REPO = Path(__file__).resolve().parents[2]


def test_every_engine_signal_has_a_family():
    src = (REPO / "backend/services/recommendation_engine.py").read_text()
    names = [n.replace("{tier}", "1") for n in re.findall(r'"signal": f?"([^"]+)"', src)]
    other = {n for n in names if sv.family(n) == "other"}
    assert len(names) > 50 and other == {"High Short Interest", "Stock Already Moved", "Stale Move Gate"}
    assert sv.family("Geopolitical: Trade War") == "geopolitical" and sv.family("Elevated Theta Decay") == "option_cost"
    assert sv.family("Outperforming Market") == "trend" and sv.family("Unusual Put Volume") == "options_flow"


def test_points_keep_repeated_signals_and_votes_are_capped():
    p = sv.points_by_family([{"signal": "T1 Upgrade", "points": 40}, {"signal": "T1 Upgrade", "points": 40},
                             {"signal": "Elevated Theta Decay", "points": -5}, {"signal": "Weak 5d Momentum", "points": -7.5}])
    assert p["analyst"] == 80 and sum(p.values()) == 67.5
    assert sv.one_vote(p) == pytest.approx(1 - 0.5)          # analyst capped at one vote, option cost left out


def _recs(d, ys, first=0):
    return [sr.Rec(first + i, d, f"T{i}", datetime(2026, 7, 1, tzinfo=timezone.utc), {}, ret={("open", 5): {"spy": y}})
            for i, y in enumerate(ys)]


def test_pairs_the_news_decides_or_reverses():
    recs = _recs(date(2026, 7, 1), [0.03, 0.01, 0.02])
    # without news: 0 and 1 tied, 2 on top; with news: 0 first (right twice over: beats 1 and 2)
    p = sv.pair_test(recs, {0: 10, 1: 10, 2: 15}, {0: 20, 1: 10, 2: 15}, 5)
    assert dict(p["n"]) == {"pairs": 3, "base_ties": 1, "full_ties": 0, "tie": 1, "swap": 1, "all": 2}
    assert list(p["share"]["all"].values()) == [1.0]
    p = sv.pair_test(recs, {0: 10, 1: 10, 2: 15}, {0: 10, 1: 20, 2: 15}, 5)
    assert list(p["share"]["all"].values()) == [0.0]


def test_partial_correlation_removes_the_shared_cause():
    rng, recs, x, z = np.random.default_rng(1), [], {}, {}
    for n, d in enumerate(weekdays(date(2026, 1, 5), 60)):
        c = rng.normal(size=40)
        new = _recs(d, (c + 0.3 * rng.normal(size=40)).tolist(), n * 40)
        for r, v in zip(new, c):
            z[r.id], x[r.id] = v, v + 0.3 * rng.normal()
        recs += new
    y = lambda r: r.ret[("open", 5)]["spy"]  # noqa: E731
    assert np.mean(list(sv.ic_series(recs, x, y).values())) > 0.8
    assert abs(np.mean(list(sv.ic_series(recs, x, y, lambda r: z[r.id]).values()))) < 0.1


def test_grade():
    m = {"dates": 60, "t": 2.5, "whole": 0.05, "first": 0.04, "second": 0.06}
    assert sv.grade(m) == "PASS" and sv.grade({**m, "t": 1.9}) == "FAIL" and sv.grade({**m, "second": -0.01}) == "FAIL"
    assert sv.grade({**m, "dates": 5}) == "NOT ENOUGH DATA"
    assert sv.grade({**m, "t": -3, "first": -0.1, "second": -0.1}, "HELPS", "NONE", "HURTS") == "HURTS"


def test_news_features_ignore_late_articles_and_compare_with_the_usual():
    t = datetime(2026, 8, 1, 20, tzinfo=timezone.utc)
    ts = sorted([(t - timedelta(hours=h)).timestamp() for h in (1, 5, 30)]
                + [(t - timedelta(hours=60 + 24 * i)).timestamp() for i in range(14)])
    a = sr.Articles(ts, list(ts), [0.5] * len(ts), [1.0] * len(ts), [""] * len(ts))
    a.detected[-1] = t.timestamp() + 60                      # published before the rec, seen after it
    f = sv.news_features(a, t)
    assert f["n"] == 2 and f["tone"] == 0.5 and f["unusual"] == pytest.approx(np.log(3 / 2)) and f["ratio"] == 2
    assert sv.news_features(None, t)["unusual"] == 0.0


def test_move_before_the_entry_is_measured_to_the_next_open():
    days = weekdays(date(2026, 7, 6), 5)
    rows = {"SPY": {d: (100.0, 100.0, 100.0) for d in days}, "T0": {d: (100.0, 100.0, 100.0) for d in days}}
    rows["T0"][days[3]] = (110.0, 90.0, 90.0)                # opens 10% up after the rec, closes down
    r = _recs(days[2], [0.0])[0]
    assert sv.Moves(sr.Bars(rows)).before(r) == pytest.approx(0.10)
    assert sv.Moves(sr.Bars(rows)).usual(r) is None          # not enough history for a usual move


def test_planted_news_effect_is_found_everywhere_it_should_be(tmp_path, capsys):
    url, today = build_db(tmp_path / "a.db", effect=0.05, n_tickers=20)
    before = (tmp_path / "a.db").read_bytes()
    r = sv.run(90, url, today)
    assert (tmp_path / "a.db").read_bytes() == before
    news = r["S2"]["news_tone"]
    assert news["own_verdict"] == "PASS" and news["adds_verdict"] == "HELPS"
    assert r["S3_verdict"] == "RIGHT" and r["S3"][5]["n"]["full_ties"] < r["S3"][5]["n"]["base_ties"]
    assert r["S2"]["trend"]["own_verdict"] == "NOT ENOUGH DATA"      # no such points in the synthetic data
    assert sv.main(["--days", "90"], url=url, today=today) == 0
    out = capsys.readouterr().out
    assert "S1 TOTAL SCORE" in out and "story" not in out and len(out.splitlines()) < 70


def test_no_effect_finds_nothing(tmp_path):
    url, today = build_db(tmp_path / "b.db", effect=0.0, n_tickers=20)
    r = sv.run(90, url, today)
    assert r["S2"]["news_tone"]["adds_verdict"] != "HELPS" and r["S3_verdict"] == "NO BETTER THAN A COIN"
    assert all(o["verdict"] != "ALREADY PRICED" for o in r["N2"].values())


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert sh.count("score-review") >= 4 and yml.count("score-review") >= 2
    block = sh.split('if [ "$want" = score-review ]; then', 1)[1].split("fi\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
