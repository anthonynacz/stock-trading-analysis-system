"""services/contract_audit.py: the engine's filters, the stop arithmetic, and a small world checked by hand."""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, insert

from db.models import QuantChainSnapshot, Recommendation, SuggestedOption
from radar import calendar_nyse as nyse
from services import contract_audit as ca

REPO = Path(__file__).resolve().parents[2]


def chain(rows):
    keys = ("strike", "side", "bid", "ask", "last", "iv", "volume", "oi")
    return {k: [r[i] for r in rows] for i, k in enumerate(keys)}


def one(strike=100.0, bid=4.8, ask=5.0, last=4.9, oi=1000, side="C"):
    return chain([(strike, side, bid, ask, last, 0.4, 10, oi)])


@pytest.mark.parametrize("c,depth", [
    (one(strike=110.0), 1), (one(last=12.0), 2), (one(oi=100), 3), (one(bid=4.0), 4), (one(), 5), (one(side="P"), 1)])
def test_each_filter_is_named(c, depth):
    assert ca.gate_depth(c, "C", 100.0) == depth


def test_window_follows_the_engine():
    d = date(2026, 12, 1)
    assert ca.dte_window("TIER_CHANGE", None, d) == (21, 28) and ca.dte_window("PT_CHANGE", None, d) == (14, 21)
    assert ca.dte_window(None, None, d) == (21, 35) == ca.dte_window("EARNINGS", None, d)
    assert ca.dte_window("EARNINGS", date(2026, 12, 6), d) == (19, 33)


def test_stop_room_and_trailing_stop():
    r = ca.stop_room(5.0, 4.75, 0.5, 0.40, 100.0)
    assert r["used"] == pytest.approx(0.25) and r["move"] == pytest.approx(0.015)
    assert r["days"] == pytest.approx(0.595, abs=0.01) and r["touch"] == pytest.approx(0.55, abs=0.01)
    assert ca.stop_room(5.0, 3.9, 0.5, 0.4, 100.0)["touch"] == 1.0       # the spread is the whole stop
    assert ca.trail([5.5, 7.0, 5.6, 9.0], 5.0) == (5.6, True)            # 20% below the best, not below the entry
    assert ca.trail([4.5, 4.1, 6.0], 5.0) == (6.0, False)


@pytest.fixture
def world(tmp_path):
    url = f"sqlite:///{tmp_path / 'w.db'}"
    eng = create_engine(url)
    for m in (Recommendation, SuggestedOption, QuantChainSnapshot):
        m.__table__.create(eng)
    days = [s.day for s in nyse.next_sessions(date(2026, 11, 2), 14)]
    exp = days[0] + timedelta(days=30)
    recs, opts, snaps = [], [], []

    def rec(i, t, action, at_hour):
        recs.append({"id": i, "recommendation_date": days[0], "ticker": t, "action": action, "rationale": "x", "revision_number": 0,
                     "conviction_score": 40, "created_at": datetime(2026, 11, 2, at_hour, 35, tzinfo=timezone.utc)})
    rec(1, "UP", "BUY", 21)          # 16:35 ET
    rec(2, "FAR", "BUY", 15)         # no contract although one passes every filter
    rec(3, "PRICY", "SELL", 15)
    rec(4, "NOSNAP", "BUY", 15)
    rec(5, "IGNORED", "HOLD", 15)
    opts.append({"id": 1, "recommendation_id": 1, "contract_type": "CALL", "strike": 100, "expiry": exp, "premium_estimate": 6,
                 "delta_estimate": 0.5, "strategy": "CALL_DEBIT_SPREAD"})
    opts.append({"id": 2, "recommendation_id": 1, "contract_type": "CALL", "strike": 101, "expiry": exp, "premium_estimate": 1,
                 "delta_estimate": 0.4, "strategy": "CALL_DEBIT_SPREAD"})
    call_bid = [4.8, 4.8, 6.0, 7.0, 5.5] + [8.0] * 9          # entry on day 1 at 5.0; stopped at 5.5 (below 0.8 x 7.0)
    for n, d in enumerate(days):
        def snap(t, c, spot=100.0):
            snaps.append({"ticker": t, "snapshot_date": d, "expiry": exp, "dte": (exp - d).days, "underlying_price": spot,
                          "snapshot_at": datetime(d.year, d.month, d.day, 20, 40, tzinfo=timezone.utc), "n_contracts": 1, "contracts": c})
        snap("UP", chain([(100.0, "C", call_bid[n], call_bid[n] + 0.2, 6, 0.4, 1, 900), (100.0, "P", 2.0, 2.5, 2, 0.4, 1, 900)]))
        snap("FAR", one())
        snap("PRICY", one(side="P", last=30.0))
    with eng.begin() as c:
        for m, rows in ((Recommendation, recs), (SuggestedOption, opts), (QuantChainSnapshot, snaps)):
            c.execute(insert(m.__table__), rows)
    eng.dispose()
    return url, tmp_path / "w.db"


