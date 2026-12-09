"""The phase study tool (radar/tools/phase_study.py; pre-registration radar/docs/phase-study.md): offset bars, the
pre-registered rules, verdict logic, the fetch stage on a fake transport, read-only guarantees, the cache's safety
and the deploy requests. The engine runs unchanged: offset 0 built from minutes reproduces radar.replay's card."""
from __future__ import annotations

import fcntl
import gzip
import json
import math
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pytest

from radar.calendar_nyse import ET, next_sessions, session_for
from radar.config import PARAMS
from radar.tools import phase_study as P
from radar.types import Bars

ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "backend"
DAY = date(2026, 12, 8)
S = session_for(DAY)
KEY = "sekrit-KEY-123"


def minutes(sym: str, s=S, *, skip: set[int] = frozenset(), extra: list[int] = ()) -> dict:
    """One symbol's full session of minutes: close = 100 + j/100, volume = j + 1; minutes in `skip` left out."""
    j = np.array([x for x in range(s.n_slots * 5) if x not in skip] + list(extra))
    ts = s.open_epoch + 60 * j
    c = 100 + j / 100
    return {sym: (ts, c - 0.005, c + 0.02, c - 0.03, c, (j + 1).astype(float))}


# ---------------------------------------------------------------- offset bars
def test_offset_zero_bars_are_the_five_minute_grid():
    md = P.pack_minutes(minutes("AAA"))
    bars = P.offset_bars(md, S, 0)["AAA"]
    assert len(bars) == S.n_slots and list(bars.ts[:2]) == [S.open_epoch, S.open_epoch + 300]
    j = np.arange(5)
    assert bars.o[0] == pytest.approx(100 - 0.005) and bars.c[0] == pytest.approx(100 + 4 / 100)
    assert bars.h[0] == pytest.approx(100 + 4 / 100 + 0.02) and bars.l[0] == pytest.approx(100 - 0.03)
    assert bars.v[0] == int((j + 1).sum()) and bars.v.dtype == np.int64


@pytest.mark.parametrize("o", [1, 2, 4])
def test_offset_bars_fold_the_first_minutes_and_cut_the_last_bar(o):
    bars = P.offset_bars(P.pack_minutes(minutes("AAA")), S, o)["AAA"]
    n = S.n_slots * 5
    assert len(bars) == S.n_slots                              # same slots, grid stamps
    assert np.array_equal(bars.ts, S.open_epoch + 300 * np.arange(S.n_slots))
    assert bars.v[0] == sum(range(1, 5 + o + 1))               # slot 0: the first 5 + o minutes
    assert bars.c[0] == pytest.approx(100 + (5 + o - 1) / 100)
    assert bars.v[-1] == sum(range(n - (5 - o) + 1, n + 1))    # the last slot: only the last 5 - o minutes
    assert bars.o[1] == pytest.approx(100 + (5 + o) / 100 - 0.005)
    assert P.real_time(S, o, 0) == S.open_epoch + 300 + 60 * o


def test_offset_bars_missing_minutes_and_outside_rows():
    # minutes 5..9 all missing (slot 1 at offset 0 has no bar), minute 12 missing, a pre-open and an after-close row
    md = P.pack_minutes(minutes("AAA", skip={5, 6, 7, 8, 9, 12}, extra=[-3, S.n_slots * 5 + 2]))
    b0 = P.offset_bars(md, S, 0)["AAA"]
    assert S.open_epoch + 300 not in set(b0.ts) and len(b0) == S.n_slots - 1
    k2 = list(b0.ts).index(S.open_epoch + 600)
    assert b0.v[k2] == 11 + 12 + 14 + 15                         # minutes 10, 11, 13, 14
    b1 = P.offset_bars(md, S, 1)["AAA"]                         # slot 1 now holds minutes 6..10: only minute 10
    k1 = list(b1.ts).index(S.open_epoch + 300)
    assert b1.v[k1] == 11 and b1.o[k1] == pytest.approx(100.1 - 0.005)
    assert b1.ts.min() == S.open_epoch and b1.ts.max() < S.close_epoch


