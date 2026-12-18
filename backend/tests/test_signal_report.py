"""services/signal_report.py: returns, adjustments, baseline, episodes, sentiment variants, IC, read-only."""
from __future__ import annotations

import os
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import create_engine, event, insert, text

from db.models import (Base, MarketNews, NewsTickerRelevance, QuantDailyBar, Recommendation, RecommendationOutcome,
                       Sector, UniverseStock)
from services import signal_report as sr

REPO = Path(__file__).resolve().parents[2]
UTC = timezone.utc


def weekdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def bars_from(series: dict[str, list[tuple[date, float, float]]]) -> sr.Bars:
    """series: ticker -> [(date, open, close)]; adj_close = close."""
    return sr.Bars({t: {d: (o, c, c) for d, o, c in rows} for t, rows in series.items()})


def gen_at(d: date, hour_utc: int = 21) -> datetime:
    return datetime(d.year, d.month, d.day, hour_utc, 30, tzinfo=UTC)


# ── forward returns ──────────────────────────────────────────────────────────

def _growth_bars(days: list[date], spy_g: float, t_g: float, open_gap: float = 0.0):
    spy, tk = [], []
    for i, d in enumerate(days):
        sc, tc = 100 * (1 + spy_g) ** i, 50 * (1 + t_g) ** i
        spy.append((d, sc / (1 + spy_g) * (1 + open_gap), sc))
        tk.append((d, tc / (1 + t_g) * (1 + open_gap), tc))
    return bars_from({"SPY": spy, "AAA": tk})


def test_close_entry_returns_and_spy_adjustment():
    days = weekdays(date(2026, 3, 2), 30)
    bars = _growth_bars(days, 0.01, 0.02)
    r = sr.Rec(1, days[0], "AAA", gen_at(days[0]), {"X": (10, "")})
    sr.forward_returns([r], bars, {})
    for k in (1, 5, 20):
        got = r.ret[("close", k)]
        assert got["raw"] == pytest.approx(1.02 ** k - 1)
        assert got["spy"] == pytest.approx((1.02 ** k - 1) - (1.01 ** k - 1))
        assert got["sect"] is None
        assert r.src[k] == "bars"


def test_open_entry_uses_next_session_open_and_same_exit():
    days = weekdays(date(2026, 3, 2), 30)
    bars = _growth_bars(days, 0.0, 0.02, open_gap=0.005)
    r = sr.Rec(1, days[0], "AAA", gen_at(days[0]), {})
    sr.forward_returns([r], bars, {})
    # entry: open of days[1] = close(days[0]) * 1.005; exit: close of days[k]
    for k in (1, 5):
        exp = 50 * 1.02 ** k / (50 * 1.005) - 1
        assert r.ret[("open", k)]["raw"] == pytest.approx(exp)
    assert bars.entry_exit(days[0], "open", 5) == (days[1], days[5])
    # weekend rec: close entry = Monday close, open entry = Monday open
    sat = days[4] + timedelta(days=1)
    assert bars.entry_exit(sat, "close", 1) == (days[5], days[6])
    assert bars.entry_exit(sat, "open", 1) == (days[5], days[5])


def test_pending_fallback_and_missing_are_counted():
    days = weekdays(date(2026, 3, 2), 8)
    bars = _growth_bars(days, 0.0, 0.01)
    late = sr.Rec(1, days[5], "AAA", gen_at(days[5]), {})
    nobars = sr.Rec(2, days[0], "ZZZ", gen_at(days[0]), {})
    nothing = sr.Rec(3, days[0], "YYY", gen_at(days[0]), {})
    sr.forward_returns([late, nobars, nothing], bars, {2: {1: 0.03, 5: -0.02, 20: None}})
    assert late.src[1] == "bars" and late.src[5] == "pending" and late.src[20] == "pending"
    assert nobars.src[1] == "outcome" and nobars.ret[("close", 1)]["raw"] == pytest.approx(0.03)
    assert nobars.ret[("close", 1)]["spy"] == pytest.approx(0.03)        # SPY flat
    assert ("open", 1) not in nobars.ret                                  # no fallback for the open entry
    assert nothing.src[1] == "missing" and ("close", 1) not in nothing.ret


def test_sector_etf_adjustment():
    days = weekdays(date(2026, 3, 2), 10)
    b = _growth_bars(days, 0.0, 0.02)
    b.rows["XLK"] = {d: (1, 10 * 1.01 ** i, 10 * 1.01 ** i) for i, d in enumerate(days)}
    r = sr.Rec(1, days[0], "AAA", gen_at(days[0]), {}, etf="XLK")
    sr.forward_returns([r], b, {})
    assert r.ret[("close", 1)]["sect"] == pytest.approx(0.02 - 0.01)


