"""services/slow_rules_study.py: the account by hand, no look ahead, planted effects are found, nothing secret printed."""
import base64
import re
import zlib
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest

from services import contract_replay as cr
from services import earnings_drift_study as ed
from services import slow_rules_study as s

REPO = Path(__file__).resolve().parents[2]


def days_of(a, b):
    return np.array([d for d in range(a.toordinal(), b.toordinal() + 1) if date.fromordinal(d).weekday() < 5])


def flat(days, **prices):
    return s.Market(days, {t: (days, np.full(len(days), p, float), np.full(len(days), p, float)) for t, p in prices.items()}, np.ones(len(days)))


def test_the_account_by_hand():
    d = days_of(date(2024, 1, 1), date(2024, 3, 29))
    m = flat(d, A=100, B=50)
    m.close[0, 25:] = 120                                                                   # A closes at 120 from 5 February
    m.open[0, 26:] = 120
    feb, mar = int(m.turns[0]), int(m.turns[1])
    assert [date.fromordinal(int(d[x])) for x in m.turns] == [date(2024, 2, 1), date(2024, 3, 1)]
    r = s.simulate(m, lambda i, held: ("A",) if i < mar - 1 else ("B",), feb, 1000)
    k = 1 - s.VALUE_FEE - s.HALF_GAP
    shares = (1000 - 1.99) * k / 100
    assert r["value"][0] == pytest.approx(shares * 100) and r["value"][mar - feb - 1] == pytest.approx(shares * 120)
    after = (shares * 120 * k - 1.99 - 1.99) * k
    assert r["value"][-1] == pytest.approx(after) and r["orders"] == 3 and r["opens"][1] == pytest.approx(shares * 120)
    r = s.simulate(m, lambda i, held: ("A",), feb, 1000, slots=4)                           # three slots stay in cash
    assert r["value"][0] == pytest.approx(750 + (250 - 1.99) * k) and r["orders"] == 1
    m.bill = np.cumprod(np.full(len(d), 1.001))
    r = s.simulate(m, lambda i, held: (), feb, 1000)
    assert r["value"][-1] == pytest.approx(1000 * 1.001 ** (len(d) - 1 - feb)) and r["orders"] == 0
    assert s.fall(np.array([100, 120, 60, 130.0])) == 0.5


def test_a_vanished_stock_leaves_at_its_last_price():
    d = days_of(date(2024, 1, 1), date(2024, 4, 30))
    m = s.Market(d, {"A": (d[:30], np.full(30, 10.0), np.linspace(10, 20, 30)), "B": (d, np.full(len(d), 5.0), np.full(len(d), 5.0))}, np.ones(len(d)))
    r = s.simulate(m, lambda i, held: ("A",) if i < 30 else ("B",), int(m.turns[0]), 1000)
    assert r["vanished"] == 1 and m.close[0, -1] == 20 and np.isfinite(r["value"]).all()


def test_rules_see_nothing_after_the_decision():
    g = np.random.default_rng(1)
    d = days_of(date(2015, 1, 1), date(2018, 12, 31))
    ser = {t: (d, *(2 * [100 * np.cumprod(1 + g.normal(0.0003, 0.01, len(d)))])) for t in s.FUNDS}
    m = s.Market(d, ser, np.cumprod(np.full(len(d), 1.0001)))
    i = int(m.turns[30]) - 1
    st = s.Stocks(m, {t: [date.fromordinal(int(d[i - 50]))] for t in s.SECTORS}, np.full((len(ser), len(d)), 1e9))
    rules = [s.trend(m, "SPY"), s.strongest(m, s.SECTORS, 3), s.regions(m), st.rule(2, 4)]
    before = [r(i, ("XLB",)) for r in rules]
    m.close[:, i + 1:] = m.open[:, i + 1:] = g.uniform(1, 1000, (len(ser), len(d) - i - 1))
    st.cache.clear()
    assert [r(i, ("XLB",)) for r in rules] == before and len(before[1]) == 3
    c = m.close[m.at["SPY"]]
    c[m.ends(i, 10)] = [1] * 9 + [2]
    assert s.trend(m, "SPY")(i, ()) == ("SPY",)
    c[i] = 0.9
    assert s.trend(m, "SPY")(i, ()) == ()


def test_stocks_need_a_fresh_report_and_stay_until_40():
    d = days_of(date(2022, 1, 1), date(2024, 1, 31))
    names = [f"A{k:02d}" for k in range(60)]
    m = s.Market(d, {t: (d, *(2 * [np.linspace(100, 200 + 10 * k, len(d))])) for k, t in enumerate(names)}, np.ones(len(d)))
    i = len(d) - 1
    fresh, old = date.fromordinal(int(d[i]) - 60), date.fromordinal(int(d[i]) - 200)
    traded = np.full((60, len(d)), 1e9)
    traded[58] = 1e6
    st = s.Stocks(m, {t: [old] if t == "A59" else [fresh, date.fromordinal(int(d[i]) + 30)] for t in names}, traded)
    assert st.ranked(i)[:2] == ["A57", "A56"] and len(st.ranked(i)) == 58                   # stale report, thin trading
    want = st.rule()(i, ("A20", "A05"))                                                     # 38th stays, 53rd leaves
    assert "A20" in want and "A05" not in want and len(want) == 20 and "A57" in want
    assert st.rule(gate=lambda i: False)(i, want) == ()


