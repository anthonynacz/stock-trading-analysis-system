"""services/monthly_study.py: the calendar, no look-ahead, what a trade costs, the credit guard, and markets with a known answer."""
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import create_engine, insert

from db.models import QuantDailyBar
from radar import calendar_nyse as nyse
from services import contract_replay as cr
from services import monthly_study as ms
from utils.greeks import compute_greeks

REPO = Path(__file__).resolve().parents[2]
NIGHT = datetime(2026, 12, 26, 12, tzinfo=nyse.ET)
HOLIDAYS = {date(2019, 4, 19), date(2022, 4, 15)}
DAYS = [d for d in (date(2016, 11, 1) + timedelta(days=i) for i in range(3705)) if d.weekday() < 5 and d not in HOLIDAYS]


def test_monthly_calendar_moves_holidays_back():
    m = ms.months(DAYS)
    assert len(m) == 108 and m[0] == (date(2017, 12, 15), date(2018, 1, 12), date(2018, 1, 19))
    assert m[-1] == (date(2026, 11, 13), date(2026, 12, 11), date(2026, 12, 18))
    assert (date(2019, 3, 15), date(2019, 4, 12), date(2019, 4, 18)) in m                 # Good Friday
    assert len(ms.months([d for d in DAYS if d < date(2026, 11, 1)])) == 106


def test_facts_use_only_earlier_closes():
    rng = np.random.default_rng(3)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(DAYS))))
    i = 600
    a = ms.facts(ms.Bars(DAYS, c, c, c * 1e6), DAYS[i])
    c2 = c.copy()
    c2[i:] *= 5
    assert a == ms.facts(ms.Bars(DAYS, c2, c2, c2 * 1e6), DAYS[i])
    assert a["mom"] == pytest.approx(c[i - 22] / c[i - 253] - 1)
    assert ms.facts(ms.Bars(DAYS, c, c, c), DAYS[200]) is None


def contract(k, bid, ask):
    return {"sym": f"X{k}", "s": "C", "k": k, "bid": bid, "ask": ask, "iv": 0.4}


def test_trades_by_hand():
    e, end, before = date(2026, 1, 5), date(2026, 1, 8), date(2026, 1, 7)
    legs = {"C50": contract(100, 4.9, 5.0), "C30": contract(110, 2.0, 2.1), "C15": contract(115, 0.9, 1.0)}
    s = {"X100": [4.9, 6.0, 3.0, 8.0], "X110": [2.0, 2.5, 1.0, 4.0], "X115": [0.9, 1.2, 0.3, 2.0]}
    series = {k: [[(e + timedelta(days=i)).toordinal() for i in range(4)], v, [x + .1 for x in v], [100] * 4] for k, v in s.items()}

    def net(got, *worth):                                                                 # two orders, 0.07% of each contract traded
        return got - 2 * 0.0199 - 0.0007 * sum(worth)
    t = ms.trade("call", legs, series, e, end, before)
    assert t["ret"] == pytest.approx(net(8 - 5, 5, 8) / 5) and t["risk"] == 500 and t["per_leg"] == t["ret"]
    assert t["early"] == pytest.approx(net(3 - 5, 5, 3) / 5)                               # best 6, stopped at 3
    t = ms.trade("call_spread", legs, series, e, end, before)
    assert t["risk"] == 300 and t["ret"] == pytest.approx(net(8 - 4.1 - 3, 5, 2, 8, 4.1) / 3)
    assert t["per_leg"] == pytest.approx(t["ret"] - 0.0398 / 3)
    t = ms.trade("bear_call", legs, series, e, end, before)                               # 1.0 received on a width of 5
    assert t["risk"] == pytest.approx(400) and t["ret"] == pytest.approx(net(1.0 - 2.1, 1, 2, 2, 4.1) / 4)
    assert t["early"] == t["ret"]                                                         # never cheap enough to close
    assert ms.trade("bull_put", legs, series, e, end, before) == "no usable contract"
    cut = {k: [x[:2] for x in v] for k, v in series.items()}
    assert ms.trade("call", legs, cut, e, end, before) == "no quote at the exit"
    cut = {k: [x[:3] for x in v] for k, v in series.items()}
    assert ms.trade("call", legs, cut, e, end, before)["ret"] == pytest.approx(net(3 - 5, 5, 3) / 5)
    wide = {**series, "X110": [series["X110"][0], [0] * 4, [30] * 4, [100] * 4]}
    assert ms.trade("call_spread", legs, wide, e, end, before)["ret"] == pytest.approx(net(0 - 3, 5, 2, 8, 30) / 3)   # never below 0
    gone = {"X100": [series["X100"][0], [4.9, 6, 0, 0], [5, 6.1, 0, 0], [100, 101, 90, 103]]}
    assert ms.trade("call", legs, gone, e, end, before)["ret"] == pytest.approx(net(3 - 5, 5, 3) / 5)     # no ask: exercised


