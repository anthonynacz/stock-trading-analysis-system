"""How accurate are FinBERT's stored article scores? (read-only; no model call; not advice)

    python -m services.finbert_review

FinBERT (utils/finbert.py) gives one score per article, P(positive) - P(negative), whatever company it is linked to.
This compares the stored scores with labels that already exist, per article-ticker pair, on "is this good or bad for
this company's shareholders?":

  1. the label audit's 400 pairs read by a stronger model (services/news_label_audit.py), those where the article names
     the company; the study's small model is scored on the same pairs as a yardstick;
  2. all pairs of the news event study that today's matching rule still links, labelled by the small model: a noisier
     key (it agreed with the stronger one on 84% of directions), so only for size and for where FinBERT differs.

FinBERT's class: positive above +0.3, negative below -0.3 (the bar the engine applies to its averages), else neutral.
Bar, fixed before any result (2026-12-24): 85% agreement with the stronger model on (1), the bar the small model was
held to. Prints counts only: the deploy log is public.
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from typing import Any

from sqlalchemy import bindparam, select

from services import news_event_study as ne
from services import news_label_audit as au
from services import signal_report as sr

CUT = 0.3
BAR = 0.85
CLASSES = (-1, 0, 1)
NAMES = {-1: "negative", 0: "neutral", 1: "positive"}


def side(score: float) -> int:
    return 1 if score > CUT else -1 if score < -CUT else 0


def load_scores(engine, news_ids: list[int]) -> dict[int, float | None]:
    from db.models import MarketNews
    from db.news_sets import legacy_news
    N = MarketNews.__table__
    q = select(N.c.id, N.c.sentiment_score).where(N.c.id.in_(bindparam("ids", expanding=True)), legacy_news(N))
    out: dict[int, float | None] = {}
    with engine.connect() as conn:
        for i in range(0, len(news_ids), 1000):
            for nid, s in conn.execute(q, {"ids": news_ids[i:i + 1000]}):
                out[int(nid)] = None if s is None else float(s)
    return out


def compare(rows: list[tuple[int, int]]) -> dict[str, Any]:
    """rows: (guess, truth), each -1 / 0 / 1."""
    n = len(rows)
    conf = {(g, t): 0 for g in CLASSES for t in CLASSES}
    for g, t in rows:
        conf[(g, t)] += 1
    calls = sum(v for (g, _), v in conf.items() if g)
    news = sum(v for (_, t), v in conf.items() if t)
    right = conf[(1, 1)] + conf[(-1, -1)]
    agree = (right + conf[(0, 0)]) / n if n else None
    pe = sum(sum(conf[(c, t)] for t in CLASSES) * sum(conf[(g, c)] for g in CLASSES) for c in CLASSES) / n ** 2 if n else 1
    return {"n": n, "conf": conf, "agree": agree, "kappa": None if pe >= 1 else (agree - pe) / (1 - pe),
            "calls": calls, "precision": right / calls if calls else None,
            "news": news, "recall": right / news if news else None,
            "opposite": conf[(1, -1)] + conf[(-1, 1)],
            "always_neutral": sum(conf[(g, 0)] for g in CLASSES) / n if n else None}


def separation(rows: list[tuple[float, int]]) -> float | None:
    """Chance that a truly positive article scores above a truly negative one (0.5 = no better than a coin)."""
    pos, neg = [s for s, t in rows if t > 0], [s for s, t in rows if t < 0]
    if not pos or not neg:
        return None
    r = sr._rank(sr.np.array(pos + neg, float)) + 1
    return float((r[:len(pos)].sum() - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)))


def review(engine, study: ne.Cache, store: au.Store) -> dict[str, Any]:
    from utils.scoring import compute_ticker_relevance
    man, labels = au._study(study)
    ref = {k: v for k, v in store.read("referee").items() if v}
    if not ref:
        raise ne.Stop("the label audit has not run (news-label-audit)")
    pairs = [ne.Pair(*p) for p in man["pairs"]]
    score = load_scores(engine, sorted({p.news_id for p in pairs}))
    by_key = {(p.h, p.ticker): p for p in pairs}
    out: dict[str, Any] = {"pairs": len(pairs), "no_score": sum(1 for p in pairs if score.get(p.news_id) is None),
                           "exact_zero": sum(1 for p in pairs if score.get(p.news_id) == 0.0)}
    audited = [(score[by_key[k].news_id], labels[k], r) for k, r in ref.items()
               if r["named"] and k in by_key and score.get(by_key[k].news_id) is not None]
    groups = {"all": audited, "main subject": [x for x in audited if x[2]["subject"] == "primary"],
              "not main subject": [x for x in audited if x[2]["subject"] != "primary"]}
    out["audit"] = {g: {"finbert": compare([(side(s), r["direction"]) for s, _, r in xs]),
                        "small": compare([(h["direction"], r["direction"]) for _, h, r in xs]),
                        "separation": separation([(s, r["direction"]) for s, _, r in xs])} for g, xs in groups.items()}
    companies = ne.load_companies(engine)
    by_type: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for i in range(0, len(pairs), 5000):
        chunk = pairs[i:i + 5000]
        for it in ne.load_items(engine, chunk, companies):
            lab, s = labels.get((it.h, it.ticker)), score.get(by_key[(it.h, it.ticker)].news_id)
            if not isinstance(lab, dict) or s is None:
                continue
            if compute_ticker_relevance(it.ticker, it.company, it.headline, it.summary, [], False)[0] < 0.7:
                continue
            by_type[lab["event_type"]].append((side(s), lab["direction"]))
    out["types"] = {t: compare(r) for t, r in by_type.items()}
    out["large"] = compare([x for r in by_type.values() for x in r])
    return out


def _p(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.0f}%"


def _line(tag: str, c: dict[str, Any]) -> str:
    lo, hi = au.wilson(c["agree"], c["n"])
    return (f"  {tag}: agrees {_p(c['agree'])} [{_p(lo)}, {_p(hi)}] (n {c['n']}; always neutral would score "
            f"{_p(c['always_neutral'])}), kappa {'n/a' if c['kappa'] is None else format(c['kappa'], '.2f')}; right when it "
            f"takes a side {_p(c['precision'])} of {c['calls']}; finds {_p(c['recall'])} of {c['news']} good / bad; "
            f"opposite {c['opposite']}")


def format_report(r: dict[str, Any]) -> list[str]:
    L = ["FinBERT review (services/finbert_review.py; read-only; counts only; measured, not advice)",
         f"  {r['pairs']} article-stock pairs; no stored score {r['no_score']}, score exactly zero {r['exact_zero']}",
         "1. Against the stronger model, pairs where the article names the company"]
    for g, a in r["audit"].items():
        L += [f" {g}:", _line("FinBERT    ", a["finbert"]), _line("small model", a["small"]),
              f"  FinBERT ranks a good article above a bad one {_p(a['separation'])} of the time (coin = 50%)"]
    c = r["audit"]["all"]["finbert"]
    L.append(" FinBERT says -> stronger model says: " + "; ".join(
        f"{NAMES[g]} -> " + ", ".join(f"{NAMES[t]} {c['conf'][(g, t)]}" for t in CLASSES) for g in CLASSES))
    L += ["2. Against the small model's labels, every pair today's matching still links (noisier key)",
          _line("FinBERT", r["large"])]
    for t, x in sorted(r["types"].items(), key=lambda kv: -kv[1]["n"]):
        L.append(f"  {t:<24} n {x['n']:>6}  agrees {_p(x['agree']):>4}  right when it takes a side {_p(x['precision']):>4} of "
                 f"{x['calls']:>5}  finds {_p(x['recall']):>4}  opposite {x['opposite']}")
    ok = c["agree"] is not None and c["agree"] >= BAR
    L.append(f"VERDICT: FinBERT agrees with the stronger model on {_p(c['agree'])} of named pairs, bar {_p(BAR)}: "
             + ("accurate enough" if ok else "not accurate enough"))
    return L


def main(argv: list[str] | None = None, *, url: str | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.finbert_review", description=__doc__.splitlines()[0])
    ap.add_argument("--dir", default=au.DEFAULT_DIR)
    ap.add_argument("--study-dir", default=ne.DEFAULT_DIR)
    args = ap.parse_args(argv)
    try:
        engine = sr.make_engine(url)
        try:
            r = review(engine, ne.Cache(args.study_dir), au.Store(args.dir))
        finally:
            engine.dispose()
        print("\n".join(format_report(r)), flush=True)
        return 0
    except ne.Stop as e:
        print(f"finbert review: {e}", flush=True)
        return 3
    except Exception as e:  # noqa: BLE001 - one masked line for the public log
        print(f"finbert review failed: {type(e).__name__}: {ne.mask(e)}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