def test_pack_minutes_sorts_dedupes_and_roundtrips(tmp_path):
    ts = np.array([S.open_epoch + 60, S.open_epoch, S.open_epoch + 60])
    md = P.pack_minutes({"B": (ts, [1, 2, 3], [1, 2, 3], [1, 2, 3], [1, 2, 3], [1, 2, 3]),
                         "A": (ts[:1], [5], [5], [5], [5], [5]), "EMPTY": (np.zeros(0),) * 6})
    assert list(md.symbols) == ["A", "B"] and list(md.starts) == [0, 1, 3]
    assert list(md.ts[md.rows("B")]) == [S.open_epoch, S.open_epoch + 60] and md.c[md.rows("B")][1] == 3
    P.save_minutes(tmp_path / "x.npz", md)
    back = P.load_minutes(tmp_path / "x.npz")
    assert list(back.symbols) == ["A", "B"] and np.array_equal(back.c, md.c) and md.rows("C") is None


def test_close_matrix_fills_and_rel_return():
    md = P.pack_minutes({**minutes("AAA", skip={3, 4}), **minutes("SPY")})
    rows, m = P.close_matrix(md, S, {"AAA", "SPY", "ZZZ"})
    assert set(rows) == {"AAA", "SPY"} and m.shape == (2, S.n_slots * 5)
    assert m[rows["AAA"], 4] == m[rows["AAA"], 2]                # forward-filled
    t = S.open_epoch + 600
    r = P.rel_return(rows, m, S, "AAA", 0.0, -1, t, t + 300)
    assert r == pytest.approx(-math.log((100 + 14 / 100) / (100 + 9 / 100)))
    assert P.rel_return(rows, m, S, "AAA", 1.0, 1, t, t + 300) == pytest.approx(0.0)
    assert math.isnan(P.rel_return(rows, m, S, "AAA", 1.0, 1, S.close_epoch - 60, S.close_epoch + 1800))


# ---------------------------------------------------------------- pre-registered rules
def ent(off, t_min, *, sym="AAA", d=1, x_min=None, session="2026-12-01", r30=None, **r):
    T = 1_000_000 + 60 * t_min
    out = {"offset": off, "sym": sym, "dir": d, "session": session, "T": T,
           "X": T + 60 * (x_min if x_min is not None else 15)}
    out["r"] = {"f30": r30, **r}
    return out


def test_clusters_link_15_minutes_or_until_exit():
    # exits 15 minutes after entry unless given: 0 -> 15 (at the 15-minute edge) -> 30 (exit at 70) -> 60 (via that
    # exit); 76 > 75 (60's exit) starts a new cluster, 92 > 76 + 15 another; other direction / symbol apart
    es = [ent(0, 0), ent(1, 15), ent(2, 30, x_min=40), ent(3, 60), ent(4, 76),
          ent(0, 92), ent(1, 0, d=-1), ent(2, 0, sym="BBB")]
    cls = P.clusters(es)
    sizes = sorted(len(c) for c in cls)
    assert len(cls) == 5 and sizes == [1, 1, 1, 1, 4]
    assert [e["offset"] for e in max(cls, key=len)] == [0, 1, 2, 3]
    big = max(cls, key=len)
    assert [e["offset"] for e in big] == [0, 1, 2, 3]


def test_consensus_takes_the_third_distinct_offsets_first_entry():
    c = [ent(2, 0), ent(2, 3), ent(4, 5), ent(0, 7), ent(1, 9)]
    [row] = P.consensus([c], 3)
    assert row["offset"] == 0 and row["T"] == 1_000_000 + 7 * 60 and row["fixed"]["offset"] == 0
    assert P.consensus([c[:3]], 3) == []                     # offsets {2, 4} only: re-entries do not count
    [k2] = P.consensus([c], 2)
    assert k2["offset"] == 4 and P.consensus([c], 2)[0]["fixed"]["T"] == 1_000_000 + 7 * 60
    no_fixed = P.consensus([[ent(1, 0), ent(2, 1), ent(3, 2)]], 3)
    assert no_fixed[0]["fixed"] is None
    assert [e["offset"] for e in P.single_offset([[ent(3, 5), ent(3, 1)], c])] == [3]


def test_consensus_flap_and_halves():
    rows = [ent(0, 0, x_min=20), ent(0, 40, x_min=20), ent(0, 200, x_min=5), ent(0, 0, sym="BBB", x_min=30)]
    # re-entry 20 minutes after the previous exit (<= 30) + one exit after 5 minutes (<= 10) = 2 of 4
    assert P.consensus_flap(rows) == pytest.approx(0.5)
    assert P.consensus_flap([]) is None
    a, b = P.halves(["d1", "d2", "d3", "d4", "d5"])
    assert a == {"d1", "d2"} and b == {"d3", "d4", "d5"}