def test_the_gap_by_hand():
    e, end, before = date(2026, 1, 5), date(2026, 1, 8), date(2026, 1, 7)
    legs = {"C50": contract(100, 4.8, 5.2), "C30": contract(110, 1.9, 2.1)}
    d = [(e + timedelta(days=i)).toordinal() for i in range(4)]
    series = {"X100": [d, [4.8, 5, 5, 6.8], [5.2, 5.4, 5.4, 7.2], [100] * 4], "X110": [d, [1.9, 2, 2, 2.9], [2.1, 2.2, 2.2, 3.1], [100] * 4]}

    def ret(name, gap):
        return ms.trade(name, legs, series, e, end, before, gap)["ret"]
    fee = lambda *w: 2 * 0.0199 + 0.0007 * sum(w)                                          # noqa: E731
    assert ret("call", 1) == pytest.approx((6.8 - 5.2 - fee(5.2, 6.8)) / 5.2)
    assert ret("call", 0.5) == pytest.approx((6.9 - 5.1 - fee(5.1, 6.9)) / 5.1)
    assert ret("call", 0) == pytest.approx((7 - 5 - fee(5, 7)) / 5)
    assert ret("call_spread", 0) == pytest.approx((4 - 3 - fee(5, 2, 7, 3)) / 3)           # middle prices on both contracts
    assert legs["C50"]["ask"] == 5.2                                                       # the stored quotes are not changed


def test_half_the_credit_closes_early():
    e, d = date(2026, 1, 5), [(date(2026, 1, 5) + timedelta(days=i)).toordinal() for i in range(4)]
    legs = {"P30": contract(90, 2.0, 2.1), "P15": contract(85, 0.9, 1.0)}
    series = {"X90": [d, [2, 1.0, .6, 4], [2.1, 1.1, .7, 4.1], [95] * 4], "X85": [d, [.9, .5, .3, 1], [1, .6, .4, 1.1], [95] * 4]}
    t = ms.trade("bull_put", legs, series, e, date(2026, 1, 8), date(2026, 1, 7))
    assert t["risk"] == pytest.approx(400) and t["early"] == pytest.approx((1.0 - 0.4 - 0.0398 - 0.0007 * (1 + 2 + .3 + .7)) / 4)       # closed for 0.40
    assert t["ret"] == pytest.approx((1.0 - 3.1 - 0.0398 - 0.0007 * (1 + 2 + 1 + 4.1)) / 4)


def test_chain_picks():
    b = {"optionSymbol": list("abcdef"), "side": ["call", "call", "call", "put", "put", "call"], "strike": [1, 2, 3, 4, 5, 6],
         "bid": [5, 5, 1, 2, 0.05, 1], "ask": [5.2, 7, 1.1, 2.1, 0.14, 1.05], "delta": [.55, .5, .33, -.48, -.16, None], "iv": [.4] * 6}
    p = ms.parse_chain(b)
    assert {k: c["sym"] for k, c in p.items()} == {"C50": "a", "C30": "c", "P50": "d", "P15": "e"}      # b too wide
    assert ms.parse_chain({"s": "no_data"}) is None


