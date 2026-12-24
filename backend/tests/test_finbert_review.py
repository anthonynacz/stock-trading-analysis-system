"""services/finbert_review.py: arithmetic on hand-made labels, then the whole report on the study's synthetic data."""
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from services import finbert_review as fr
from services import news_event_study as ne
from services import news_label_audit as au
from tests.test_news_label_audit import Audit, run, study  # noqa: F401 - study is a fixture

REPO = Path(__file__).resolve().parents[2]


def test_compare_by_hand():
    c = fr.compare([(1, 1), (1, 0), (-1, 1), (0, -1), (0, 0), (-1, -1)])
    assert c["agree"] == pytest.approx(3 / 6) and c["precision"] == pytest.approx(2 / 4)
    assert c["recall"] == pytest.approx(2 / 4) and c["opposite"] == 1 and c["always_neutral"] == pytest.approx(2 / 6)
    assert c["kappa"] == pytest.approx((0.5 - 12 / 36) / (1 - 12 / 36))
    assert fr.compare([])["agree"] is None


def test_side_and_separation():
    assert [fr.side(x) for x in (0.31, 0.3, 0, -0.3, -0.31)] == [1, 0, 0, 0, -1]
    assert fr.separation([(0.9, 1), (0.1, -1), (0.5, 0)]) == 1.0
    assert fr.separation([(0.1, 1), (0.9, -1)]) == 0.0 and fr.separation([(0.5, 1), (0.5, -1)]) == 0.5
    assert fr.separation([(0.5, 1)]) is None


def test_perfect_and_inverted_scores(tmp_path, study, capsys):  # noqa: F811
    store, _ = run(tmp_path, study, Audit())
    eng = create_engine(study[0])
    case = "UPDATE market_news SET sentiment_score = {} * CASE WHEN headline LIKE '%code:pos%' OR headline LIKE '%code:recap%' " \
           "THEN 0.9 WHEN headline LIKE '%code:neg%' THEN -0.9 ELSE 0 END"
    got = []
    for sign in (1, -1):
        with eng.begin() as c:
            c.execute(text(case.format(sign)))
        r = fr.review(eng, study[1], store)
        got.append(r)
        # the fake referee calls every negative story neutral and T00 a wrong link (left out)
        assert r["large"]["n"] == r["pairs"] and r["audit"]["all"]["finbert"]["n"] < 400
    assert got[0]["large"]["agree"] == 1.0 and got[1]["large"]["opposite"] == got[1]["large"]["news"]
    assert got[0]["audit"]["all"]["finbert"]["recall"] == 1.0
    assert fr.main(["--dir", str(tmp_path / "audit"), "--study-dir", str(study[1].root)], url=study[0]) == 0
    out = capsys.readouterr().out
    assert "VERDICT" in out and "code:" not in out
    eng.dispose()


def test_refuses_without_the_audit(tmp_path, study, capsys):  # noqa: F811
    assert fr.main(["--dir", str(tmp_path / "none"), "--study-dir", str(study[1].root)], url=study[0]) == 3
    assert "label audit has not run" in capsys.readouterr().out


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert sh.count("finbert-review") >= 4 and yml.count("finbert-review") >= 2