def _events(*, cons_good=True, n=70, single_prec=0.2, unconf_prec=0.43, early=0.05):
    """Synthetic scored events: two halves of 10 sessions; every cluster an exact recipe."""
    days = [f"2026-11-{i:02d}" for i in range(1, 21)]
    entries, heats = [], []
    for h, part in enumerate((days[:10], days[10:])):
        for i in range(n):
            d = part[i % 10]
            good = (i % 10) < (7 if cons_good else 3)
            fixed_good = (i % 10) < 5
            base = 60 * i
            r_fixed = 0.002 if fixed_good else -0.002
            entries.append(ent(0, base, sym=f"S{i}", session=d, r30=r_fixed, f3=r_fixed * early, pre3=0.001))
            entries.append(ent(1, base + 1, sym=f"S{i}", session=d, r30=0.0))
            entries.append(ent(2, base + 2, sym=f"S{i}", session=d, r30=0.003 if good else -0.001))
            heats.append({"offset": 0, "sym": f"S{i}", "dir": 1, "session": d, "T": 1, "confirmed": True,
                          "r": {"f30": r_fixed}})
        for i in range(30):
            d = part[i % 10]
            entries.append(ent(3, 10_000 + 60 * i, sym=f"X{i}", session=d,
                               r30=0.001 if i < single_prec * 30 else -0.001))
            hit = (i / 30) < unconf_prec
            heats.append({"offset": 0, "sym": f"H{i}", "dir": 1, "session": d, "T": 1, "confirmed": False,
                          "r": {"f30": 0.001 if hit else -0.001}})
    return {"scored": days, "entries": entries, "heats": heats}


def test_evaluate_pass_fail_and_not_enough_data():
    res = P.evaluate(_events())
    assert res["h1"]["verdict"] == "PASS", res["h1"]
    assert res["h1"]["timing"]["mean"] == pytest.approx(2.0) and res["h1"]["entries_per_day"] == pytest.approx(7.0)
    assert res["h2"]["verdict"] == "PASS"
    assert res["h4"]["verdict"] == "PASS" and res["h4"]["halves"]["first"]["share"] == pytest.approx(0.05)
    assert res["exploratory"]["offsets_hist"][3] == 140 and res["exploratory"]["offsets_hist"][1] == 60
    assert res["h3"]["verdict"] == "PASS" and res["h3"]["halves"]["first"]["gap_pts"] == pytest.approx(-2.0)

    assert P.evaluate(_events(cons_good=False))["h1"]["verdict"] == "FAIL"
    assert P.evaluate(_events(n=30))["h1"]["verdict"] == "NOT ENOUGH DATA"     # 30 < 40 per half
    assert P.evaluate(_events(single_prec=0.5))["h2"]["verdict"] == "FAIL"
    assert P.evaluate(_events(early=0.2))["h4"]["verdict"] == "FAIL"
    ev = _events()
    ev["entries"] = [e for e in ev["entries"] if not (e["offset"] == 3 and e["session"] >= "2026-11-11"
                                                       and int(e["sym"][1:]) < 15)]
    assert P.evaluate(ev)["h2"]["verdict"] == "NOT ENOUGH DATA"                 # 15 < 20 in the second half


def test_h1_needs_target_entries_and_flap():
    ev = _events()
    # every consensus entry re-entered: the same clusters again 20 minutes after each exit -> flap far above 6%
    more = []
    for e in ev["entries"]:
        if e["offset"] in (0, 1, 2):
            more.append({**e, "T": e["T"] + 60 * 31, "X": e["X"] + 60 * 31})
    ev["entries"] += more
    assert P.evaluate(ev)["h1"]["flap"] > 0.06 and P.evaluate(ev)["h1"]["verdict"] == "FAIL"


def test_h3_rule():
    # heating overall 48% vs entries 50% (gap -2 pts) and never-confirmed 43%: PASS above; 50% never-confirmed: FAIL
    assert P.evaluate(_events(unconf_prec=0.5))["h3"]["verdict"] == "FAIL"
    few = _events()
    few["heats"] = [h for h in few["heats"] if h["confirmed"] or h["sym"] < "H2"]
    assert P.evaluate(few)["h3"]["verdict"] == "NOT ENOUGH DATA"


