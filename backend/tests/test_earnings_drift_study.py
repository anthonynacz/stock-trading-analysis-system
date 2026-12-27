"""services/earnings_drift_study.py: rules by hand, a planted drift is found, a market without one stays silent, guards."""
import json
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from radar import calendar_nyse as nyse
from services import contract_replay as cr
from services import earnings_drift_study as ed

REPO = Path(__file__).resolve().parents[2]
SUNDAY = datetime(2026, 12, 27, 14, tzinfo=nyse.ET)
DAYS = [d for d in cr.sessions(ed.PRICES_FROM, ed.LAST)]
ORD = np.array([d.toordinal() for d in DAYS], float)


class Market:
    """400 stocks reporting every quarter after the close. `drift` = the daily move after the reaction, in its direction, for 20
    sessions. A tenth of the stocks stop trading half way."""

    def __init__(self, drift: float = 0.0, n: int = 400, seed: int = 3) -> None:
        rng = np.random.default_rng(seed)
        self.calls: list[str] = []
        self.rows, self.bars = {}, {"SPY": np.cumprod(1 + rng.normal(0.0004, 0.01, len(DAYS)))}
        for k in range(n):
            t = "".join(chr(65 + (k // 26**i) % 26) for i in range(3)) + "Q"
            ret = rng.normal(0.0004, 0.018, len(DAYS))
            for i in range(30 + k % 40, len(DAYS) - 2, 63):
                z = rng.normal()
                ret[i + 1] += 0.04 * z
                ret[i + 2:i + 22] += drift * np.sign(z) * (abs(z) > 0.8)
                self.rows.setdefault(DAYS[i].strftime("%Y-%m"), []).append(
                    {"symbol": t, "date": DAYS[i].isoformat(), "time": "amc", "epsEstimated": 1.0, "eps": round(1 + 0.05 * z + rng.normal(0, 0.02), 4),
                     "revenueEstimated": 6e8 + k})
            self.bars[t] = np.cumprod(1 + ret)[:len(DAYS) // 2 if k % 10 == 0 else None]

    def __call__(self, path, params):
        self.calls.append(path)
        if path == "/earning_calendar":
            return 200, self.rows.get(params["from"][:7], []) + [{"symbol": "ABC.L", "date": params["from"]}] * 600
        c = self.bars[path.rsplit("/", 1)[1]] * 100
        o = np.concatenate([[100], c[:-1]])
        return 200, {"historical": [{"date": d.isoformat(), "open": a, "high": max(a, b), "low": min(a, b), "close": b, "adjClose": b, "volume": 2e6}
                                    for d, a, b in zip(DAYS, o.tolist(), c.tolist())][::-1]}


def go(tmp_path, m, stage="run", now=SUNDAY):
    kw = {"sleep": lambda s: None, "now": lambda: now, "rps": 0} if stage == "run" else {}
    return ed.main([stage, "--dir", str(tmp_path / "d")], fetch=m, **kw)


def verdicts(text):
    return {m[1]: m[2] for m in re.finditer(r"^  ([a-z ]+): .* events, \d+% right -> (.*)$", text, re.M)}


def test_names_and_calendar():
    assert [ed.us_ticker(x) for x in ("AAPL", "GOOGL", "TCEHY", "NSRGF", "ABC.L", "BRK-B", None)] == [True, True, False, False, False, False, False]
    m = ed.months()
    assert len(m) == 108 and m[0] == (date(2018, 1, 1), date(2018, 1, 31)) and m[-1][1] == ed.LAST
    row = {"symbol": "GOOGL", "date": "2024-01-30", "epsEstimated": 1.6, "eps": 1.64, "time": "amc", "revenueEstimated": 8.5e10}
    p = ed.parse_month([row, {**row, "symbol": "GOOG"}, {**row, "symbol": "TINY", "revenueEstimated": 1e6}, {**row, "symbol": "NOEPS", "eps": None}])
    by, before = ed.names({"2024-01-01": p, "2024-02-01": None})
    assert p["n"] == 4 and before == 1 and list(by) == ["GOOG"] and by["GOOG"][0]["when"] == "amc"      # one class, no small, no blank


def test_the_draw_ignores_success(monkeypatch):
    cal = {"m": {"keep": [[f"A{chr(65 + i)}{chr(65 + j)}", "2024-01-30", 1.0, 1.0 + i, "amc", 6e8 + j] for i in range(20) for j in range(20)]}}
    monkeypatch.setattr(ed, "MAX_SYMBOLS", 50)
    a, before = ed.names(cal)
    assert before == 400 and len(a) == 50 and len({t[1] for t in a}) > 10                               # spread, not the first fifty


def flat(day, n=60, **at):
    """Prices of 100 with a change of the open / close at sessions counted from `day`."""
    i = DAYS.index(day)
    a = np.array([ORD[i - 30:i + n], np.full(n + 30, 100.0), np.full(n + 30, 100.0), np.full(n + 30, 1e8)])
    for k, v in at.items():
        a[1 if k[0] == "o" else 2][30 + int(k[1:])] = v
    return a


def test_entry_and_exit_by_hand():
    d = date(2024, 5, 1)
    spy = flat(d)
    left = Counter()
    r = {"d": d, "est": 1.0, "eps": 1.5, "when": "amc"}
    a = flat(d, c0=100, c1=110, o2=112, c21=134.4)                                                      # reaction = the next session
    e = ed.events_of([r], a, spy, left)[0]
    assert e["entry"] == DAYS[DAYS.index(d) + 2] and e["reaction"] == pytest.approx(0.10) and e["surprise"] == pytest.approx(0.4)
    assert e["r20"] == pytest.approx(134.4 / 112 - 1) and e["s20"] == 0 and not e["gone"]               # sessions 2..21 = 20 held
    e = ed.events_of([{**r, "when": "bmo"}], flat(d, c0=110, o1=112, c20=134.4), spy, left)[0]
    assert e["entry"] == DAYS[DAYS.index(d) + 1] and e["reaction"] == pytest.approx(0.10) and e["r20"] == pytest.approx(0.2)
    cut = flat(d, o2=100, c9=150)[:, :40]                                                               # taken over in the 8th session held
    e = ed.events_of([r], cut, spy, left)[0]
    assert e["gone"] and e["r20"] == pytest.approx(0.5) and not left
    assert ed.events_of([r], flat(d, c21=900), spy, left) == [] and left["move taken for a data error"] == 1
    thin = flat(d)
    thin[3] = 1e6
    assert ed.events_of([r], thin, spy, left) == [] and left["too little traded"] == 1
    late = date(2026, 3, 2)
    e = ed.events_of([{**r, "d": late}], flat(late), flat(late), left)[0]
    assert "r20" not in e                                                                               # sealed: not even computed


def test_big_uses_only_earlier_reports():
    ev = [{"at": 1000 + i // 10, "surprise": (i % 10) / 10 - 0.45, "reaction": 0.0} for i in range(400)]
    ed.mark_big(ev)
    assert all(e["sur"] is None for e in ev[:200]) and ev[205]["sur"] == 0 and ev[209]["sur"] == 1 and ev[200]["sur"] == -1
    assert ev[300]["rea"] == 0                                                                          # no move is neither up nor down
    before = [e["sur"] for e in ev[:300]]
    for e in ev[300:]:
        e["surprise"] = 9.0
    ed.mark_big(ev)
    assert [e["sur"] for e in ev[:300]] == before


def test_planted_drift_is_found_and_resume(tmp_path, capsys):
    m = Market(drift=0.0012)
    assert go(tmp_path, m, "plan") == 0 and go(tmp_path, m, now=datetime(2026, 12, 28, 11, tzinfo=nyse.ET)) == 3 and not m.calls
    assert "market hours" in capsys.readouterr().out
    assert go(tmp_path, m, "report") == 0 and "no results before" in capsys.readouterr().out
    assert go(tmp_path, m) == 0
    n = len(m.calls)
    assert n == 108 + 401 and go(tmp_path, m) == 0 and len(m.calls) == n                                # nothing is asked twice
    capsys.readouterr()
    assert go(tmp_path, m, "report") == 0
    text = capsys.readouterr().out
    v = verdicts(text)
    assert len(v) == 6 and v["up"] == v["down"] == v["beat and up"] == "YES (strict)", text
    assert "up: the move goes on, and it is large enough" in text and "stay sealed" in text and "40 of them no longer trading" in text, text


def test_no_drift_finds_nothing(tmp_path, capsys):
    m = Market(seed=8)
    assert go(tmp_path, m) == 0 and go(tmp_path, m, "report") == 0
    text = capsys.readouterr().out
    assert len(verdicts(text)) == 6 and "strict" not in text and "no group passed: no option test" in text, text


def test_refusals_and_failures(tmp_path, capsys, monkeypatch):
    assert go(tmp_path, lambda p, q: (402, None)) == 3 and "HTTP 402" in capsys.readouterr().out

    def broken(p, q):
        raise ValueError("SECRETKEY")
    assert go(tmp_path, broken) == 3
    assert go(tmp_path, lambda p, q: (200, [{"symbol": "AAA", "date": "SECRETKEY"}] if "calendar" in p else 1 / 0)) == 3
    assert "SECRETKEY" not in capsys.readouterr().out + json.dumps(cr.Store(tmp_path / "d").state())
    monkeypatch.setattr(ed, "MAX_REQUESTS", 10)
    m = Market(n=3)
    assert ed.main(["run", "--dir", str(tmp_path / "e")], fetch=m, sleep=lambda s: None, now=lambda: SUNDAY, rps=0) == 3 and len(m.calls) == 10


def test_deploy_requests_are_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    options = re.search(r"options: \[(.*)\]", yml)[1].split(", ")
    for w in ("earnings-drift", "earnings-drift-report"):
        assert w in options and f"| {w} |" in sh and f"|{w}|" in sh and w in (REPO / "docs" / "deploy.md").read_text()
        block = sh.split(f'if [ "$want" = {w} ]; then', 1)[1].split("exit 0\n", 1)[0]
        assert "git pull" not in block and "--build" not in block and "nice" in block
