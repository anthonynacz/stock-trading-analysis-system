"""services/news_link_retest.py: wrong links are planted next to real ones on the signal report's synthetic database."""
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import create_engine, insert, select

from db.models import MarketNews, NewsTickerRelevance, Recommendation
from services import news_link_retest as rt
from services import signal_report as sr
from tests.test_signal_report import build_db

REPO = Path(__file__).resolve().parents[2]


def pollute(url: str, per_rec: int = 25) -> int:
    """Link unrelated articles with random sentiment to every rec's ticker, as "goes on" was linked to ON."""
    eng, rng, nid, news, rel = create_engine(url), np.random.default_rng(9), 10 ** 6, [], []
    with eng.begin() as c:
        for t, created in c.execute(select(Recommendation.ticker, Recommendation.created_at)).all():
            for _ in range(per_rec):
                nid += 1
                pub = created - timedelta(hours=float(rng.uniform(0.5, 20)))
                news.append({"id": nid, "headline": "The market goes on", "summary": "nothing about any stock", "ticker": None,
                             "sentiment_score": float(rng.uniform(-1, 1)), "published_at": pub, "detected_at": pub})
                rel.append({"news_id": nid, "ticker": t, "relevance_score": 1.0, "relevance_source": "HEADLINE"})
        c.execute(insert(MarketNews.__table__), news)
        c.execute(insert(NewsTickerRelevance.__table__), rel)
    eng.dispose()
    return len(news)


def test_corrected_links_recover_a_signal_the_wrong_links_hid(tmp_path):
    url, today = build_db(tmp_path / "a.db", effect=0.03, n_tickers=20)
    clean, _ = rt.run(90, url, today)
    bad = pollute(url)
    ev, n = rt.run(90, url, today)
    assert n["stored"] - n["corrected"] == bad and n["corrected"] == n["named"]
    s, c = (ev["sets"][x]["ic"][("whole", 1)]["ic"] for x in ("stored", "corrected"))
    assert c > s + 0.05 and c == pytest.approx(clean["sets"]["stored"]["ic"][("whole", 1)]["ic"])
    assert ev["sets"]["corrected"]["vs"][1][1] > 2 and ev["changed"]["gained"] > 0
    assert ev["verdict"]["A"] == "PASS" and ev["verdict"]["final"] == "SUPPORTED"
    text = "\n".join(rt.format_report(ev, n))
    assert "SUPPORTED" in text and "goes on" not in text and "story" not in text


def test_no_effect_is_not_supported(tmp_path):
    url, today = build_db(tmp_path / "b.db", effect=0.0, n_tickers=20)
    ev, _ = rt.run(90, url, today)
    assert ev["verdict"]["final"] == "NOT SUPPORTED"


@pytest.mark.parametrize("searched, headline, want", [
    ("ON", "Life goes on", 0.5),                      # the provider returned it for this ticker: stays, as live
    ("NVDA", "Life goes on", 0.0), (None, "Life goes on", 0.0), (None, "ON Semiconductor cuts guidance", 1.0)])
def test_new_relevance_mirrors_the_live_scan(searched, headline, want):
    assert rt.new_relevance("ON", "ON Semiconductor Corporation", headline, None, searched) == want


def _corrected(ic=(0.05, 0.05, 0.05), t=3.0, diff=(0.01, 0.01, 0.01), lo=0.001, eps=100):
    parts = ("whole", "first", "second")
    return {"ic": {(p, 5): {"ic": x, "t": t, "dates": 60} for p, x in zip(parts, ic)},
            "sig": {(p, 5, s): {"diff": x, "ci": (lo, 0.02), "dates": 60, "episodes": eps}
                    for s in (rt.POS, rt.NEG) for p, x in zip(parts, diff)}}


def test_verdict_rule():
    assert rt.verdict(_corrected())["final"] == "SUPPORTED"
    assert rt.verdict(_corrected(t=1.9))["final"] == "NOT SUPPORTED"
    assert rt.verdict(_corrected(ic=(0.05, 0.1, -0.01)))["final"] == "NOT SUPPORTED"
    assert rt.verdict(_corrected(lo=-0.001))["final"] == "NOT SUPPORTED"
    assert rt.verdict(_corrected(diff=(0.01, -0.01, 0.03)))["final"] == "NOT SUPPORTED"
    assert rt.verdict(_corrected(eps=5))["B positive"] == "NOT ENOUGH DATA"


def test_read_only_and_masked(tmp_path, capsys):
    url, today = build_db(tmp_path / "c.db", n_days=25)
    before = (tmp_path / "c.db").read_bytes()
    assert rt.main(["--days", "60"], url=url, today=today) == 0
    assert (tmp_path / "c.db").read_bytes() == before and "VERDICT" in capsys.readouterr().out
    assert rt.main([], url="sqlite:////nope/x.db", today=date(2026, 8, 1)) == 1


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert sh.count("news-link-retest") >= 4 and yml.count("news-link-retest") >= 2
    block = sh.split('if [ "$want" = news-link-retest ]; then', 1)[1].split("fi\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
