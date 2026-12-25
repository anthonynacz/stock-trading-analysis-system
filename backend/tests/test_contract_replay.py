"""services/contract_replay.py: the picks, the stops, the credit guard, and a simulated market with a known answer."""
import math
import random
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, insert

from db.models import QuantDailyBar, Recommendation, SuggestedOption
from radar import calendar_nyse as nyse
from services import contract_replay as cr

REPO = Path(__file__).resolve().parents[2]
D0 = date(2026, 6, 1)
NIGHT = datetime(2026, 12, 26, 12, 0, tzinfo=nyse.ET)


def row(days=28, side="C", k=100.0, bid=4.8, ask=5.0, oi=1000, iv=0.4):
    return [(D0 + timedelta(days=days)).isoformat(), side, k, bid, ask, oi, iv]


def pick(*rows, arm="rule", side="C", catalyst=None):
    c = cr.pick({"spot": 100.0, "rows": list(rows)}, side, catalyst, D0, arm)
    return c and (c["k"], (c["exp"] - D0).days)


def test_rule_applies_the_live_filters():
    assert pick(row()) == (100.0, 28)
    for bad in (row(days=40), row(k=104.0), row(k=97.0), row(bid=10.0, ask=10.4), row(oi=400), row(bid=4.0), row(bid=0),
                row(side="P"), row(bid=5.2)):
        assert pick(bad) is None
    assert pick(row(k=102.0), row(k=99.0), row(k=100.0)) == (99.0, 28)             # the highest delta
    assert pick(row(days=16), catalyst="PT_CHANGE") == (100.0, 16)


def test_the_other_arms():
    assert pick(row(), row(days=60, oi=150), arm="longer") == (100.0, 60)
    assert pick(row(), row(k=94.0, bid=8.0, ask=8.4, oi=150), row(k=80.0, bid=9.0, ask=9.4), arm="deeper") == (94.0, 28)
    c = cr.pick({"spot": 100.0, "rows": [row()]}, "C", None, D0, "rule")
    assert cr.opposite({"rows": [row(), row(side="P", bid=4.4, ask=4.6)]}, c)["ask"] == 4.6
    assert cr.opposite({"rows": [row(), row(side="P", bid=0)]}, c) is None


def test_every_third_session_on_a_slot_per_name():
    days = [s.day for s in nyse.next_sessions(D0, 12)]
    recs = [{"ticker": t, "entry": d} for d in days for t in ("AA", "BB", "CC", "DD", "EE", "FF")]
    got = cr.thin(recs)
    assert len(got) == 24 and {r["entry"] for r in got} == set(days)                # evenly spread
    aa = [days.index(r["entry"]) for r in got if r["ticker"] == "AA"]
    assert [b - a for a, b in zip(aa, aa[1:])] == [3, 3, 3]
    assert cr.thin([]) == [] and cr.next_session(date(2026, 7, 2)) == date(2026, 7, 6)    # holiday and weekend


def look(v, op=None, lo=None):
    return {"v": v, "op": op, "lo": lo}


def test_intraday_stop_estimate():
    f = cr.trail_day
    assert f([look(6, 5.5, 5), look(7, 6, 5)], 5, .2) == 7
    assert f([look(6, 5.5, 3.9)], 5, .2) == 4.0                                     # touched during the day, closed higher
    assert f([look(6, 3.0, 2.9)], 5, .2) == 3.0                                     # opened below it
    assert f([look(10, 5, 5), look(9, 9.5, 7.9)], 5, .2) == 8.0                     # follows the best close
    c = {"k": 100.0, "s": "P", "exp": D0 + timedelta(days=30)}
    x = cr.reprice({"v": 5.0, "spot": 50.0}, {**c, "k": 50.0}, D0, (100, 104, 98, 100), 0.4)    # bar at twice the feed's price
    assert x["op"] == pytest.approx(5.0) and x["lo"] < 5.0


def test_black_scholes():
    assert cr.bs(100, 100, 1, 0.2, "C") == pytest.approx(10.186, abs=0.01)          # r = 4.5%
    assert cr.bs(100, 100, 1, 0.2, "C") - cr.bs(100, 100, 1, 0.2, "P") == pytest.approx(100 - 100 * math.exp(-0.045))
    assert cr.bs(100, 110, 0, 0.2, "P") == 10


