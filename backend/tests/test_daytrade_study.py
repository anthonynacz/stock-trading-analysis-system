"""services/daytrade_study.py: no look-ahead, the setups' entries and exits, option costs, and a market with a known answer."""
import gzip
import math
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import create_engine, insert

from db.models import IvDaily, QuantChainSnapshot, RadarOptionHistory
from radar.calendar_nyse import next_sessions, session_for
from radar.tools import phase_study as ps
from services import daytrade_study as ds
from services.contract_replay import bs

REPO = Path(__file__).resolve().parents[2]
BUSY = {5: 3.0, 30: 3.0, 120: 3.0, 330: 3.0}


def bars(path):
    """Flat candles (o = h = l = c) from a price per minute."""
    c = np.asarray(path, float)
    return c.copy(), c.copy(), c.copy(), c, np.full(len(c), 1000.0)


def level(*parts):
    """level((until_bar, price), ...): straight lines between the points, starting at the first price."""
    xs, ys = [0], [parts[0][1]]
    for x, y in parts[1:]:
        xs.append(x)
        ys.append(y)
    return np.interp(np.arange(ds.MINUTES), xs, ys)


def test_no_setup_looks_ahead():
    rng = np.random.default_rng(1)
    seen = set()
    for i in range(300):
        c = 100 * (1 + rng.choice([-0.05, 0, 0.05])) * np.exp(np.cumsum(rng.normal(0, 0.002, ds.MINUTES)))
        o, h, l, c, v = np.r_[c[0], c[:-1]], c * 1.001, c * 0.999, c, rng.uniform(500, 1500, ds.MINUTES)
        for name, (_, d, a, b) in ds.signals(o, h, l, c, v, 100.0, 4.0, BUSY).items():
            assert 0 < a < b <= ds.END and d in (1, -1)
            # Everything after the signal bar (a - 1) replaced: same entry. Everything after b - 1: same exit.
            for cut, what in ((a, slice(1, 3)), (b, slice(1, 4))):
                x = [z.copy() for z in (o, h, l, c, v)]
                for z in x[:4]:
                    z[cut:] = z[cut:] * 1.3 if cut == b else z[cut:]
                x[4][cut:] = 9e6
                assert ds.signals(*x, 100.0, 4.0, BUSY)[name][what] == (d, a, b)[:what.stop - 1], name
            seen.add(name)
    assert seen == set(ds.SETUPS) - {"radar"}


def test_entries_and_exits():
    up = bars(level((0, 100), (4, 101), (6, 102), (100, 110), (200, 100), (389, 100)))
    r = ds.signals(*up, 100.0, 5.0, BUSY)
    assert r["open5"][1] == 1 and r["open5"][2] == 6                       # beyond 101 in bar 5, bought at bar 6's close
    assert up[3][r["open5"][3] - 1] <= up[3][6] - 0.5                      # 10% of the 5-dollar range against it
    mid = (up[1][:30].max() + up[2][:30].min()) / 2
    assert r["open30"][1:3] == (1, 31) and up[3][r["open30"][3] - 1] < mid <= up[3][r["open30"][3] - 2]
    gap = bars(level((0, 105), (29, 107), (389, 109)))
    r = ds.signals(*gap, 100.0, 5.0, BUSY)
    assert r["gap_go"][1:] == (1, 30, ds.END) and "gap_fade" not in r and r["late"][1:] == (1, 330, ds.END)
    fade = bars(level((0, 105), (29, 103), (90, 99), (389, 99)))
    r = ds.signals(*fade, 100.0, 5.0, {**BUSY, 30: None})
    assert r["gap_fade"][1:3] == (-1, 30) and fade[3][r["gap_fade"][3] - 1] <= 100 and "gap_go" not in r
    trend = bars(level((0, 100), (120, 104), (250, 100), (389, 100)))
    assert ds.signals(*trend, 100.0, 5.0, BUSY)["trend"][1:3] == (1, 120)
    assert "trend" not in ds.signals(*trend, 100.0, 5.0, {**BUSY, 120: 1.2})
    assert ds.signals(*bars(np.full(ds.MINUTES, 100.0)), 100.0, 5.0, BUSY) == {}