# ── same-day baseline and episodes ───────────────────────────────────────────

def _rec(i, d, t, sig, ret1):
    r = sr.Rec(i, d, t, gen_at(d), sig)
    r.ret[("close", 1)] = {"raw": ret1, "spy": ret1, "sect": None}
    return r


def test_same_day_baseline_with_vs_without():
    d1, d2, d3 = date(2026, 3, 2), date(2026, 3, 3), date(2026, 3, 4)
    S = {"Positive News Sentiment": (8, "")}
    recs = [_rec(1, d1, "A", S, 0.03), _rec(2, d1, "B", {}, 0.01),
            _rec(3, d2, "A", S, 0.05),                                    # no WITHOUT group: date skipped
            _rec(4, d3, "C", S, -0.01), _rec(5, d3, "D", {}, 0.01), _rec(6, d3, "E", {}, 0.03)]
    for r in recs:
        r.episode = {n: True for n in r.signals}
    out = sr.same_day_diff(recs, "Positive News Sentiment", 1, "close", 1, "spy")
    assert out["dates"] == 2
    assert out["diff"] == pytest.approx(((0.03 - 0.01) + (-0.01 - 0.02)) / 2)
    neg = sr.same_day_diff(recs, "Positive News Sentiment", -1, "close", 1, "spy")
    assert neg["diff"] == pytest.approx(-out["diff"])


def test_episodes_collapse_consecutive_days():
    ds = weekdays(date(2026, 3, 2), 5)
    S = {"Negative News Sentiment": (-7, "")}
    recs = [sr.Rec(1, ds[0], "X", gen_at(ds[0]), S), sr.Rec(2, ds[1], "X", gen_at(ds[1]), S),
            sr.Rec(3, ds[2], "X", gen_at(ds[2]), {}), sr.Rec(4, ds[3], "X", gen_at(ds[3]), S),
            sr.Rec(5, ds[4], "X", gen_at(ds[4]), S),
            sr.Rec(6, ds[2], "Y", gen_at(ds[2]), S), sr.Rec(7, ds[4], "Y", gen_at(ds[4]), S)]  # Y absent on ds[3]
    sr.mark_episodes(recs)
    ep = {(r.ticker, r.date): r.episode.get("Negative News Sentiment") for r in recs if r.signals}
    assert ep == {("X", ds[0]): True, ("X", ds[1]): False, ("X", ds[3]): True, ("X", ds[4]): False,
                  ("Y", ds[2]): True, ("Y", ds[4]): True}


# ── parsing ──────────────────────────────────────────────────────────────────

def test_parse_detail_and_signal_shapes():
    assert sr.parse_news_detail("Avg sentiment +0.412 across 7 articles") == (0.412, 7, False)
    assert sr.parse_news_detail("Avg sentiment -0.530 across 12 articles (halved — geo overlap)") == (-0.53, 12, True)
    assert sr.parse_news_detail("something else") == (None, None, False)
    raw = [{"signal": "A", "points": 10, "detail": "d"}, {"name": "B", "points": "-5"}, {"signal": "A", "points": 1},
           {"signal": "C", "points": None}, "junk", {"points": 3}]
    assert sr.parse_signals(raw) == {"A": (10.0, "d"), "B": (-5.0, ""), "C": (0.0, "")}
    assert sr.parse_signals('[{"signal": "A", "points": 4}]') == {"A": (4.0, "")}
    assert sr.parse_signals({"signals": [{"signal": "A", "points": 4}]}) == {"A": (4.0, "")}
    assert sr.parse_signals(None) == {} and sr.parse_signals("not json") == {}


# ── sentiment variants ───────────────────────────────────────────────────────

def _arts(rows):
    """rows: (hours before as_of, sentiment, relevance, headline, detected hours before as_of or None)."""
    a = sr.Articles()
    for h, s, rel, head, det in rows:
        a.ts.append(AS_OF.timestamp() - h * 3600)
        a.detected.append(AS_OF.timestamp() - (h if det is None else det) * 3600)
        a.sent.append(s)
        a.rel.append(rel)
        a.key.append(sr.story_key(head))
    a.sort()
    return a


AS_OF = datetime(2026, 3, 4, 20, 30, tzinfo=UTC)


