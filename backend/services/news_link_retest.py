"""Does the news sentiment signal work once articles are linked to the right stocks? (read-only; not advice)

    python -m services.news_link_retest [--days 180]

Until 2026-12-24 an article was linked to a stock when an ordinary word looked like its ticker or name ("on" -> ON),
so the 48-hour FinBERT average, and the 2026-12-18 measurement of it (services/signal_report.py), was partly about
other companies. This report recomputes that average for every stored recommendation over the same articles, the same
48 h window, the same no-look-ahead rule and the same cap of 100 articles, changing only the links:

  stored     the links as they were stored (the baseline, what the engine scored)
  corrected  the links today's rule makes (utils/company_match.py): a named company, or an article the provider returned
             when this very ticker was searched (those stay linked at 0.5, as in the live scan)
  named      only articles that name the company (relevance >= 0.7)

Each average becomes the engine's signals again (above +0.3 "positive", below -0.3 "negative") and is scored with the
signal report's machinery: next session's open to the close of the k-th session, minus SPY.

Fixed before any result was seen (2026-12-24). The news points are SUPPORTED only if, for `corrected`:
  A  the information coefficient at T+5 is positive with t >= 2 over the whole sample and positive in both halves; and
  B  positive episodes beat, or negative episodes lag, the other names of the same day at T+5: 95% interval above zero
     over the whole sample and the right sign in both halves.
Everything else printed is context. The matching rule was built on public headlines without looking at any return.
Prints counts, tickers and aggregates only: the deploy log is public.
"""
from __future__ import annotations

import argparse
import signal as _signal
import sys
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from typing import Any

import numpy as np
from sqlalchemy import bindparam, select

from services import signal_report as sr

SETS = ("stored", "corrected", "named")
THRESHOLD = 0.3                    # recommendation_engine's bar for the news signals
SEARCHED_RELEVANCE = 0.5           # API_RELATED: every provider tags the ticker that was searched
VERDICT_K = 5
T_BAR = 2.0
POS, NEG = sr.NEWS_SIGNALS


def new_relevance(ticker: str, company: str | None, headline: str, summary: str | None, searched: str | None) -> float:
    from utils.scoring import compute_ticker_relevance
    return compute_ticker_relevance(ticker, company, headline or "", summary,
                                    [ticker] if searched == ticker else [], searched == ticker)[0]


def load_links(engine, tickers: set[str], since: date, today: date) -> tuple[dict[str, dict[str, sr.Articles]], Counter]:
    """{set: {ticker: Articles}} over the stored links, and how many links each set keeps."""
    from db.models import MarketNews, NewsTickerRelevance, UniverseStock
    from db.news_sets import legacy_news
    N, NR, U = MarketNews.__table__, NewsTickerRelevance.__table__, UniverseStock.__table__
    out: dict[str, dict[str, sr.Articles]] = {s: defaultdict(sr.Articles) for s in SETS}
    n: Counter = Counter()
    q = (select(NR.c.ticker, N.c.published_at, N.c.detected_at, N.c.sentiment_score, NR.c.relevance_score, N.c.headline,
                N.c.summary, N.c.ticker.label("searched"))
         .select_from(N.join(NR, NR.c.news_id == N.c.id))
         .where(N.c.published_at >= bindparam("lo"), N.c.published_at < bindparam("hi"), legacy_news(N)))
    lo = datetime(since.year, since.month, since.day, tzinfo=timezone.utc) - timedelta(hours=sr.WINDOW_H + 24)
    end = datetime(today.year, today.month, today.day, tzinfo=timezone.utc) + timedelta(days=2)
    with engine.connect() as conn:
        company = {t: c for t, c in conn.execute(select(U.c.ticker, U.c.company_name))}
        while lo < end:
            hi = min(end, lo + timedelta(days=sr.NEWS_CHUNK_DAYS))
            rows = conn.execution_options(stream_results=True, yield_per=sr.STREAM_ROWS).execute(q, {"lo": lo, "hi": hi})
            for t, pub, det, s, rel, head, summ, searched in rows:
                if t not in tickers or pub is None:
                    continue
                pub = sr._utc(pub)
                new = new_relevance(t, company.get(t), head, summ, searched)
                for name, r in (("stored", float(rel or 0)), ("corrected", new), ("named", new if new >= 0.7 else 0.0)):
                    if name != "stored" and r <= 0:
                        continue
                    n[name] += 1
                    a = out[name][t]
                    a.ts.append(pub.timestamp())
                    a.detected.append((sr._utc(det) or pub).timestamp())
                    a.sent.append(float(s) if s is not None else 0.0)
                    a.rel.append(r)
                    a.key.append("")
            lo = hi
    for per in out.values():
        for a in per.values():
            a.sort()
    return out, n