def test_the_whole_audit_by_hand(world, capsys):
    url, path = world
    before = path.read_bytes()
    r = ca.run(url)
    assert path.read_bytes() == before
    assert (r["recs"], r["with"], r["unseen"]) == (4, 1, 1)
    assert r["gates"] == {ca.GATES[5]: 1, ca.GATES[2]: 1}
    assert r["after_hours"] == 1.0 and r["spread_label"] == 1.0
    assert r["price"]["off"] == pytest.approx(6 / 4.9 - 1) and r["price"]["above"] == 1.0
    assert r["cost"]["median"] == pytest.approx(500) and r["cost"]["under"] == 0
    assert r["n"] == 1 and r["avg"]["ret"] == pytest.approx(0.6) and r["avg"]["stop"] == pytest.approx(0.1)
    assert r["stopped"] == 1.0 and r["regret"] == 1.0
    assert r["R2"]["mean"] == pytest.approx(0.6 - (2.0 / 2.5 - 1)) and r["R3"]["mean"] == pytest.approx(-0.5)
    assert r["R1"]["verdict"] == "NOT ENOUGH DATA"
    assert ca.main([], url=url) == 0
    assert "OUTCOME" in capsys.readouterr().out


def test_an_expiry_that_was_not_stored_is_not_a_zero():
    days = [s.day for s in nyse.next_sessions(date(2026, 11, 2), 13)]
    exp = days[0] + timedelta(days=30)
    rec = {"ticker": "A", "day": days[0], "options": [{"side": "C", "strike": 100.0, "expiry": exp}]}
    q = {("A", d, exp, 100.0, "C"): {"bid": 5.0, "ask": 5.0, "value": 5.0} for d in days}
    spots = {("A", d): 90.0 for d in days}
    del q[("A", days[4], exp, 100.0, "C")]
    rows, _ = ca.outcomes([rec], q, spots, days)
    assert rows[0]["ret"] == 0 and rows[0]["stopped"] is False
    for d in days[9:]:
        q.pop(("A", d, exp, 100.0, "C"), None)
    rows, n = ca.outcomes([rec], q, spots, days)
    assert rows == [] and n["no quote at the exit"] == 1


def test_an_empty_database_still_reports(tmp_path):
    url = f"sqlite:///{tmp_path / 'e.db'}"
    eng = create_engine(url)
    for m in (Recommendation, SuggestedOption, QuantChainSnapshot):
        m.__table__.create(eng)
    assert ca.main([], url=url) == 0


def test_deploy_request_is_wired():
    sh, yml = (REPO / "scripts" / "deploy.sh").read_text(), (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    assert sh.count("contract-audit") >= 4 and yml.count("contract-audit") >= 2
    block = sh.split('if [ "$want" = contract-audit ]; then', 1)[1].split("fi\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