def test_no_look_ahead_for_articles():
    a = _arts([(-1, 0.9, 1.0, "after the rec", None),           # published after as_of
               (0, 0.9, 1.0, "exactly at as_of", None),          # not strictly before
               (3, 0.9, 1.0, "detected late", -0.5),             # published before, detected after
               (49, 0.9, 1.0, "too old", None),
               (2, 0.2, 1.0, "the only one that counts", None)])
    vals, late = sr.sentiment_variants(a, AS_OF)
    assert late == 1
    assert vals["engine"] == pytest.approx(0.2)
    assert sr.sentiment_variants(None, AS_OF) == ({v: None for v in sr.VARIANTS}, 0)


def test_each_variant_on_a_hand_built_set():
    a = _arts([(1, 0.6, 1.0, "Acme beats estimates and raises guidance for the year", None),
               (2, 0.6, 0.5, "Acme beats estimates and raises guidance for the year again", None),  # same 8 words
               (3, 0.6, 0.3, "ACME beats estimates, and raises guidance for the year!", None),     # same key
               (12, -0.4, 1.0, "Acme faces lawsuit", None)])
    vals, _ = sr.sentiment_variants(a, AS_OF)
    assert vals["engine"] == pytest.approx((0.6 * 3 - 0.4) / 4)
    assert vals["rel07"] == pytest.approx((0.6 - 0.4) / 2)
    w = np.array([1.0 * 0.5 ** (1 / 12), 0.5 * 0.5 ** (2 / 12), 0.3 * 0.5 ** (3 / 12), 1.0 * 0.5 ** (12 / 12)])
    assert vals["decay12"] == pytest.approx(float(w @ [0.6, 0.6, 0.6, -0.4] / w.sum()))
    assert vals["distinct"] == pytest.approx((0.6 + -0.4) / 2)
    # the same key 30 hours apart is two stories
    b = _arts([(1, 0.5, 1.0, "Acme wins contract", None), (31, -0.5, 1.0, "Acme wins contract", None),
               (40, 0.2, 1.0, "Other story", None)])
    vb, _ = sr.sentiment_variants(b, AS_OF)
    assert vb["distinct"] == pytest.approx((0.5 - 0.5 + 0.2) / 3)


def test_engine_variant_keeps_the_100_most_recent():
    a = _arts([(0.1 + i * 0.2, 1.0 if i < 100 else -1.0, 1.0, f"story {i}", None) for i in range(150)])
    vals, _ = sr.sentiment_variants(a, AS_OF)
    assert vals["engine"] == pytest.approx(1.0)
    assert vals["rel07"] == pytest.approx((100 - 50) / 150)


# ── information coefficient ──────────────────────────────────────────────────

def _ic_points(beta: float, seed: int):
    rng = np.random.default_rng(seed)
    pts = []
    for d in weekdays(date(2026, 1, 5), 60):
        x = rng.normal(size=20)
        y = beta * x + rng.normal(size=20)
        pts.extend((d, a, b) for a, b in zip(x, y))
    return pts


def test_information_coefficient_finds_a_planted_relationship():
    out = sr.information_coefficient(_ic_points(0.8, 1), 1)
    assert out["ic"] > 0.4 and out["t"] > 5 and out["dates"] == 60
    assert out["q5"] > out["q1"]


def test_information_coefficient_is_near_zero_without_one():
    out = sr.information_coefficient(_ic_points(0.0, 2), 5)
    assert abs(out["ic"]) < 0.06 and abs(out["t"]) < 2.5


def test_ic_skips_thin_dates():
    pts = [(date(2026, 1, 5), float(i), float(i)) for i in range(sr.MIN_NAMES_PER_DATE - 1)]
    assert sr.information_coefficient(pts, 1)["dates"] == 0


def test_statistics_helpers():
    lo, hi = sr.wilson(50, 100)
    assert lo == pytest.approx(0.404, abs=1e-3) and hi == pytest.approx(0.596, abs=1e-3)
    assert sr.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert sr.spearman([1, 1, 1], [1, 2, 3]) is None
    ci = sr.block_bootstrap_ci(np.full(50, 0.01), 5)
    assert ci == pytest.approx((0.01, 0.01))


# ── database: end to end, read-only ──────────────────────────────────────────

TABLES = [m.__table__ for m in (Sector, UniverseStock, Recommendation, RecommendationOutcome, MarketNews,
                                NewsTickerRelevance, QuantDailyBar)]