# ── A simulated market ───────────────────────────────────────────────────────
class Market:
    """14 stocks and 3 funds, true vol 25%, quotes at implied vol `iv` of a Black-Scholes world, 2% wide; `drift` a year for
    the first half of the names, minus that for the rest."""

    def __init__(self, drift=0.0, iv=0.25):
        rng = np.random.default_rng(11)
        self.iv, self.calls, self.remaining = iv, [], 90_000
        self.names = ["SPY", "QQQ", "IWM", "META"] + [f"Q{chr(65 + i)}Z" for i in range(13)]
        self.at = {d: i for i, d in enumerate(DAYS)}
        n = len(self.names)
        signs = np.array([1 if i % 2 == 0 else -1 for i in range(n)])
        r = rng.normal(0, 0.25 / math.sqrt(252), (len(DAYS), n)) + (0.045 + drift * signs) / 252 - 0.25 ** 2 / 504
        self.px = 100 * np.exp(np.cumsum(r, axis=0))

    def price(self, t, d):
        return float(self.px[self.at[d], self.names.index("META" if t == "FB" else t)])

    def fetch(self, url, params, timeout):
        self.calls.append((url, params))
        head = {"x-api-ratelimit-consumed": "1", "x-api-ratelimit-limit": "100000", "x-api-ratelimit-remaining": str(self.remaining)}
        kind, name = url.removeprefix(cr.BASE + "/").strip("/").split("/")

        def quote(p, k, days, s):
            m = cr.bs(p, k, days / 365, self.iv, s)
            return round(m * 0.99, 3), round(m * 1.01, 3)
        if kind == "chain":
            d, exp = date.fromisoformat(params["date"]), date.fromisoformat(params["expiration"])
            assert (name == "FB") == (d < date(2022, 6, 9)) or name != "META" and name != "FB"
            p, n = self.price(name, d), (exp - d).days
            rows = [(s, round(p * (1 + x / 100), 3)) for s in "CP" for x in range(-16, 17)]
            q = [quote(p, k, n, s) for s, k in rows]
            return 203, head, {
                "optionSymbol": [f"{name}_{exp}_{s}_{k}" for s, k in rows], "side": ["call" if s == "C" else "put" for s, _ in rows],
                "strike": [k for _, k in rows], "bid": [b for b, _ in q], "ask": [a for _, a in q], "iv": [self.iv] * len(rows),
                "delta": [compute_greeks(p, k, n / 365, 0.045, self.iv, s == "C")["delta"] for s, k in rows]}
        t, exp, s, k = name.split("_")
        ds = [d for d in (date.fromisoformat(params["from"]) + timedelta(days=i) for i in range(40))
              if d in self.at and d.isoformat() <= params["to"]]
        q = [quote(self.price(t, d), float(k), (date.fromisoformat(exp) - d).days, s) for d in ds]
        return 203, head, {"updated": [int(datetime(d.year, d.month, d.day, 16, tzinfo=nyse.ET).timestamp()) for d in ds],
                           "bid": [b for b, _ in q], "ask": [a for _, a in q],
                           "underlyingPrice": [self.price(t, d) for d in ds]}


def build(tmp_path, m):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    e = create_engine(url)
    QuantDailyBar.__table__.create(e)
    with e.begin() as c:
        for j, n in enumerate(m.names):
            c.execute(insert(QuantDailyBar), [{"ticker": n, "bar_date": d, "open": p, "high": p, "low": p, "close": p, "adj_close": p,
                                               "volume": 1000 * (j + 1), "source": "t"} for d, p in zip(DAYS, m.px[:, j].tolist())])
    e.dispose()
    return url