def test_radar_entries_start_after_the_scan():
    s = session_for(date(2026, 12, 8))
    e = {"session": "2026-12-08", "sym": "AAA", "dir": -1, "T": s.open_epoch + 1800, "X": s.open_epoch + 3600}
    assert ds.radar_trades([e, {**e, "session": "2020-01-02"}], {"2026-12-08": s.open_epoch}) == {
        "2026-12-08": [("AAA", -1, 30, 60)]}


@pytest.mark.parametrize("d", [1, -1])
def test_prices_agree_with_the_replays(d):
    for spot in (80.0, 99.0, 100.0, 130.0):
        for t in (1 / 365, 10 / 365):
            assert ds.price(np.array([spot]), 100.0, np.array([t]), 0.5, d)[0] == pytest.approx(
                bs(spot, 100.0, t, 0.5, "C" if d > 0 else "P"), abs=1e-4)


def test_option_trade_pays_the_spread_and_commission():
    day, flat = date(2026, 12, 8), np.full(ds.MINUTES, 100.0)
    assert ds.expiry_for(day) == date(2026, 12, 18) and ds.expiry_for(date(2026, 12, 11)) == date(2026, 12, 18)
    r = ds.option_trade(flat, day, 1, 100, 101, 0.4, 0.06, (1.0, 1.0, 1.0))
    mid = float(ds.price(np.array([100.0]), 100.0, np.array([(10 * 1440 + 289) / ds.YEAR]), 0.4, 1)[0])
    assert r["cost"] == pytest.approx(mid * 103, rel=1e-6)
    assert r["ret"] == pytest.approx(-(0.06 * mid + 0.013) / (1.03 * mid), abs=1e-3)
    wide = ds.option_trade(flat, day, 1, 30, 31, 0.4, 0.06, (2.0, 1.0, 1.0))
    assert wide["ret"] < r["ret"] - 0.05
    assert ds.option_trade(flat * 10, day, 1, 100, 200, 0.4, 0.06, (1.0, 1.0, 1.0)) is None      # above $1,200
    drop = np.where(np.arange(ds.MINUTES) < 150, 100.0, 97.0)
    s = ds.option_trade(drop, day, 1, 100, 300, 0.4, 0.02, (1.0, 1.0, 1.0))
    assert s["stopped"] == 1 and s["stop"] < -0.2 and s["stop"] > s["ret"]           # a gap fills below the 20% level


def test_iv_is_the_last_reading_before_the_session_or_scaled():
    rows = [(date(2026, 12, 1), 0.4), (date(2026, 12, 2), 0.6), (date(2026, 12, 3), 0.5)]
    assert ds.iv_for(rows, date(2026, 12, 3), 0.3, 0.3) == 0.6                       # never the same day's 15:00 reading
    assert ds.iv_for(rows, date(2026, 9, 1), 0.2, 0.8) == pytest.approx(0.25)
    assert ds.iv_for([], date(2026, 9, 1), 0.2, 0.8) is None and ds.iv_for(rows, date(2026, 9, 1), 0.2, None) is None


# ── A market with a known answer ─────────────────────────────────────────────
N, DAYS = 24, 76