def test_trade_by_hand():
    exp = date(2026, 7, 2)
    days = cr.sessions(D0, exp)
    c, r = {"exp": exp, "s": "C", "k": 100.0}, {"entry": D0, "side": "C", "id": 1}
    v = dict.fromkeys(days, 5.0) | {days[5]: 6.0, days[8]: 3.0, days[10]: 7.5}
    s = [[d.isoformat(), v[d], v[d] + .2, 101.0, 0.4] for d in days]
    s[-1][1] = 0                                                                    # no bid on expiry day: intrinsic
    x = cr.trade(s, c, r, 5.0, date(2026, 12, 26), {})
    assert x["short"] == pytest.approx(0.2) and x["hold"] == pytest.approx(0.5) and x["expiry"] == pytest.approx(-0.8)
    assert x["week"] == 0 and x["stop20%"] == pytest.approx(-0.4) and x["hit40%"] and x["day20%"] is None
    assert cr.trade(s, c, r, 5.0, days[10], {}) == "not over yet"
    assert cr.trade(s[:9], c, r, 5.0, date(2026, 12, 26), {}) == "no quote at the exit"
    assert cr.trade([], c, r, 5.0, date(2026, 12, 26), {}) == "not quoted at the entry"
    assert cr.trade(s, c, r, None, date(2026, 12, 26), {})["hold"] == pytest.approx(7.5 / 5.2 - 1)
    split = [q[:3] + [q[3] / (10 if i > 6 else 1)] + q[4:] for i, q in enumerate(s)]
    assert cr.trade(split, c, r, 5.0, date(2026, 12, 26), {}) == "a split"


def test_judge_both_ways():
    d = {D0 + timedelta(days=i): (0.1 if i % 2 else 0.06) for i in range(80)}
    assert cr.judge(d, 10)["verdict"] == "YES" and cr.judge(d, 10)["strict"]
    assert cr.judge({k: -v for k, v in d.items()}, 10)["verdict"] == "NO"
    assert cr.judge(dict(list(d.items())[:50]), 10)["verdict"] == "NOT ENOUGH DATA"
    assert cr.judge({k: (v if i < 40 else -v) for i, (k, v) in enumerate(d.items())}, 10)["verdict"] == "NOT SHOWN"
    assert cr.judge({}, 10)["verdict"] == "NOT ENOUGH DATA"


# ── A simulated market ───────────────────────────────────────────────────────