def test_pacer_spaces_request_starts_across_threads():
    from concurrent.futures import ThreadPoolExecutor
    clock = FakeClock(0.0)
    pacer = P.Pacer(3.0, clock, clock.sleep)
    with ThreadPoolExecutor(3) as ex:
        list(ex.map(lambda _: pacer.wait(), range(30)))
    s = sorted(pacer.slots)
    assert len(s) == 30 and all(b - a >= 1 / 3 - 1e-9 for a, b in zip(s, s[1:])) and clock.t >= 29 / 3 - 1e-9


# ---------------------------------------------------------------- fetch on a fake transport
class FakeClock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(0.0, s)


def fmp_rows(sym: str, s) -> list[dict]:
    out = []
    for j in range(s.n_slots * 5 - 1, -1, -1):          # FMP: newest first, ET wall clock
        t = datetime.fromtimestamp(s.open_epoch + 60 * j, ET).strftime("%Y-%m-%d %H:%M:%S")
        out.append({"date": t, "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0 + j / 1000, "volume": 100})
    return out


class FakeFMP:
    def __init__(self, clock: FakeClock, *, history_from: date | None = None, empty: set[str] = frozenset(),
                 fail: dict[str, int] | None = None, raise_key: bool = False) -> None:
        self.clock, self.history_from, self.empty = clock, history_from, empty
        self.fail = dict(fail or {})
        self.calls: list[tuple[float, str, dict]] = []
        self.raise_key = raise_key

    def fmp(self, path: str, params: dict, timeout: float):
        self.calls.append((self.clock(), path, dict(params)))
        sym = path.rsplit("/", 1)[1]
        if self.raise_key:
            raise RuntimeError(f"connection reset while sending apikey={KEY}")
        if sym in self.fail and self.fail[sym] > 0:
            self.fail[sym] -= 1
            return 503, None
        if "historical-price-full" in path:
            syms = sym.split(",")
            items = [{"symbol": x, "historical": [{"date": "2026-11-20", "open": 1, "high": 1, "low": 1, "close": 1,
                                                   "volume": 5}]} for x in syms]
            return 200, ({"historicalStockList": items} if len(items) > 1 else items[0])
        if sym in self.empty:
            return 200, []
        a, b = date.fromisoformat(params["from"]), date.fromisoformat(params["to"])
        rows = []
        d = b
        while d >= a:
            s = session_for(d)
            if s is not None and (self.history_from is None or d >= self.history_from):
                rows += fmp_rows(sym, s)
            d = date.fromordinal(d.toordinal() - 1)
        return 200, rows


EVENING = datetime(2026, 12, 9, 22, 0, tzinfo=UTC).timestamp()        # 17:00 ET
IN_SESSION = datetime(2026, 12, 9, 16, 0, tzinfo=UTC).timestamp()     # 11:00 ET


@pytest.fixture
def small_universe(monkeypatch):
    monkeypatch.setattr(P, "universe_symbols", lambda: ["SPY", "AAA", "BBB", "CCC"])


def fetch(cache, clock, tx, **kw):
    return P.stage_fetch(cache, tx=tx, key=KEY, clock=clock, mono=clock, sleep=clock.sleep,
                         **{"n_scored": 4, "seed": 2, "workers": 1, **kw})


def test_fetch_plan_rate_resume_and_no_key_in_output(tmp_path, small_universe, capsys):
    clock = FakeClock(EVENING)
    tx = FakeFMP(clock, empty={"CCC"})
    cache = P.Cache(tmp_path / "phase-study")
    out = fetch(cache, clock, tx)
    plan = cache.plan()
    assert plan["sessions"][-1] == "2026-12-09" and len(plan["sessions"]) == 6 and plan["scored"] == plan["sessions"][2:]
    n_req = 1 + len(plan["windows"]) * 4                         # one daily batch + every symbol per window
    assert out["requests"] == n_req == len(tx.calls)
    starts = sorted(t for t, _, _ in tx.calls)
    assert all(b - a >= 1 / 3 - 1e-6 for a, b in zip(starts, starts[1:]))     # <= 3 requests a second
    assert all(cache.minute(d).exists() for d in plan["sessions"])
    md = P.load_minutes(cache.minute(plan["sessions"][0]))
    assert list(md.symbols) == ["AAA", "BBB", "SPY"]           # CCC answered empty: tolerated, absent
    w = cache.windows()
    assert all(v["status"] == "done" and v["empty"] == ["CCC"] for v in w.values())
    assert P.fetch_complete(cache)
    # resumable: nothing left to request
    again = fetch(cache, clock, tx)
    assert again["requests"] == 0 and len(tx.calls) == n_req
    printed = capsys.readouterr().out
    assert KEY not in printed and "apikey" not in printed and "http" not in printed
    for p in cache.root.rglob("*"):
        if p.is_file() and p.suffix != ".npz":
            data = gzip.decompress(p.read_bytes()) if p.suffix == ".gz" else p.read_bytes()
            assert KEY.encode() not in data
        assert not p.name.endswith(".jsonl.gz") and not p.name.endswith(".tmp-hk")   # housekeeping's names


def test_fetch_budget_stops_cleanly_and_resumes(tmp_path, small_universe):
    clock = FakeClock(EVENING)
    tx = FakeFMP(clock)
    cache = P.Cache(tmp_path / "phase-study")
    with pytest.raises(P.Stop, match="budget"):
        fetch(cache, clock, tx, budget=6)
    assert len(tx.calls) == 6
    w = cache.windows()
    assert 0 < len(w) < len(cache.plan()["windows"])
    out = fetch(cache, clock, tx)
    assert P.fetch_complete(cache)
    n_req = 1 + 4 * len(cache.plan()["windows"])
    assert out["requests"] == n_req - 5 and len(tx.calls) == 6 + out["requests"]   # window 2 redone from SPY
    assert sum("historical-price-full" in c[1] for c in tx.calls) == 1              # the daily bars once


def test_fetch_session_guard_and_force(tmp_path, small_universe, capsys):
    clock = FakeClock(IN_SESSION)
    tx = FakeFMP(clock)
    cache = P.Cache(tmp_path / "phase-study")
    with pytest.raises(P.Stop, match="regular session"):
        fetch(cache, clock, tx)
    assert tx.calls == [] and cache.plan() is None
    ok, why = P.preflight(cache, IN_SESSION)
    assert not ok and "16:15 ET" in why
    fetch(cache, clock, tx, force=True)
    assert P.fetch_complete(cache)
    # a fetch that runs into the session pauses at the next request
    clock2 = FakeClock(datetime(2026, 12, 9, 14, 20, tzinfo=UTC).timestamp() - 2)    # 09:19:58 ET
    cache2 = P.Cache(tmp_path / "other" / "phase-study")
    with pytest.raises(P.Stop, match="paused"):
        fetch(cache2, clock2, FakeFMP(clock2))
    assert P.session_near(datetime(2026, 12, 9, 21, 14, tzinfo=UTC).timestamp())        # 16:14 ET
    assert not P.session_near(datetime(2026, 12, 9, 21, 16, tzinfo=UTC).timestamp())    # 16:16 ET
    assert not P.session_near(datetime(2026, 12, 12, 16, 0, tzinfo=UTC).timestamp())    # Saturday


def test_fetch_history_end_failures_and_bad_key(tmp_path, small_universe, capsys):
    clock = FakeClock(EVENING)
    plan = None
    tx = FakeFMP(clock, history_from=date(2026, 12, 7), fail={"BBB": 1})    # BBB fails once, then answers
    cache = P.Cache(tmp_path / "phase-study")
    fetch(cache, clock, tx)
    plan = cache.plan()
    w = cache.windows()
    assert any(v["status"] == "no_history" for v in w.values()) and P.fetch_complete(cache)
    assert not any(cache.minute(d).exists() for d in plan["sessions"] if d < "2026-12-07")
    assert all(cache.minute(d).exists() for d in plan["sessions"] if d >= "2026-12-07")
    assert "BBB" in P.load_minutes(cache.minute("2026-12-08")).symbols                  # the retry answered
    st = "\n".join(P.render_status(cache))
    assert "beyond FMP's history" in st and "reaches back to 2026-12-07" in st
    inv = P.session_inventory(cache)
    assert inv["dropped"]["2026-12-04"] == "no data" and inv["scored"] == ["2026-12-09"]
    assert inv["dropped"]["2026-12-08"] == "only 1 earlier sessions for baselines"
    # a bad key stops at once; an exception quoting the key is masked
    c2 = P.Cache(tmp_path / "b" / "phase-study")
    tx2 = FakeFMP(clock, fail={})
    tx2.fmp = lambda path, params, timeout: (401, None)
    with pytest.raises(P.Stop, match="HTTP 401"):
        fetch(c2, clock, tx2)
    c3 = P.Cache(tmp_path / "c" / "phase-study")
    with pytest.raises(P.Stop):
        fetch(c3, clock, FakeFMP(clock, raise_key=True))
    printed = capsys.readouterr().out
    assert KEY not in printed and "***" in printed
    assert P.mask(f"x {KEY} y", KEY) == "x *** y"


def test_fetch_refuses_without_key_and_rate_above_three(tmp_path):
    cache = P.Cache(tmp_path / "phase-study")
    with pytest.raises(P.Stop, match="FMP_API_KEY"):
        P.stage_fetch(cache, tx=object(), key="", clock=lambda: EVENING)
    with pytest.raises(ValueError):
        P.Pacer(3.5)


# ---------------------------------------------------------------- the real engine, unchanged
@pytest.fixture(scope="module")
def market():
    from tests.radar.test_replay import DAYS, SPEC, dip, racer
    from tests.radar.test_baselines import synth_market
    replay = [d.day.isoformat() for d in DAYS[20:]]
    custom = {(replay[0], "RUN"): racer(), (replay[1], "DIP"): dip(), (replay[2], "RUN"): racer(start=40)}
    bars, daily = synth_market(DAYS, SPEC, custom=custom)
    return bars, daily, replay


def to_minutes(b: Bars) -> tuple:
    """5 one-minute bars per 5-minute bar whose sums give the bar back exactly."""
    n = len(b)
    ts = (b.ts[:, None] + 60 * np.arange(5)).ravel()
    o = np.column_stack([b.o] + [b.c] * 4).ravel()
    h = np.column_stack([b.h] + [b.c] * 4).ravel()
    lo = np.column_stack([b.l] + [b.c] * 4).ravel()
    c = np.column_stack([b.c] * 5).ravel()
    v = np.column_stack([b.v - 4 * (b.v // 5)] + [b.v // 5] * 4).ravel().astype(float)
    assert len(ts) == 5 * n
    return ts, o, h, lo, c, v


def write_cache(root: Path, bars: dict, daily: dict, scored: list[str]) -> P.Cache:
    cache = P.Cache(root)
    cache.init()
    for d, day in bars.items():
        P.save_minutes(cache.minute(d), P.pack_minutes({s: to_minutes(b) for s, b in day.items()}))
    with gzip.open(cache.daily_path, "wt") as fh:
        fh.write("symbol,date,open,high,low,close,adjclose,volume\n")
        for s, x in daily.items():
            for i in range(len(x.day)):
                fh.write(f"{s},{x.day[i]},{float(x.o[i])!r},{float(x.h[i])!r},{float(x.l[i])!r},{float(x.c[i])!r},"
                         f"{float(x.c[i])!r},{int(x.v[i])}\n")
    P._write_json(cache.plan_path, {"version": P.STUDY_VERSION, "source": "import", "created_at": "t",
                                    "sessions": sorted(bars), "scored": scored, "seed": P.SEED, "symbols": [],
                                    "windows": []})
    return cache


def test_offset_zero_from_minutes_reproduces_the_replay_card(tmp_path, market):
    from radar.replay import run
    bars, daily, replay = market
    cache = write_cache(tmp_path / "phase-study", bars, daily, replay)
    meta = tmp_path / "meta.csv"
    meta.write_text("symbol,name,sector,is_etf\n")
    out = P.stage_run(cache, force=True, meta_path=meta)
    assert out["scored"] == 3 and P.run_complete(cache)
    card = run(bars, daily, PARAMS, replay, baselines=False)["rec"]
    mine = P._read_json(cache.offset_result(0))["card"]
    for k in ("entries", "prec15", "prec30", "prec60", "mean_f30_bp", "flap_rate", "dwell_bars", "exit_reasons",
              "concurrency", "hold30"):
        assert mine[k] == card[k], k
    assert mine["entries"] >= 3
    ev = P._read_json(cache.events_path)
    e0 = [e for e in ev["entries"] if e["offset"] == 0]
    assert len(e0) == card["entries"] and all(e["r"]["f30"] is not None for e in e0 if e["entry_k"] < 60)
    assert {e["offset"] for e in ev["entries"]} <= set(P.OFFSETS) and ev["heats"]
    # resumable: a second run does nothing
    assert P.stage_run(cache, force=True, meta_path=meta)["scored"] == 3
    report = P.render_report(cache)
    assert len(report) <= 80 and any("H1 VERDICT: NOT ENOUGH DATA" in x for x in report)
    assert any(x.startswith("## Exploratory") for x in report)


def test_prepare_day_and_simulate_day_equal_replays(market):
    from radar.replay import _prepare, simulate
    bars, daily, replay = market
    d = replay[1]
    [ref] = _prepare(bars, daily, PARAMS, [d], {})
    past = [x for x in sorted(bars) if x < d][-P.HISTORY:]
    compact = {x: {s: (b.ts, b.c, b.v) for s, b in bars[x].items()} for x in past}
    mine = P.prepare_day(d, past, lambda x: frozenset(bars[x]), lambda x: compact[x], bars[d], daily, PARAMS, {})
    assert mine.pack.to_json() == ref.pack.to_json()
    assert np.array_equal(mine.grid.c, ref.grid.c, equal_nan=True) and mine.row == ref.row and mine.spy == ref.spy
    a, _, heats = P.simulate_day(mine, PARAMS)
    b, _ = simulate([ref], PARAMS)
    strip = lambda e: {k: v for k, v in e.items() if k not in ("day", "heated")}   # noqa: E731
    assert [strip(e) for e in a] == [strip(e) for e in b] and a
    assert all(set(h) >= {"sym", "dir", "heat_k", "confirmed"} for h in heats)


def test_load_daily_equals_replays_loader(tmp_path):
    from radar.replay import load_daily_csv
    p = tmp_path / "d.csv"
    p.write_text("symbol,date,open,high,low,close,adjclose,volume\nB,2026-01-02,1,2,0.5,1.5,1.5,10\n"
                 "A,2026-01-03,,2,1,1.7,1.7,\nA,2026-01-02,1,2,1,,1,5\nA,2026-01-01,1,2,1,1.2,1.2,7\n")
    a, b = P.load_daily(str(p)), load_daily_csv(str(p))
    assert list(a) == list(b) == ["A", "B"]
    for s in a:
        for f in ("day", "o", "h", "l", "c", "v"):
            assert np.array_equal(getattr(a[s], f), getattr(b[s], f), equal_nan=True), (s, f)
            assert getattr(a[s], f).dtype == getattr(b[s], f).dtype


def test_params_are_the_preregistered_ones(monkeypatch):
    assert P._check_params() is PARAMS
    monkeypatch.setitem(PARAMS, "params_version", "radar-sm-9")
    with pytest.raises(P.Stop):
        P._check_params()


# ---------------------------------------------------------------- read-only guarantees
def test_no_store_and_no_database():
    src = (BACKEND / "radar" / "tools" / "phase_study.py").read_text()
    for banned in ("radar.store", "import store", "sqlalchemy", "asyncpg", "psycopg", 'environ.get("DATABASE_URL"',
                   'environ["DATABASE_URL"]', "getenv(\"DATABASE_URL"):
        assert banned not in src, banned
    code = ("import sys, socket\n"
            "def no(*a, **k): raise AssertionError('network or database connection')\n"
            "socket.socket.connect = no\n"
            "import radar.tools.phase_study as P\n"
            "P.main(['status', '--dir', sys.argv[1]])\n"
            "P.main(['report', '--dir', sys.argv[1]])\n"
            "bad = [m for m in sys.modules if m == 'radar.store' or m.split('.')[0] in "
            "('sqlalchemy', 'asyncpg', 'psycopg2', 'psycopg')]\n"
            "assert not bad, bad\n")
    env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
    r = subprocess.run([sys.executable, "-c", code, "/nonexistent/phase-study"], cwd=BACKEND, env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr


def test_fetch_and_run_open_no_connection(tmp_path, small_universe, market, monkeypatch):
    import socket
    import sqlite3

    def no(*a, **k):
        raise AssertionError("connection attempted")
    monkeypatch.setattr(socket.socket, "connect", no)
    monkeypatch.setattr(sqlite3, "connect", no)
    clock = FakeClock(EVENING)
    fetch(P.Cache(tmp_path / "f" / "phase-study"), clock, FakeFMP(clock))
    bars, daily, replay = market
    cache = write_cache(tmp_path / "r" / "phase-study", bars, daily, replay)
    meta = tmp_path / "meta.csv"
    meta.write_text("symbol,name,sector,is_etf\n")
    P.stage_run(cache, force=True, meta_path=meta)
    assert P.run_complete(cache)


# ---------------------------------------------------------------- status / clean
def test_status_and_clean_safety(tmp_path):
    assert "nothing cached" in "\n".join(P.render_status(P.Cache(tmp_path / "none")))
    other = tmp_path / "phase-study"
    other.mkdir()
    (other / "keep.txt").write_text("x")
    with pytest.raises(P.Stop, match="marker"):
        P.stage_clean(P.Cache(other))                         # right name, no marker: refused
    stranger = tmp_path / "data"
    stranger.mkdir()
    with pytest.raises(P.Stop, match="not a phase-study cache"):
        P.stage_clean(P.Cache(stranger))
    assert (other / "keep.txt").exists() and stranger.exists()
    cache = P.Cache(tmp_path / "x" / "phase-study")
    cache.init()
    cache.set_state(status="running", stage="fetch")
    fh = open(cache.lock_path, "a+")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)            # another process holds the lock
    try:
        assert cache.locked_by_other()
        assert "running" in "\n".join(P.render_status(cache))
        with pytest.raises(P.Stop, match="running"):
            P.stage_clean(cache)
        with pytest.raises(P.Stop, match="another"):
            with cache.lock():
                pass
        assert not P.preflight(cache, EVENING)[0]
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
    assert "interrupted" in "\n".join(P.render_status(cache))   # state says running, nobody holds the lock
    assert "deleted" in P.stage_clean(cache) and not cache.root.exists()
    assert P.DEFAULT_DIR.endswith("/phase-study") and not P.DEFAULT_DIR.startswith("/app")


def test_cli_status_report_and_preflight(tmp_path, capsys, monkeypatch):
    d = str(tmp_path / "phase-study")
    assert P.main(["status", "--dir", d]) == 0
    assert P.main(["report", "--dir", d]) == 0
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    monkeypatch.setattr(P, "session_near", lambda now: False)
    assert P.main(["preflight", "--dir", d]) == 3
    assert "FMP_API_KEY" in capsys.readouterr().out
    monkeypatch.setenv("FMP_API_KEY", KEY)
    assert P.main(["preflight", "--dir", d]) == 0
    monkeypatch.setattr(P, "session_near", lambda now: True)
    assert P.main(["preflight", "--dir", d]) == 3
    assert KEY not in capsys.readouterr().out


# ---------------------------------------------------------------- deploy requests
def test_phase_study_requests_are_fixed_and_unknown_ones_are_refused():
    script = (ROOT / "scripts" / "deploy.sh").read_text()
    requests = [x.strip() for x in re.search(r"^\s*(auto \|[^)]*)\) ;;", script, re.M).group(1).split("|")]
    workflow = (ROOT / ".github" / "workflows" / "deploy.yml").read_text()
    options = [x.strip() for x in re.search(r"options: \[([^\]]*)\]", workflow).group(1).split(",")]
    assert {"radar-phase-study", "radar-phase-report"} <= set(requests) and options == requests
    start = script.split('if [ "$want" = radar-phase-study ]; then', 1)[1].split("\n  fi\n", 1)[0]
    assert "python -m radar.tools.phase_study preflight" in start
    assert "docker compose exec -d" in start and "env -u DATABASE_URL" in start
    assert "python -m radar.tools.phase_study auto --log" in start
    report = script.split('if [ "$want" = radar-phase-report ]; then', 1)[1].split("\n  fi\n", 1)[0]
    assert "python -m radar.tools.phase_study report" in report and "exit 0" in report
    for branch in (start, report):
        assert "git pull" not in branch and "build" not in branch and "while" not in branch and "for " not in branch
    docs = (ROOT / "docs" / "deploy.md").read_text()
    assert "radar-phase-study" in docs and "radar-phase-report" in docs
    if shutil.which("bash"):
        assert subprocess.run(["bash", "-n", str(ROOT / "scripts" / "deploy.sh")]).returncode == 0
        for bad in ("x; rm -rf y", "radar-phase-study; ls", "radar-phase-report x", "radar-phase"):
            r = subprocess.run(["bash", str(ROOT / "scripts" / "deploy.sh")],
                               env={**os.environ, "SSH_ORIGINAL_COMMAND": bad}, capture_output=True, text=True,
                               timeout=30)
            assert r.returncode == 2 and "unknown request" in r.stderr
