"""quant/cheap_test.py: prices and contract picking by hand, then the whole test with and without a real edge."""
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import create_engine, insert

from db.models import EarningsCalendar, IvDaily, QuantChainSnapshot, QuantDailyBar, QuantVolForecast
from quant import cheap_test as ct
from radar import calendar_nyse as nyse

REPO = Path(__file__).resolve().parents[3]


def test_premium_and_statistics():
    assert ct.straddle_premium(0.30, 30) == pytest.approx(0.8 * 0.30 * math.sqrt(30 / 365), rel=0.01)
    d = [date(2026, 1, 1) + timedelta(days=i) for i in range(130)]
    j = ct.judge({x: 0.1 + 0.01 * (i % 3) for i, x in enumerate(d)}, 21, 120)
    assert j["verdict"] == "YES" and ct.judge(dict.fromkeys(d[:50], 0.1), 21, 120)["verdict"] == "NOT ENOUGH DATA"
    assert ct.judge({x: 0.2 if i < 65 else -0.05 for i, x in enumerate(d)}, 21, 120)["verdict"] == "NOT SHOWN"


def chain(strikes, bid, ask):
    return {"strike": [k for k in strikes for _ in "CP"], "side": list("CP") * len(strikes),
            "bid": [bid] * 2 * len(strikes), "ask": [ask] * 2 * len(strikes)}


def test_entry_pays_the_ask_and_needs_both_sides():
    c = chain([95, 100, 105], 1.9, 2.1)
    e = ct.pick_entry(c, 101)
    assert e["strike"] == 100 and e["call_ask"] == 2.1 and e["half_spread"] == pytest.approx(0.05)
    c["bid"][3] = None                                        # the 100 put has no bid: next strike
    assert ct.pick_entry(c, 101)["strike"] == 105
    assert ct.pick_entry(chain([80], 1, 2), 100) is None      # too far from the money


def test_exit_uses_the_bid_or_the_intrinsic_value():
    c = chain([100], 3.0, 3.4)
    assert ct.exit_value(c, 100, "C", 101) == (3.0, True)
    assert ct.exit_value(c, 60, "C", 100) == (40, False)      # moved out of the stored strikes: still worth 40
    assert ct.exit_value(c, 60, "P", 100) == (0.0, False)


def test_readings_use_only_the_past():
    days = [s.day for s in nyse.next_sessions(date(2025, 1, 2), 90)]
    closes = {f"T{i}": ({d: n for n, d in enumerate(days)}, np.array([100 + 10 * (n % 2) for n in range(90)], float))
              for i in range(2)}
    fc = {(t, d): 0.3 for t in closes for d in days}
    iv = {(t, d): 0.3 + 0.001 * n for t in closes for n, d in enumerate(days)}
    full, _ = ct.readings_a(fc, iv, {}, closes)
    cut = {k: v for k, v in iv.items() if k[1] <= days[70]}
    part, _ = ct.readings_a(fc, cut, {}, closes)
    assert part and all(full[k] == v for k, v in part.items())
    assert min(d for _, d in full) == days[60] and full[("T0", days[60])] == "rich"
    early, why = ct.readings_a(fc, iv, {"T0": [(days[65], "BMO")]}, closes)
    assert ("T0", days[60]) not in early and why["earnings"] > 0


def world(path, edge: bool):
    """40 names at a constant 30% volatility. With an edge implied vol wanders far from it, so cheap is really cheap;
    without one it sits 15% above, plus noise that means nothing."""
    url = f"sqlite:///{path}"
    eng = create_engine(url)
    for m in (EarningsCalendar, IvDaily, QuantChainSnapshot, QuantDailyBar, QuantVolForecast):
        m.__table__.create(eng)
    rng = np.random.default_rng(5)
    days = [s.day for s in nyse.next_sessions(date(2023, 6, 1), 740)]
    bars, ivs, live, chains = [], [], [], []
    for t in ["SPY"] + [f"T{i:02d}" for i in range(40)]:
        px = 100.0
        for n, d in enumerate(days):
            steps = px * np.exp(np.cumsum(rng.normal(0, 0.30 / math.sqrt(252 * 20), 20)))
            o, px = px, float(steps[-1])
            bars.append({"ticker": t, "bar_date": d, "open": o, "high": max(o, steps.max()), "low": min(o, steps.min()),
                         "close": px, "adj_close": px, "volume": 1000, "source": "fmp"})
            if t == "SPY" or n < 520:
                continue
            u = float(rng.uniform(0.6, 1.6)) if edge else 1.15 + float(rng.normal(0, 0.03))
            if n % 21 != 0 and n > 520 and edge:
                u = ivs[-1]["iv30"] / 0.30                 # implied vol keeps its level for a month
            ivs.append({"ticker": t, "day": d, "iv30": round(0.30 * u, 4), "source": "eodhd"})
            if n >= 700:
                live.append({"ticker": t, "as_of_date": d, "model_version": "v", "horizon": 21, "forecast_vol": 0.3,
                             "reading": "cheap" if t < "T10" else "fair", "earnings_in_horizon": False,
                             "updated_at": datetime(2026, 1, 1, tzinfo=timezone.utc)})
                for e in {d + timedelta(days=30), *(x + timedelta(days=30) for x in days[max(0, n - 10):n])}:
                    chains.append({"ticker": t, "snapshot_date": d, "expiry": e, "underlying_price": px, "forward": px,
                                   "snapshot_at": datetime(d.year, d.month, d.day, 19, 40, tzinfo=timezone.utc),
                                   "dte": (e - d).days, "n_contracts": 2,
                                   "contracts": chain([round(k) for k in np.arange(70, 131, 1) * px / 100], 1.9, 2.1)})
    with eng.begin() as c:
        for tab, rows in ((QuantDailyBar, bars), (IvDaily, ivs), (QuantVolForecast, live), (QuantChainSnapshot, chains)):
            c.execute(insert(tab.__table__), rows)
    eng.dispose()
    return url


def test_a_real_edge_is_found_and_real_quotes_pay_the_spread(tmp_path, capsys):
    url = world(tmp_path / "a.db", True)
    before = (tmp_path / "a.db").read_bytes()
    r = ct.run(url)
    assert (tmp_path / "a.db").read_bytes() == before
    assert r["A"]["T1"]["verdict"] == "YES" and r["A"]["T2"]["verdict"] == "YES"
    g = r["A"]["groups"]
    assert g["cheap"]["mean"] > g["fair"]["mean"] > g["rich"]["mean"]
    b = r["B"]                                               # quotes never move: every trade loses exactly the spread
    assert b["n"] > 0 and b["groups"]["cheap"]["median"] == pytest.approx(1.9 / 2.1 - 1)
    assert b["T1"]["verdict"] == "NOT ENOUGH DATA" and r["cost"] == pytest.approx(0.05)
    assert ct.main([], url=url) == 0
    out = capsys.readouterr().out
    assert "T1 cheap makes money" in out and "NOT ENOUGH DATA" in out


def test_no_edge_is_not_called_one(tmp_path):
    r = ct.run(world(tmp_path / "b.db", False))
    assert r["A"]["T1"]["verdict"] == "NOT SHOWN" and r["A"]["T1"]["mean"] < 0
    assert r["A"]["T2"]["verdict"] == "NOT SHOWN"


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert sh.count("cheap-options-test") >= 4 and yml.count("cheap-options-test") >= 2
    block = sh.split('if [ "$want" = cheap-options-test ]; then', 1)[1].split("fi\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