def go(tmp_path, m, url, stage="run", now=NIGHT):
    return ms.main([stage, "--dir", str(tmp_path / "s")], url=url, fetch=m.fetch,
                   **({"sleep": lambda s: None, "now": lambda: now} if stage == "run" else {}))


@pytest.fixture(autouse=True)
def fixed(monkeypatch):
    monkeypatch.setenv("MARKETDATA_TOKEN", "sekret-token")


def run(tmp_path, capsys, m):
    url = build(tmp_path, m)
    assert go(tmp_path, m, url, "report") == 0 and "no results before" in capsys.readouterr().out
    assert go(tmp_path, m, url) == 0
    capsys.readouterr()
    assert go(tmp_path, m, url, "report") == 0
    text = capsys.readouterr().out
    assert not re.search(r"\bQ[A-Z]Z\b|sekret", text)                                     # aggregates only
    return text, {ln.split(":")[0].strip(): ln.rsplit("-> ", 1)[1] for ln in text.splitlines() if "-> " in ln}


def test_trends_that_last_are_found(tmp_path, capsys):
    text, v = run(tmp_path, capsys, Market(drift=0.5))
    assert v["M3 call on up names minus all"] == v["M3 put on down names minus all"] == "YES (strict)", text
    assert len(v) == 17 and "108 months" in text


def test_overpriced_options_reward_the_seller(tmp_path, capsys):
    text, v = run(tmp_path, capsys, Market(iv=0.40))
    assert v["M1 call makes money"].startswith("NO") and v["M1 put makes money"].startswith("NO"), text
    assert v["M1 bull_put makes money"].startswith("YES") or v["M1 bear_call makes money"].startswith("YES"), text


def test_fair_prices_and_no_trend_find_nothing(tmp_path, capsys):
    text, v = run(tmp_path, capsys, Market())
    assert not any("YES (strict)" in x for k, x in v.items() if k[:2] in ("M1", "M3", "M4", "M5")), text
    gap = {m[1]: [float(x) for x in m.groups()[1:]] for m in re.finditer(
        r"  (\w+): whole gap ([-+.\d]+)%, half ([-+.\d]+)%, none ([-+.\d]+)%", text)}
    assert len(gap) == 7 and all(a < b < c for a, b, c in gap.values()) and "C50 2.0%" in text, text
    assert "no quote at the exit" not in text                                             # worthless contracts stay in


def test_download_guards_and_resume(tmp_path, capsys, monkeypatch):
    m = Market()
    url = build(tmp_path, m)
    monkeypatch.setattr(ms, "LAST", (2018, 2))
    assert go(tmp_path, m, url, now=datetime(2026, 12, 28, 11, tzinfo=nyse.ET)) == 3 and m.calls == []
    assert "market hours" in capsys.readouterr().out
    monkeypatch.setattr(ms, "MAX_CREDITS", 20)
    assert go(tmp_path, m, url) == 3 and len(m.calls) <= 20 + ms.WORKERS
    monkeypatch.setattr(ms, "MAX_CREDITS", 60_000)
    assert go(tmp_path, m, url) == 0
    n = len(m.calls)
    assert go(tmp_path, m, url) == 0 and len(m.calls) == n                                # nothing is bought twice
    capsys.readouterr()
    assert go(tmp_path, m, url, "plan") == 0 and "2 months" in capsys.readouterr().out


def test_deploy_requests_are_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    options = re.search(r"options: \[(.*)\]", yml)[1].split(", ")
    for w in ("monthly-study", "monthly-study-report"):
        assert w in options and f"| {w} |" in sh and f"|{w}|" in sh and w in (REPO / "docs" / "deploy.md").read_text()
        block = sh.split(f'if [ "$want" = {w} ]; then', 1)[1].split("exit 0\n", 1)[0]
        assert "git pull" not in block and "--build" not in block and "nice" in block