def test_calm_and_better_need_real_differences():
    g = np.random.default_rng(5)
    n = 7000
    turns = list(range(0, n, 21))

    def run(ret):
        v = 1000 * np.cumprod(1 + ret)
        return {"value": v, "opens": np.array([v[t] for t in turns] + [v[-1]]), "turns": turns}
    base = g.normal(0.0003, 0.012, n)
    bill = np.zeros(len(turns))
    assert s.compare(run(base), run(base), bill)["verdict"] == "NO"
    assert s.compare(run(base + 0.0004), run(base), bill)["verdict"] == "BETTER"
    assert s.compare(run(base * 0.4 + 0.0003), run(base), bill)["verdict"] == "CALMER"
    assert s.compare(run(base * 0.4), run(base), bill)["verdict"] == "NO"                   # calmer, but far less return


def build(tmp_path, monkeypatch, drift):
    """200 stocks; with `drift`, a tenth of them keep a strong trend for a year at a time."""
    g = np.random.default_rng(2)
    start = days_of(ed.PRICES_FROM, ed.LAST)
    store = cr.Store(tmp_path / "d")
    store.init()
    mkt = g.normal(0.0004, 0.009, len(start))
    keep = []

    def put(t, ret):
        c = 100 * np.cumprod(1 + ret)
        a = np.array([start, np.r_[100, c[:-1]], c, np.full(len(c), 1e8)], dtype="<f8")
        store.add("prices", t, base64.b64encode(zlib.compress(a.tobytes())).decode())
    put("SPY", mkt)
    for k in range(200):
        t = f"{chr(65 + k // 26)}{chr(65 + k % 26)}Q"
        ret = mkt + g.normal(0, 0.012, len(start))
        ret += drift * ((np.arange(len(start)) // 500 + k) % 10 == 0)
        put(t, ret)
        keep += [[t, (date(2018, 1, 5) + timedelta(days=91 * q + k % 20)).isoformat(), 1.0, 1.1 + k, "amc", 6e8] for q in range(36)]
    for a, _ in ed.months():
        store.add("calendar", a.isoformat(), {"n": 1000, "from": None, "to": None, "keep": [r for r in keep if r[1][:7] == a.isoformat()[:7]]})
    long = days_of(date(1999, 1, 4), s.END)
    fm = g.normal(0.0004, 0.01, len(long))
    fm[-len(start):] = mkt

    def funds():
        out = {t: (long, *(lambda c: (np.r_[100, c[:-1]], c))(100 * np.cumprod(1 + fm + (t != "SPY") * g.normal(0, 0.004, len(long))))) for t in s.FUNDS}
        return {**out, "^IRX": (long, np.full(len(long), 3.0), np.full(len(long), 3.0))}
    return funds


@pytest.mark.parametrize("drift", [0.0, 0.003])
def test_whole_run(tmp_path, capsys, monkeypatch, drift):
    funds = build(tmp_path, monkeypatch, drift)
    assert s.main(["--dir", str(tmp_path / "d")], funds=funds) == 0, capsys.readouterr()
    text = capsys.readouterr().out
    assert len(re.findall(r"^      against ", text, re.M)) == 12 and "at most 0.00%" in text, text
    block = text.split("  stocks: ", 1)[1].split("  stocks + trend", 1)[0]
    assert ("BETTER" in block) == (drift > 0), text
    if drift == 0:
        assert "no rule passed" in text, text


def test_failures_print_no_text(tmp_path, capsys):
    assert s.main(["--dir", str(tmp_path / "none")]) == 3
    ed_store = cr.Store(tmp_path / "e")
    ed_store.init()
    for a, _ in ed.months():
        ed_store.add("calendar", a.isoformat(), {"n": 1, "keep": []})
    ed_store.add("prices", "SPY", "x")

    def broken():
        raise ValueError("SECRETKEY")
    assert s.main(["--dir", str(tmp_path / "e")], funds=broken) == 1
    out = capsys.readouterr()
    assert "SECRETKEY" not in out.out + out.err


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert "slow-rules" in re.search(r"options: \[(.*)\]", yml)[1].split(", ") and "`slow-rules`" in (REPO / "docs" / "deploy.md").read_text()
    assert "| slow-rules |" in sh and "|slow-rules|" in sh
    block = sh.split('if [ "$want" = slow-rules ]; then', 1)[1].split("exit 0\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