def market(root, edge):
    """Every day 6 names are up 4% at 15:00; with `edge` they add 2.5% by the close, else they walk at random."""
    rng = np.random.default_rng(7)
    syms = [f"S{i:02d}" for i in range(N)]
    days = next_sessions(date(2026, 8, 3), 30 + DAYS)
    days = [d if isinstance(d, date) else d.day for d in days]
    days = [d for d in days if d not in ds.EARLY_CLOSES]
    seed, live = days[:-DAYS], days[-DAYS:]
    cache = ps.Cache(root / "phase")
    cache.init()
    last = {s: 100.0 for s in [*syms, "SPY"]}
    out = ["symbol,date,open,high,low,close,volume"]
    for d in seed:
        for s in last:
            c = last[s] * math.exp(rng.normal(0, 0.015))
            out.append(f"{s},{d},{last[s]},{max(c, last[s]) * 1.01},{min(c, last[s]) * 0.99},{c},1000000")
            last[s] = c
    for n, d in enumerate(live):
        per, op = {}, session_for(d).open_epoch
        for i, s in enumerate(last):
            hot = s != "SPY" and (i + n) % 4 == 0
            r = rng.normal(0, 0.0004, ds.MINUTES)
            if hot:
                r[60:300] += 0.04 / 240
                if edge:
                    r[331:384] += 0.025 / 53
            c = last[s] * np.exp(np.cumsum(r))
            o = np.r_[last[s], c[:-1]]
            per[s] = (op + 60 * np.arange(ds.MINUTES), o, np.maximum(o, c), np.minimum(o, c), c, np.full(ds.MINUTES, 1000.0))
            out.append(f"{s},{d},{o[0]},{per[s][2].max()},{per[s][3].min()},{c[-1]},390000")
            last[s] = float(c[-1])
        ps.save_minutes(cache.minute(d.isoformat()), ps.pack_minutes(per))
    with gzip.open(cache.daily_path, "wt") as fh:
        fh.write("\n".join(out))
    ps._write_json(cache.plan_path, {"created_at": "x", "sessions": [d.isoformat() for d in live], "scored": []})

    url = f"sqlite:///{root / 'x.db'}"
    e = create_engine(url)
    for t in (IvDaily, QuantChainSnapshot, RadarOptionHistory):
        t.__table__.create(e)
    now = datetime(2026, 12, 8, 15, tzinfo=timezone.utc)
    chain = {"strike": [99, 100, 100, 101], "side": ["C", "C", "P", "P"], "bid": [2.5, 1.97, 1.97, 2.5], "ask": [2.6, 2.03, 2.03, 2.6]}
    with e.begin() as c:
        for s in syms:
            for k in range(4):
                d = live[-1 - k]
                c.execute(insert(IvDaily).values(ticker=s, day=d, iv30=0.35, iv_front=0.3, front_dte=9, source="yahoo", captured_at=now))
                c.execute(insert(QuantChainSnapshot).values(ticker=s, snapshot_date=d, expiry=d + timedelta(days=9), snapshot_at=now,
                                                            underlying_price=100.0, dte=9, n_contracts=4, contracts=chain))
            for k in range(6):                      # 10:05 .. 12:35 New York time, the stock 0.2 higher each time
                at, spot = now + timedelta(minutes=5 + 30 * k), 100 + 0.2 * k
                left = (9 * 1440 + ds.MINUTES - (35 + 30 * k)) / ds.YEAR
                q = {n: {"atm": {"strike": 100, "iv_pct": 30.0, "spread_pct": 3.0,
                                 "mid": float(ds.price(np.array([spot]), 100.0, np.array([left]), 0.3, x)[0])}}
                     for n, x in (("call", 1), ("put", -1))}
                c.execute(insert(RadarOptionHistory).values(ticker=s, as_of=at, metrics={
                    "source": "marketdata", "price": spot, "expiry": "2026-12-17", "sides": q}))
    e.dispose()
    return cache.root, url


def run(tmp_path, capsys, edge):
    root, url = market(tmp_path, edge)
    before = sorted((p, p.stat().st_mtime_ns) for p in root.rglob("*"))
    assert ds.main(["--cache", str(root)], url=url) == 0
    assert before == sorted((p, p.stat().st_mtime_ns) for p in root.rglob("*"))      # nothing written to the cache
    text = capsys.readouterr().out
    assert not re.search(r"\bS\d\d\b", text)                                         # aggregates only
    return text, {ln.split(":")[0].strip(): ln for ln in text.split("D1 the setup")[1].splitlines() if "->" in ln}


def test_a_planted_edge_is_found(tmp_path, capsys):
    text, v = run(tmp_path, capsys, True)
    assert "-> YES (strict)" in v["late"], text
    assert re.search(r"correlation 1.00; real minus model: median [+-]0.0%", text)  # the check reads the clock correctly
    assert "median +3.0% of the price" in text


def test_without_an_edge_nothing_is_found(tmp_path, capsys):
    text, v = run(tmp_path, capsys, False)
    assert "YES" not in v["late"] and "YES" not in v["all setups"], text


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    options = re.search(r"options: \[(.*)\]", yml)[1].split(", ")
    assert "daytrade-test" in options and "| daytrade-test |" in sh and "|daytrade-test|" in sh
    block = sh.split('if [ "$want" = daytrade-test ]; then', 1)[1].split("exit 0\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "nice" in block
    assert "daytrade-test" in (REPO / "docs" / "deploy.md").read_text()