class Market:
    """10 stocks with constant vol 40%; quotes are Black-Scholes at that vol, 4% wide. `edge`: daily drift in the
    direction of the recommendation (even names are bought, odd ones sold)."""

    def __init__(self, edge, names=10):
        rng = random.Random(7)
        self.days = cr.sessions(date(2026, 4, 1), date(2026, 12, 24))
        self.names = [f"T{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(names)]
        self.px, self.calls = {}, []
        for i, n in enumerate(self.names):
            p, sign = 100.0, 1 if i % 2 == 0 else -1
            for d in self.days:
                p *= math.exp(rng.gauss(edge * sign, 0.4 / math.sqrt(252)))
                self.px[(n, d)] = p
        self.remaining = 90_000

    def quote(self, n, d, exp, s, k):
        m = cr.bs(self.px[(n, d)], k, (exp - d).days / 365, 0.4, s)
        return round(m * 0.98, 2), round(m * 1.02, 2)

    def fetch(self, url, params, timeout):
        self.calls.append((url, params))
        head = {"x-api-ratelimit-consumed": "1", "x-api-ratelimit-limit": "100000",
                "x-api-ratelimit-remaining": str(self.remaining)}

        def at(d, h=16):
            return int(datetime(d.year, d.month, d.day, h, tzinfo=nyse.ET).timestamp())
        kind, name = url.removeprefix(cr.BASE + "/").strip("/").split("/")
        if kind == "chain":
            d, (lo, hi) = date.fromisoformat(params["date"]), map(float, params["strike"].split("-"))
            exps = [e for e in (d + timedelta(days=i) for i in range(14, 76)) if e.weekday() == 4]
            rows = [(e, s, k) for e in exps for s in ("call", "put") for k in range(math.ceil(lo), int(hi) + 1, 2)]
            q = [self.quote(name, d, e, s[0].upper(), k) for e, s, k in rows]
            return 203, head, {"expiration": [at(e) for e, _, _ in rows], "side": [s for _, s, _ in rows],
                               "strike": [k for _, _, k in rows], "bid": [b for b, _ in q], "ask": [a for _, a in q],
                               "openInterest": [900] * len(rows), "iv": [0.4] * len(rows),
                               "underlyingPrice": [self.px[(name, d)]] * len(rows)}
        root, ymd, s, k = re.fullmatch(r"([A-Z]+)(\d{6})([CP])(\d{8})", name).groups()
        exp = datetime.strptime(ymd, "%y%m%d").date()
        ds = [d for d in self.days if params["from"] <= d.isoformat() <= params["to"]]
        if not ds:
            return 404, {}, {"s": "no_data"}
        q = [self.quote(root, d, exp, s, int(k) / 1000) for d in ds]
        return 203, head, {"updated": [at(d) for d in ds], "bid": [b for b, _ in q], "ask": [a for _, a in q],
                           "underlyingPrice": [self.px[(root, d)] for d in ds], "iv": [0.4] * len(ds)}


def build(tmp_path, m, every=1):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    eng = create_engine(url)
    for t in (Recommendation, SuggestedOption, QuantDailyBar):
        t.__table__.create(eng)
    recs, opts, i = [], [], 0
    for d in m.days[::every]:
        for j, n in enumerate(m.names):
            i += 1
            recs.append({"id": i, "recommendation_date": d, "ticker": n, "action": "SELL" if j % 2 else "BUY",
                         "rationale": "x", "revision_number": 0, "current_price": m.px[(n, d)],
                         "created_at": datetime(d.year, d.month, d.day, 20)})
            if i % 5 == 0:
                e = next(x for x in (d + timedelta(days=q) for q in range(22, 40)) if x.weekday() == 4)
                opts.append({"recommendation_id": i, "contract_type": "PUT" if j % 2 else "CALL", "strike": round(m.px[(n, d)]),
                             "expiry": e, "premium_estimate": 5})
    with eng.begin() as c:
        c.execute(insert(Recommendation), recs)
        c.execute(insert(SuggestedOption), opts)
        c.execute(insert(QuantDailyBar), [
            {"ticker": n, "bar_date": d, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "source": "t"}
            for (n, d), p in m.px.items()])
    return url


def go(tmp_path, m, url, stage="run", now=NIGHT, **kw):
    return cr.main([stage, "--dir", str(tmp_path / "s")], url=url, fetch=m.fetch,
                   **({"sleep": lambda s: None, "now": lambda: now} | kw if stage == "run" else {}))


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setattr(cr, "last_day", lambda store: date(2026, 12, 25))
    monkeypatch.setenv("MARKETDATA_TOKEN", "sekret-token")


@pytest.mark.parametrize("edge,verdict", [(0.012, "YES"), (0.0, "NOT SHOWN")])
def test_a_known_market(tmp_path, capsys, edge, verdict):
    m = Market(edge)
    url = build(tmp_path, m)
    assert go(tmp_path, m, url, "report") == 0 and "no results before" in capsys.readouterr().out
    assert go(tmp_path, m, url) == 0
    n = len(m.calls)
    assert go(tmp_path, m, url) == 0 and len(m.calls) == n                          # nothing is bought twice
    assert not any("sekret" in str(c) for c in m.calls)
    capsys.readouterr()
    assert go(tmp_path, m, url, "report") == 0
    out = capsys.readouterr().out
    t2 = re.search(r"T2 .*", out)[0]
    assert t2.endswith(verdict) or t2.endswith(verdict + " (strict)")
    assert "T3 direction helps" in out and not re.search(r"\bT[AB][A-Z]\b", out)    # aggregates only
    if edge:
        assert "YES" in re.search(r"T3 .*", out)[0] and "YES" in re.search(r"T1 .*", out)[0]


def test_credit_guards(tmp_path, capsys, monkeypatch):
    m = Market(0.0, 4)
    url = build(tmp_path, m, 10)
    assert go(tmp_path, m, url, now=datetime(2026, 12, 28, 11, tzinfo=nyse.ET)) == 3 and m.calls == []
    assert "market hours" in capsys.readouterr().out
    monkeypatch.setattr(cr, "MAX_CREDITS", 10)
    assert go(tmp_path, m, url) == 3 and len(m.calls) <= 10 + cr.WORKERS
    monkeypatch.setattr(cr, "MAX_CREDITS", 15_000)
    m.remaining = 19_000
    before = len(m.calls)
    assert go(tmp_path, m, url) == 3 and len(m.calls) <= before + cr.WORKERS
    capsys.readouterr()
    assert go(tmp_path, m, url, "status") == 0 and "run low" in capsys.readouterr().out


def test_refused_token_and_failures_stop_it(tmp_path, capsys):
    m = Market(0.0, 4)
    url = build(tmp_path, m, 10)
    m.fetch = lambda *a: (401, {}, None)
    assert go(tmp_path, m, url) == 3 and "token is refused" in capsys.readouterr().out

    def boom(*a):
        raise OSError("Bearer sekret-token")
    m.fetch = boom
    assert go(tmp_path, m, url) == 3
    out = capsys.readouterr().out
    assert "requests failed: start again" in out and "sekret" not in out
    assert cr.Store(tmp_path / "s").read("chains") == {}                            # failures are asked again


def test_deploy_requests_are_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    options = re.search(r"options: \[(.*)\]", yml)[1].split(", ")
    for w in ("contract-replay", "contract-replay-report"):
        assert w in options and f"| {w} |" in sh and f"|{w}|" in sh
        block = sh.split(f'if [ "$want" = {w} ]; then', 1)[1].split("exit 0\n", 1)[0]
        assert "git pull" not in block and "--build" not in block and "nice" in block
