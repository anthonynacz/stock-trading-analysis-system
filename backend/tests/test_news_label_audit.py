"""services/news_label_audit.py on the study's synthetic database with a fake model."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from services import news_event_study as ne
from services import news_label_audit as au
from tests.test_news_event_study import FakeClient, LABELS, _ART, build_db, classify, resp

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def study(tmp_path, monkeypatch):
    monkeypatch.setattr(ne, "APPROVED_MAX_DOLLARS", 5.0)
    monkeypatch.setattr(ne, "key_present", lambda: True)
    url, today = build_db(tmp_path / "t.db", n_days=40, n_tickers=8)
    cache = ne.Cache(tmp_path / "study")
    classify(cache, url, today, FakeClient())
    with cache.lock():
        pass
    return url, cache


class Audit(FakeClient):
    """Repeats the study's labels; the referee calls every negative story neutral and T00 a wrong link."""

    def create(self, **kw):
        if kw["model"] != au.REFEREE_MODEL:
            return super().create(**kw)
        self.calls.append(kw)
        items = []
        for i, t, _c, _s, head, _summ in _ART.findall(kw["messages"][0]["content"]):
            lab = dict(LABELS[re.search(r"code:(\w+)", head).group(1)])
            if lab["direction"] == "negative":
                lab["direction"] = "neutral"
            items.append({"id": int(i), **lab, "names_company": "no" if t == "T00" else "yes"})
        return resp(json.dumps({"items": items}), tin=3000, tout=1200)


def run(tmp_path, study, client):
    store = au.Store(tmp_path / "audit")
    store.init()
    return store, au.stage_run(store, study[1], url=study[0], client=client, sleep=lambda s: None)


def test_sample_is_fixed_and_balanced(study):
    labels = study[1].labels(False)
    s = au.draw_sample(labels)
    assert s == au.draw_sample(dict(reversed(list(labels.items())))) and len(set(s)) == len(s)
    n_q = sum(ne.qualifies(labels[k]) for k in s)
    assert n_q == min(au.SAMPLE_PER_STRATUM, sum(ne.qualifies(v) for v in labels.values()))


def test_run_report_and_resume(tmp_path, study, capsys):
    client = Audit()
    store, done = run(tmp_path, study, client)
    labels = study[1].labels(False)
    keys = au.draw_sample(labels)
    assert done == {"repeat": len(keys), "referee": len(keys)} and au.finished(store, study[1])
    ref_call = next(c for c in client.calls if c["model"] == au.REFEREE_MODEL)
    assert "thinking" not in ref_call and "temperature" not in ref_call          # both are 400s on this model
    assert "names_company" in json.dumps(ref_call["output_config"])
    n = len(client.calls)
    run(tmp_path, study, client)
    assert len(client.calls) == n                                                # nothing is sent twice

    qual = [k for k in keys if ne.qualifies(labels[k])]
    neg = sum(labels[k]["direction"] == -1 for k in qual)
    assert au.agreement(labels, store.read("repeat"), qual, "direction") == (1.0, len(qual))
    assert au.agreement(labels, store.read("referee"), qual, "direction")[0] == pytest.approx(1 - neg / len(qual))
    text = "\n".join(au.format_report(labels, store, None))
    assert "too unreliable" in text and "Wrong links" in text and "code:" not in text
    assert store.usage()["dollars"] == pytest.approx(sum(
        (3000 * 4 + 1200 * 20) / 1e6 if c["model"] == au.REFEREE_MODEL else (900 * .1 + 300 * .5) / 1e6
        for c in client.calls), abs=1e-4)


def test_spend_never_passes_the_cap(tmp_path, study, monkeypatch):
    monkeypatch.setattr(au, "AUDIT_MAX_DOLLARS", 0.3)
    client = Audit()
    with pytest.raises(ne.Stop, match="budget reached"):
        run(tmp_path, study, client)
    assert 0 < au.Store(tmp_path / "audit").usage()["dollars"] <= 0.3
    src = (REPO / "backend" / "services" / "news_label_audit.py").read_text()
    assert re.search(r"^AUDIT_MAX_DOLLARS = 5\.0\b", src, re.M)                  # the amount the owner approved


def test_unparsed_answers_are_sent_once_more_then_recorded(tmp_path, study):
    client = Audit(answer=lambda kw, arts: resp("not json"))
    store, done = run(tmp_path, study, client)
    keys = au.draw_sample(study[1].labels(False))
    assert done["repeat"] == 0 and len(store.read("repeat")) == len(keys)


def test_link_check_counts_dropped_links(study):
    from services import signal_report as sr
    eng = sr.make_engine(study[0])
    man, labels = study[1].manifest(), study[1].labels(False)
    r = au.link_check(eng, man, labels)
    eng.dispose()
    assert r["n"] == len(man["pairs"]) and r["dropped"] == 0                     # every headline names its company


def test_owner_judges_blind_and_stops_cleanly(tmp_path, study, capsys):
    store, _ = run(tmp_path, study, Audit())
    capsys.readouterr()
    said = iter(["?", "g", "x", "q"])
    assert au.stage_judge(store, study[1], url=study[0], ask=lambda _p: next(said)) == 2
    out = capsys.readouterr().out
    assert "earnings_result" not in out and "referee" not in out
    own = list(store.read("owner").values())
    assert own == [{"direction": 1, "named": True}, {"direction": 0, "named": False}]
    assert "Owner's own reading (2 pairs" in "\n".join(au.format_report(study[1].labels(False), store, None))
    first = au.judge_sample(study[1].labels(False), store.read("referee"))
    assert len(first) == au.JUDGE_N


def test_cli_refuses_before_the_study_is_finished(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(ne, "key_present", lambda: True)
    assert au.main(["preflight", "--dir", str(tmp_path / "a"), "--study-dir", str(tmp_path / "s")]) == 3
    assert "has not finished" in capsys.readouterr().out


def test_deploy_requests_are_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    for r in ("news-label-audit", "news-label-report"):
        assert sh.count(r) >= 4 and yml.count(r) >= 2
    assert subprocess.run(["bash", "-n", str(REPO / "scripts" / "news-judge.sh")]).returncode == 0