def build_db(path: Path, *, n_days: int = 40, n_tickers: int = 12, effect: float = 0.0, seed: int = 3,
             start: date = date(2026, 6, 1)) -> tuple[str, date]:
    """Synthetic SQLite DB: bars for SPY / XLK / tickers, recs at 16:30 ET with news signals and the articles
    behind them. `effect` plants a move of effect x the rec's 48 h average sentiment in the next session,
    after its open."""
    url = f"sqlite:///{path}"
    eng = create_engine(url)
    Base.metadata.create_all(eng, tables=TABLES)
    rng = np.random.default_rng(seed)
    days = weekdays(start, n_days + 25)
    tickers = [f"T{i:02d}" for i in range(n_tickers)]
    with eng.begin() as c:
        c.execute(insert(Sector.__table__), [{"id": 1, "name": "Consumer/Cloud/Enterprise", "max_stocks": 12}])
        c.execute(insert(UniverseStock.__table__), [{"ticker": t, "sector_id": 1, "source": "SEED", "is_active": True}
                                                     for t in tickers[: n_tickers // 2]])
        sent = {(t, d): float(np.clip(rng.normal(0, 0.45), -1, 1)) for t in tickers for d in days}
        rid = nid = 0
        rec_rows, news_rows, rel_rows = [], [], []
        seen: dict[str, list[tuple[datetime, float]]] = {t: [] for t in tickers}
        avg_of: dict[tuple[str, date], float] = {}
        for d in days[:n_days]:
            created = datetime(d.year, d.month, d.day, 20, 30, tzinfo=UTC)      # 16:30 EDT
            for t in tickers:
                s = sent[(t, d)]
                n_art = int(rng.integers(1, 9))
                for j in range(n_art):
                    nid += 1
                    pub = created - timedelta(hours=float(rng.uniform(0.5, 20)))
                    news_rows.append({"id": nid, "headline": f"{t} story {nid % 3} on {d}", "sentiment_score": s,
                                      "published_at": pub, "detected_at": pub + timedelta(minutes=5)})
                    rel_rows.append({"news_id": nid, "ticker": t, "relevance_score": 1.0 if j % 2 else 0.5,
                                     "relevance_source": "HEADLINE"})
                    seen[t].append((pub, s))
                # the stored signal follows the engine's rule on the 48 h window, like production
                win = [v for p, v in seen[t] if created - timedelta(hours=48) <= p < created]
                avg, n_win = float(np.mean(win)), len(win)
                avg_of[(t, d)] = avg
                sig = []
                if avg > 0.3:
                    sig.append({"signal": "Positive News Sentiment", "points": 5 + min(5, int((avg - 0.3) * 15)),
                                "detail": f"Avg sentiment {avg:+.3f} across {n_win} articles"})
                elif avg < -0.3:
                    sig.append({"signal": "Negative News Sentiment", "points": -(5 + min(5, int((-avg - 0.3) * 15))),
                                "detail": f"Avg sentiment {avg:+.3f} across {n_win} articles"})
                if rng.random() < 0.3:
                    sig.append({"signal": "RSI Oversold", "points": 10, "detail": "RSI 28"})
                rid += 1
                rec_rows.append({"id": rid, "recommendation_date": d, "ticker": t, "action": "HOLD",
                                 "signals": sig, "rationale": "", "created_at": created, "revision_number": 0})
        px = {t: 100.0 for t in tickers + ["SPY", "XLK"]}
        bar_rows = []
        for i, d in enumerate(days):
            mkt = rng.normal(0.0005, 0.01)
            for t in tickers + ["SPY", "XLK"]:
                prev = px[t]
                planted = effect * avg_of.get((t, days[i - 1]), 0.0) if (i and t in tickers) else 0.0
                r = mkt + (0 if t in ("SPY", "XLK") else rng.normal(0, 0.015)) + planted
                o = prev * (1 + rng.normal(0, 0.002))   # the move comes after the open
                px[t] = prev * (1 + r)
                bar_rows.append({"ticker": t, "bar_date": d, "open": o, "high": max(o, px[t]), "low": min(o, px[t]),
                                 "close": px[t], "adj_close": px[t], "volume": 1000, "source": "fmp"})
        c.execute(insert(QuantDailyBar.__table__), bar_rows)
        c.execute(insert(Recommendation.__table__), rec_rows)
        c.execute(insert(MarketNews.__table__), news_rows)
        c.execute(insert(NewsTickerRelevance.__table__), rel_rows)
    eng.dispose()
    return url, days[n_days - 1] + timedelta(days=1)


def test_end_to_end_report_on_sqlite(tmp_path):
    url, today = build_db(tmp_path / "e2e.db", effect=0.01)
    rep = sr.run(days=90, url=url, today=today)
    s = rep["sample"]
    assert s["recs"] == 40 * 12 and s["tickers"] == 12 and s["generated_after_close"] == 480
    assert s["horizons"][1]["bars"] == 480 and s["horizons"][20]["matured"] == 480
    assert s["sector_etf_known"] == 240
    assert rep["variants"]["late_excluded"] == 0
    assert rep["variants"]["reconstruction_agree"] == rep["variants"]["reconstruction_n"] == 480
    # the planted next-day effect is found by the engine average at T+1
    eng1 = rep["variants"]["variants"]["engine"][1]
    assert eng1["ic"] > 0.15 and eng1["t"] > 3 and eng1["dates"] == 40
    pos = rep["signals"][0]
    assert pos["signal"] == "Positive News Sentiment" and pos["rows"]["T+1 close spy"]["same_day"]["diff"] > 0
    text_out = sr.format_report(rep)
    for part in ("Sample:", "== Positive News Sentiment", "== Negative News Sentiment", "All signals",
                 "News dose-response", "EXPLORATORY", "Conclusion"):
        assert part in text_out
    assert len(text_out.splitlines()) <= 100


def test_not_enough_data_paths(tmp_path):
    url, today = build_db(tmp_path / "small.db", n_days=4, n_tickers=4)
    rep = sr.run(days=30, url=url, today=today)
    concl = sr.conclusions(rep)
    assert all("not enough data" in c for c in concl)
    sr.format_report(rep)          # formats without numbers


def test_report_issues_only_selects(tmp_path):
    url, today = build_db(tmp_path / "ro.db", n_days=6, n_tickers=5)
    engine = sr.make_engine(url)
    seen: list[str] = []
    event.listen(engine, "before_cursor_execute", lambda c, cur, st, *a: seen.append(st))
    sr.load(engine, 30, today)
    assert seen and all(st.lstrip().upper().startswith("SELECT") for st in seen)
    for stmt in ("DELETE FROM recommendations", "UPDATE recommendations SET ticker = 'X'",
                 "INSERT INTO sectors (id, name, max_stocks) VALUES (9, 'x', 1)", "DROP TABLE sectors"):
        with pytest.raises(sr.WriteAttempt), engine.connect() as conn:
            conn.execute(text(stmt))
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM recommendations")).scalar() == 30
    engine.dispose()


def test_main_prints_report_and_fails_quietly(tmp_path, monkeypatch, capsys):
    url, today = build_db(tmp_path / "m.db", n_days=6, n_tickers=5)
    real_run = sr.run
    monkeypatch.setattr(sr, "run", lambda days, names: real_run(days, names, url=url, today=today))
    assert sr.main(["--days", "30"]) == 0
    assert "Conclusion" in capsys.readouterr().out

    def boom(*a, **k):
        raise RuntimeError("connect to postgresql://edgeflow:hunter2@db:5432/edgeflow failed")
    monkeypatch.setattr(sr, "run", boom)
    assert sr.main([]) == 1
    err = capsys.readouterr().err
    assert "hunter2" not in err and "RuntimeError" in err


# ── deploy request ───────────────────────────────────────────────────────────

def test_deploy_request_is_listed_and_read_only():
    script = (REPO / "scripts" / "deploy.sh").read_text()
    workflow = (REPO / ".github" / "workflows" / "deploy.yml").read_text()
    docs = (REPO / "docs" / "deploy.md").read_text()
    assert "signal-report" in script.split("case \"$want\" in", 1)[1].split(";;", 1)[0]
    assert "python -m services.signal_report" in script
    block = script.split('if [ "$want" = signal-report ]; then', 1)[1].split("fi\n", 1)[0]
    assert "git pull" not in block and "--build" not in block and "timeout" in block
    options = workflow.split("options: [", 1)[1].split("]", 1)[0]
    assert "signal-report" in [o.strip() for o in options.split(",")]
    assert "signal-report" in docs


@pytest.mark.skipif(os.name != "posix", reason="bash")
def test_deploy_script_syntax_and_refusal():
    script = REPO / "scripts" / "deploy.sh"
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    env = {**os.environ, "SSH_ORIGINAL_COMMAND": "x; rm -rf y"}
    assert subprocess.run(["bash", str(script)], env=env, capture_output=True).returncode == 2