def signal_of(avg: float | None) -> str | None:
    return None if avg is None else POS if avg > THRESHOLD else NEG if avg < -THRESHOLD else None


def rescore(recs: list[sr.Rec], arts: dict[str, sr.Articles]) -> tuple[list[sr.Rec], dict[int, float | None]]:
    """The recs carrying only this set's news signal, with their episodes, and each rec's average."""
    avg = {r.id: sr.sentiment_variants(arts.get(r.ticker), r.gen)[0]["engine"] for r in recs}
    out = [replace(r, signals={s: (1.0 if s == POS else -1.0, "")} if (s := signal_of(avg[r.id])) else {}, episode={})
           for r in recs]
    sr.mark_episodes(out)
    return out, avg


def split(recs: list[sr.Rec]) -> tuple[set[date], set[date]]:
    ds = sorted({r.date for r in recs})
    return set(ds[:len(ds) // 2]), set(ds[len(ds) // 2:])


def evaluate(recs: list[sr.Rec], links: dict[str, dict[str, sr.Articles]]) -> dict[str, Any]:
    """recs must already carry their forward returns."""
    parts = {"whole": {r.date for r in recs}, **dict(zip(("first", "second"), split(recs)))}
    out: dict[str, Any] = {"sets": {}, "dates": len(parts["whole"]), "recs": len(recs)}
    avgs, daily = {}, {}
    for name in SETS:
        rr, avg = rescore(recs, links[name])
        avgs[name] = avg
        have = [r for r in rr if avg[r.id] is not None]
        o: dict[str, Any] = {"covered": len(have), "signals": Counter(s for r in rr for s in r.signals), "ic": {}, "sig": {}}
        for part, ds in parts.items():
            sub = [r for r in rr if r.date in ds]
            for k in sr.HORIZONS:
                pts = [(r.date, avg[r.id], y) for r in sub
                       if avg[r.id] is not None and (y := sr._val(r, "open", k, "spy")) is not None]
                ic = sr.information_coefficient(pts, k)
                daily[(name, part, k)] = ic.pop("per_date")
                o["ic"][(part, k)] = ic
                for s, d in ((POS, 1), (NEG, -1)):
                    o["sig"][(part, k, s)] = {**sr.same_day_diff(sub, s, d, "open", k, "spy", episodes_only=True),
                                              "episodes": sum(1 for r in sub if r.episode.get(s)
                                                              and sr._val(r, "open", k, "spy") is not None)}
        out["sets"][name] = o
    for name in SETS[1:]:
        for k in sr.HORIZONS:
            a, b = daily[(name, "whole", k)], daily[("stored", "whole", k)]
            diffs = [a[d] - b[d] for d in sorted(set(a) & set(b))]
            out["sets"][name].setdefault("vs", {})[k] = (float(np.mean(diffs)) if diffs else None,
                                                         sr.newey_west_t(diffs, k - 1) if len(diffs) >= 3 else None)
    s0, s1 = ({i: signal_of(a) for i, a in avgs[x].items()} for x in ("stored", "corrected"))
    out["changed"] = {"kept": sum(1 for i in s0 if s0[i] and s0[i] == s1[i]),
                      "lost": sum(1 for i in s0 if s0[i] and not s1[i]),
                      "gained": sum(1 for i in s0 if s1[i] and not s0[i]),
                      "flipped": sum(1 for i in s0 if s0[i] and s1[i] and s0[i] != s1[i])}
    out["verdict"] = verdict(out["sets"]["corrected"])
    return out


def verdict(c: dict[str, Any]) -> dict[str, str]:
    """The rule in the module docstring, on the corrected links only."""
    k = VERDICT_K
    ics = [c["ic"][(p, k)] for p in ("whole", "first", "second")]
    if any(i["dates"] < sr.MIN_DATES or i["ic"] is None for i in ics):
        a = "NOT ENOUGH DATA"
    else:
        a = "PASS" if (ics[0]["t"] or 0) >= T_BAR and all(i["ic"] > 0 for i in ics) else "FAIL"
    b = {}
    for s in (POS, NEG):
        x = [c["sig"][(p, k, s)] for p in ("whole", "first", "second")]
        if x[0]["episodes"] < sr.MIN_EPISODES or x[0]["dates"] < sr.MIN_DATES or any(i["diff"] is None for i in x):
            b[s] = "NOT ENOUGH DATA"
        else:
            b[s] = "PASS" if x[0]["ci"] and x[0]["ci"][0] > 0 and all(i["diff"] > 0 for i in x) else "FAIL"
    both = [a, *b.values()]
    final = ("SUPPORTED" if a == "PASS" and "PASS" in b.values() else
             "NOT ENOUGH DATA" if a == "NOT ENOUGH DATA" or all(v == "NOT ENOUGH DATA" for v in both) else "NOT SUPPORTED")
    return {"A": a, "B positive": b[POS], "B negative": b[NEG], "final": final}


def _f(x: float | None, fmt: str) -> str:
    return "n/a" if x is None else format(x, fmt)


def format_report(ev: dict[str, Any], n: Counter) -> list[str]:
    ch = ev["changed"]
    L = ["News signal re-test with corrected article links (services/news_link_retest.py; read-only; not advice)",
         f"  {ev['recs']} recs on {ev['dates']} dates. Links: stored {n['stored']}, corrected {n['corrected']} "
         f"({100 * n['corrected'] / max(1, n['stored']):.0f}%), naming the company {n['named']}.",
         f"  Rec days with a news signal: {ch['kept']} keep it, {ch['lost']} lose it, {ch['gained']} gain one, "
         f"{ch['flipped']} change sign.",
         "  Returns: next open to close of T+k minus SPY. IC = daily rank correlation of the average with the return."]
    for name in SETS:
        o = ev["sets"][name]
        L.append(f"{name.upper()}: average exists on {o['covered']} rec days; positive {o['signals'][POS]}, negative "
                 f"{o['signals'][NEG]}")
        for k in sr.HORIZONS:
            ics = "; ".join(f"{p} {_f(o['ic'][(p, k)]['ic'], '+.3f')} (t {_f(o['ic'][(p, k)]['t'], '+.1f')})"
                            for p in ("whole", "first", "second"))
            vs = o.get("vs", {}).get(k)
            L.append(f"  T+{k:<2} IC {ics}" + (f"; minus stored {_f(vs[0], '+.3f')} (t {_f(vs[1], '+.1f')})" if vs else ""))
            for s, tag in ((POS, "positive beats others by"), (NEG, "negative lags others by ")):
                x = [o["sig"][(p, k, s)] for p in ("whole", "first", "second")]
                ci = x[0]["ci"]
                L.append(f"       {tag} {sr._bp(x[0]['diff'])} bp "
                         + (f"[{sr._bp(ci[0]).strip()}, {sr._bp(ci[1]).strip()}]" if ci else "[n/a]")
                         + f", {x[0]['episodes']} episodes; halves {sr._bp(x[1]['diff']).strip()} / {sr._bp(x[2]['diff']).strip()}")
    v = ev["verdict"]
    L.append(f"VERDICT (corrected links, T+{VERDICT_K}; rule fixed before the result): A ranking {v['A']}; B positive signal "
             f"{v['B positive']}, negative signal {v['B negative']} -> news points {v['final']}")
    L.append("Caveats: one period of about six months; no costs or options; the names are the engine's own recs; other signals "
             "in the score are not re-tested; articles the provider returned for a search stay linked, as they do live.")
    return L


def run(days: int = sr.DEFAULT_DAYS, url: str | None = None, today: date | None = None) -> tuple[dict, Counter]:
    today = today or datetime.now(sr.ET).date()
    engine = sr.make_engine(url)
    try:
        recs, bars, outcomes, _ = sr.load(engine, days, today)
        if not recs or not bars.cal:
            raise RuntimeError("no recommendations or no SPY bars")
        links, n = load_links(engine, {r.ticker for r in recs}, today - timedelta(days=days), today)
    finally:
        engine.dispose()
    sr.forward_returns(recs, bars, outcomes)
    return evaluate(recs, links), n


def _on_alarm(signum, frame):  # noqa: ANN001
    raise SystemExit(f"news link re-test: stopped at the {sr.TIME_LIMIT_S} s time limit")


def main(argv: list[str] | None = None, *, url: str | None = None, today: date | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.news_link_retest", description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=sr.DEFAULT_DAYS)
    args = ap.parse_args(argv)
    if hasattr(_signal, "SIGALRM"):
        _signal.signal(_signal.SIGALRM, _on_alarm)
        _signal.alarm(sr.TIME_LIMIT_S)
    try:
        print("\n".join(format_report(*run(args.days, url, today))), flush=True)
        return 0
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - one masked line for the public log
        print(f"news link re-test failed: {type(exc).__name__}: {sr._mask(str(exc))}", file=sys.stderr, flush=True)
        return 1
    finally:
        if hasattr(_signal, "SIGALRM"):
            _signal.alarm(0)


if __name__ == "__main__":
    sys.exit(main())
