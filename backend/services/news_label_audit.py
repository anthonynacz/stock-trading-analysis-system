"""Were the news event study's labels right? (offline audit; read-only for production; not advice)

The study (services/news_event_study.py) only checked that every answer had a valid format. This audit draws a fixed,
seeded sample of its article-ticker pairs and compares three readings of the same text:

- **referee**: a stronger model (REFEREE_MODEL) labels the pair with the study's own instructions, without seeing the
  study's answer, and also says whether the article names this company at all (a wrong link: "buy now" for NOW);
- **repeat**: the study's model labels it again with the identical request shape: its own run-to-run noise, the
  baseline the anonymised control lacked;
- **owner**: the owner reads JUDGE_N of them blind in a terminal on the server (`judge`), because a model referee can be
  wrong too.

It also applies today's matching rule (utils/company_match.py) to every pair of the study and counts how many links it
would no longer make. No model is needed for that part.

Sample: SAMPLE_PER_STRATUM pairs that counted in the event score ("qualifying") and as many that did not, because only
6% qualify; whole-sample figures are weighted back to the study's shares. The verdict bar, fixed before any audit label
exists: direction agreement with the referee of at least 85% among qualifying pairs (the study's own bar for its
anonymised control). Below it the study's FAIL says little about event-based news.

Stages: preflight, run (resumable, one at a time), status, report, judge. Labels, state and the owner's answers go to
RADAR_BACKUP_DIR/news-label-audit, never the database. Only `judge` shows article text, on the owner's own terminal;
everything else prints counts, because the deploy log is public. Spend: at most AUDIT_MAX_DOLLARS, counted from the
API's usage across resumes, and a request is sent only when its worst case still fits.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from services import news_event_study as ne
from services import signal_report as sr

REFEREE_MODEL = "claude-opus-5-6"
REPEAT_MODEL = ne.MODEL
# USD per million tokens (input, output): Anthropic's model table as cached 2026-12-10.
PRICES = {REFEREE_MODEL: (4.0, 20.0), REPEAT_MODEL: (ne.PRICE_INPUT_PER_MTOK, ne.PRICE_OUTPUT_PER_MTOK)}
AUDIT_MAX_DOLLARS = 5.0            # approved by the owner on 2026-12-24; raising it needs a new approval
SAMPLE_PER_STRATUM = 200
SAMPLE_SEED = 20261224
JUDGE_N = 30
DIRECTION_BAR = 0.85
REFEREE_MAX_TOKENS = 4000          # includes the referee's thinking, which cannot be turned off
MAX_FAILURES = 5
DEFAULT_DIR = os.path.join(ne.BACKUP_DIR, "news-label-audit")
RUNS = ("repeat", "referee")       # the cheap one first
NAMED = ("yes", "no")

REFEREE_PROMPT = ne.SYSTEM_PROMPT.replace(
    "- confidence: how sure you are of these labels.",
    "- confidence: how sure you are of these labels.\n"
    "- names_company: yes if the headline or summary names this company, its ticker, or a product or unit that is "
    "clearly its own; no if it does not, including when an ordinary word merely looks like the name or ticker "
    "(\"buy now\" is not ServiceNow, \"price target\" is not Target, a different bank is not Bank of America).")
assert REFEREE_PROMPT != ne.SYSTEM_PROMPT


def referee_schema() -> dict[str, Any]:
    s = json.loads(json.dumps(ne.OUTPUT_SCHEMA))
    item = s["properties"]["items"]["items"]
    item["properties"]["names_company"] = {"type": "string", "enum": list(NAMED)}
    item["required"].append("names_company")
    return s


def build_request(run: str, items: list[ne.Item]) -> dict[str, Any]:
    if run == "repeat":
        return ne.build_request(items)
    return {"model": REFEREE_MODEL, "max_tokens": REFEREE_MAX_TOKENS, "system": REFEREE_PROMPT,
            "messages": [{"role": "user", "content": ne.render_user(items)}],
            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": referee_schema()}}}


def parse(run: str, raw: str, n: int) -> dict[int, dict]:
    """{id: label}; the referee's labels carry `named` (bool). Anything off the enumerations is dropped."""
    if run == "repeat":
        return ne.parse_labels(raw, n)[0]
    try:
        items = json.loads(raw)["items"]
        named = {it["id"]: it.pop("names_company") for it in items}
    except (ValueError, TypeError, KeyError, AttributeError):
        return {}
    good, _ = ne.parse_labels(json.dumps({"items": items}), n)
    return {i: {**lab, "named": named[i] == "yes"} for i, lab in good.items() if named.get(i) in NAMED}


class Store(ne.Cache):
    """The study's cache class on the audit's own directory, with one label file per run."""

    def path(self, name: str) -> Path:
        return self.root / f"{name}.jsonl"

    def read(self, name: str) -> dict[tuple[str, str], Any]:
        out: dict[tuple[str, str], Any] = {}
        if self.path(name).exists():
            for line in self.path(name).read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                    out[(r["h"], r["t"])] = r["l"]
                except (ValueError, KeyError, TypeError):
                    continue                       # a torn last line of a killed process
        return out

    def add(self, name: str, rows: list[tuple[tuple[str, str], Any]]) -> None:
        with open(self.path(name), "a", encoding="utf-8") as fh:
            for (h, t), lab in rows:
                fh.write(json.dumps({"h": h, "t": t, "l": lab}, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())


def draw_sample(labels: dict[tuple[str, str], Any]) -> list[tuple[str, str]]:
    """The fixed sample: SAMPLE_PER_STRATUM qualifying and as many other labelled pairs, seeded, order shuffled."""
    keys = sorted(k for k, v in labels.items() if isinstance(v, dict))
    q = [k for k in keys if ne.qualifies(labels[k])]
    rest = [k for k in keys if not ne.qualifies(labels[k])]
    rng = random.Random(SAMPLE_SEED)
    out = rng.sample(q, min(SAMPLE_PER_STRATUM, len(q))) + rng.sample(rest, min(SAMPLE_PER_STRATUM, len(rest)))
    rng.shuffle(out)
    return out


def worst_case(run: str, items: list[ne.Item]) -> float:
    """Upper bound of one request in dollars: a character count that cannot undercount tokens by much, full output."""
    req = build_request(run, items)
    chars = len(req["system"]) + len(req["messages"][0]["content"]) + len(json.dumps(req["output_config"]))
    pin, pout = PRICES[req["model"]]
    return ((chars / 2.0 + 1000) * pin + req["max_tokens"] * pout) / 1e6


def _study(study: ne.Cache) -> tuple[dict, dict]:
    if not ne.classification_finished(study):
        raise ne.Stop("the study's classification has not finished (news-event-report)")
    return study.manifest(), study.labels(False)


def load_items(engine, man: dict, keys: list[tuple[str, str]]) -> dict[tuple[str, str], ne.Item]:
    want = set(keys)
    pairs = [p for p in (ne.Pair(*x) for x in man["pairs"]) if (p.h, p.ticker) in want]
    return {(it.h, it.ticker): it for it in ne.load_items(engine, pairs, ne.load_companies(engine))}


def send(store: Store, client: Any, run: str, items: list[ne.Item], sleep: Callable[[float], None]) -> dict[int, dict]:
    import anthropic
    for attempt in range(MAX_FAILURES):
        u = store.usage()
        if u["dollars"] + worst_case(run, items) > AUDIT_MAX_DOLLARS:
            raise ne.Stop(f"budget reached (spent ${u['dollars']:.2f} of ${AUDIT_MAX_DOLLARS:.2f})")
        try:
            resp = client.messages.create(**build_request(run, items))
        except anthropic.BadRequestError as e:
            raise ne.Stop(f"the API rejected the {run} request (400): {ne.mask(e)}") from None
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError) as e:
            raise ne.Stop(f"the API refused the {run} request ({type(e).__name__})") from None
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            print(f"{ne._iso()} {run} request failed: {type(e).__name__} ({attempt + 1})", flush=True)
            sleep(20)
            continue
        us = resp.usage
        i = sum(int(getattr(us, f, 0) or 0) for f in ("input_tokens", "cache_creation_input_tokens",
                                                      "cache_read_input_tokens"))
        o = int(getattr(us, "output_tokens", 0) or 0)
        pin, pout = PRICES[build_request(run, items[:1])["model"]]
        u = store.usage()
        store.set_state(usage={"requests": u["requests"] + 1, "input_tokens": u["input_tokens"] + i,
                               "output_tokens": u["output_tokens"] + o,
                               "dollars": round(u["dollars"] + (i * pin + o * pout) / 1e6, 6)})
        if getattr(resp, "stop_reason", None) != "end_turn":     # refusal, max_tokens, schema_enforcement_failed
            return {}
        return parse(run, ne._extract_text(resp), len(items))
    raise ne.Stop(f"{MAX_FAILURES} failed requests in a row")


def stage_run(store: Store, study: ne.Cache, *, url: str | None = None, client: Any = None,
              sleep: Callable[[float], None] = time.sleep) -> dict[str, int]:
    man, labels = _study(study)
    keys = draw_sample(labels)
    engine = sr.make_engine(url)
    try:
        items = load_items(engine, man, keys)
    finally:
        engine.dispose()
    if client is None:
        try:
            client = ne.make_client()
        except Exception as e:  # noqa: BLE001
            raise ne.Stop(f"no usable ANTHROPIC_API_KEY ({type(e).__name__})") from None
    done: dict[str, int] = {}
    for run in RUNS:
        for size in (ne.BATCH_SIZE, 1):            # what a batch left unparsed is sent once more, alone
            have = store.read(run)
            todo = [items[k] for k in keys if k in items and k not in have]
            for b in ne.batches(todo, size):
                got = send(store, client, run, b, sleep)
                rows = [((b[i - 1].h, b[i - 1].ticker), lab) for i, lab in got.items()]
                if size == 1 and not rows:
                    rows = [((b[0].h, b[0].ticker), None)]
                store.add(run, rows)
        done[run] = sum(1 for v in store.read(run).values() if v)
        print(f"{ne._iso()} {run}: {done[run]}/{len(keys)} labelled", flush=True)
    return done


# ── Report ───────────────────────────────────────────────────────────────────

def agreement(a: dict, b: dict, keys: list, f: str) -> tuple[float | None, int]:
    both = [(a[k][f], b[k][f]) for k in keys if a.get(k) and b.get(k)]
    return (sum(x == y for x, y in both) / len(both) if both else None), len(both)


def kappa(a: dict, b: dict, keys: list, f: str) -> float | None:
    """Cohen's kappa: agreement beyond what the two label mixes give by chance (0 = chance, 1 = perfect)."""
    both = [(a[k][f], b[k][f]) for k in keys if a.get(k) and b.get(k)]
    if not both:
        return None
    n = len(both)
    ca, cb = Counter(x for x, _ in both), Counter(y for _, y in both)
    pe = sum(ca[v] * cb[v] for v in ca) / n ** 2
    return None if pe >= 1 else (sum(x == y for x, y in both) / n - pe) / (1 - pe)


def wilson(p: float | None, n: int) -> tuple[float, float]:
    if p is None or not n:
        return 0.0, 1.0
    z, d = 1.96, 1 + 1.96 ** 2 / n
    c, h = p + z * z / (2 * n), z * (p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5
    return (c - h) / d, (c + h) / d


def link_check(engine, man: dict, labels: dict) -> dict[str, Any]:
    """Today's matching rule on every pair of the study: how many links it no longer makes (>= 0.7), and what the
    study's model had said about those."""
    from utils.scoring import compute_ticker_relevance
    companies = ne.load_companies(engine)
    pairs = [ne.Pair(*x) for x in man["pairs"]]
    out: dict[str, Any] = {"n": 0, "dropped": 0, "by_ticker": Counter(), "total": Counter(), "dropped_subject": Counter(),
                           "qual": 0, "qual_dropped": 0}
    for i in range(0, len(pairs), 5000):
        for it in ne.load_items(engine, pairs[i:i + 5000], companies):
            lab = labels.get((it.h, it.ticker))
            q = isinstance(lab, dict) and ne.qualifies(lab)
            out["n"] += 1
            out["total"][it.ticker] += 1
            out["qual"] += q
            if compute_ticker_relevance(it.ticker, it.company, it.headline, it.summary, [], False)[0] < 0.7:
                out["dropped"] += 1
                out["by_ticker"][it.ticker] += 1
                out["qual_dropped"] += q
                if isinstance(lab, dict):
                    out["dropped_subject"][lab["subject"]] += 1
    return out


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.0f}%"


def _share(vals: list[bool]) -> float | None:
    return sum(vals) / len(vals) if vals else None


def format_report(labels: dict, store: Store, links: dict[str, Any] | None) -> list[str]:
    keys = draw_sample(labels)
    qual = [k for k in keys if ne.qualifies(labels[k])]
    rest = [k for k in keys if not ne.qualifies(labels[k])]
    parsed = [v for v in labels.values() if isinstance(v, dict)]
    wq = sum(ne.qualifies(v) for v in parsed) / len(parsed)
    ref, rep = store.read("referee"), store.read("repeat")
    L = ["News label audit (docs/news-event-study.md; counts only; measured, not advice)",
         f"  sample: {len(qual)} pairs that counted in the event score, {len(rest)} that did not; whole = weighted by the "
         f"study's shares ({_pct(wq)} counted). Referee {REFEREE_MODEL}, repeat {REPEAT_MODEL}."]
    for name, other in (("referee (a stronger model, blind)", ref), ("repeat (the study's model again)", rep)):
        L.append(f"Study labels vs {name}: agreement counted / not counted / whole [kappa on all]")
        for f in ("direction", "subject", "event_type", "novelty", "materiality"):
            a, n1 = agreement(labels, other, qual, f)
            b, n2 = agreement(labels, other, rest, f)
            w = None if a is None or b is None else wq * a + (1 - wq) * b
            k = kappa(labels, other, keys, f)
            L.append(f"  {f:<12} {_pct(a)} (n {n1}) / {_pct(b)} (n {n2}) / {_pct(w)}"
                     f"  [{'n/a' if k is None else format(k, '.2f')}]")
    conf = Counter((labels[k]["direction"], ref[k]["direction"]) for k in keys if ref.get(k))
    names = {-1: "negative", 0: "neutral", 1: "positive"}
    L.append("Direction, study -> referee (counts): " + "; ".join(
        f"{names[s]} -> " + ", ".join(f"{names[r]} {conf[(s, r)]}" for r in (-1, 0, 1)) for s in (-1, 0, 1)))
    still = _share([ne.qualifies(ref[k]) for k in qual if ref.get(k)])
    missed = _share([ne.qualifies(ref[k]) for k in rest if ref.get(k)])
    L.append(f"Counted by the study and also by the referee: {_pct(still)}; not counted by the study but the referee "
             f"would: {_pct(missed)}")
    nq, nr = (_share([not ref[k]["named"] for k in ks if ref.get(k)]) for ks in (qual, rest))
    if nq is not None and nr is not None:
        L.append(f"Wrong links (referee: the article does not name this company): counted {_pct(nq)}, not counted "
                 f"{_pct(nr)}, whole {_pct(wq * nq + (1 - wq) * nr)}")
    if links and links["n"]:
        L.append(f"Today's matching rule on all {links['n']} pairs: {links['dropped']} links no longer made "
                 f"({_pct(links['dropped'] / links['n'])}); among pairs that counted {links['qual_dropped']} of "
                 f"{links['qual']}; study's subject for the dropped: "
                 + ", ".join(f"{s} {c}" for s, c in links["dropped_subject"].most_common()))
        L.append("  most affected: " + ", ".join(f"{t} {c}/{links['total'][t]}"
                                                for t, c in links["by_ticker"].most_common(12)))
    L += judge_lines(labels, store, ref)
    a, n = agreement(labels, ref, qual, "direction")
    lo, hi = wilson(a, n)
    if a is None or n < 0.9 * len(qual):
        L.append("VERDICT: not enough audited labels yet")
    else:
        L.append(f"VERDICT: direction agreement on counted pairs {_pct(a)} [{_pct(lo)}, {_pct(hi)}], bar "
                 f"{_pct(DIRECTION_BAR)}: " + ("labels good enough; the study's result stands" if a >= DIRECTION_BAR else
                                              "labels too unreliable; the study's FAIL says little about event news"))
    return L


def judge_lines(labels: dict, store: Store, ref: dict) -> list[str]:
    own = {k: v for k, v in store.read("owner").items() if v}
    if not own:
        return ["Owner's own reading: none yet (scripts/news-judge.sh on the server)"]
    ok = [k for k in own if own[k]["named"]]
    s = _share([labels[k]["direction"] == own[k]["direction"] for k in ok])
    r = _share([ref[k]["direction"] == own[k]["direction"] for k in ok if ref.get(k)])
    return [f"Owner's own reading ({len(own)} pairs; half chosen where the models disagree, so not a rate for all pairs): "
            f"wrong links {len(own) - len(ok)}; on the others the study's direction matches {_pct(s)}, the referee's {_pct(r)}"]


# ── The owner's reading (terminal) ───────────────────────────────────────────

def judge_sample(labels: dict, ref: dict) -> list[tuple[str, str]]:
    """JUDGE_N sampled pairs: half where study and referee differ on direction, half where they agree; shuffled."""
    keys = [k for k in draw_sample(labels) if ref.get(k)]
    diff = [k for k in keys if labels[k]["direction"] != ref[k]["direction"]]
    same = [k for k in keys if labels[k]["direction"] == ref[k]["direction"]]
    out = diff[:JUDGE_N // 2]
    out += same[:JUDGE_N - len(out)]
    random.Random(SAMPLE_SEED + 1).shuffle(out)
    return out


def stage_judge(store: Store, study: ne.Cache, *, url: str | None = None, ask: Callable[[str], str] = input) -> int:
    man, labels = _study(study)
    todo = [k for k in judge_sample(labels, store.read("referee")) if k not in store.read("owner")]
    if not todo:
        print("Nothing to judge: the audit has not run yet, or all are done.")
        return 0
    engine = sr.make_engine(url)
    try:
        items = load_items(engine, man, todo)
    finally:
        engine.dispose()
    todo = [k for k in todo if k in items]
    print(f"{len(todo)} articles. For each: is the news good, bad or neutral FOR THIS COMPANY's shareholders?\n"
          "g = good, b = bad, n = neutral or unclear, x = the article is not about this company at all, q = stop "
          "(your answers are kept).")
    answers = {"g": 1, "b": -1, "n": 0, "x": 0}
    count = 0
    for i, k in enumerate(todo, 1):
        it = items[k]
        clean = lambda s: "".join(c for c in " ".join((s or "").split()) if c.isprintable())  # noqa: E731
        print(f"\n[{i}/{len(todo)}] {it.ticker}  {clean(it.company)}\n  {clean(it.headline)}\n  {clean(it.summary)[:600]}")
        while (a := ask("g / b / n / x / q > ").strip().lower()[:1]) not in (*answers, "q"):
            pass
        if a == "q":
            break
        store.add("owner", [(k, {"direction": answers[a], "named": a != "x"})])
        count += 1
    print(f"Saved {count}. The news-label-report request shows the result.")
    return count


# ── CLI ──────────────────────────────────────────────────────────────────────

def finished(store: Store, study: ne.Cache) -> bool:
    keys = draw_sample(study.labels(False))
    return bool(keys) and all(sum(k in got for k in keys) >= 0.98 * len(keys) for got in map(store.read, RUNS))


def status_lines(store: Store) -> list[str]:
    st, u = store.state(), store.usage()
    status = st.get("status", "never started")
    if status == "running" and not store.locked_by_other():
        status = "interrupted: start again to resume"
    return [f"news label audit: {status}" + (f"; {st['message']}" if st.get("message") else ""),
            "  labelled: " + ", ".join(f"{r} {sum(1 for v in store.read(r).values() if v)}" for r in RUNS)
            + f" of {2 * SAMPLE_PER_STRATUM}; owner {len(store.read('owner'))} of {JUDGE_N}",
            f"  spent (API usage): {u['requests']} requests, ${u['dollars']:.2f} of the approved ${AUDIT_MAX_DOLLARS:.2f}"]


def main(argv: list[str] | None = None, *, url: str | None = None, client: Any = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m services.news_label_audit", description=__doc__.splitlines()[0])
    ap.add_argument("stage", choices=["preflight", "run", "status", "report", "judge"])
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--study-dir", default=ne.DEFAULT_DIR)
    ap.add_argument("--log", action="store_true", help="run: write output to the audit's log.txt (detached)")
    args = ap.parse_args(argv)
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    store, study = Store(args.dir), ne.Cache(args.study_dir)
    try:
        if args.stage == "status":
            print("\n".join(status_lines(store)))
            return 0
        if args.stage == "judge":
            stage_judge(store, study, url=url)
            return 0
        if args.stage == "preflight":
            if store.locked_by_other():
                raise ne.Stop("already running (news-label-report shows its progress)")
            if not ne.key_present() and client is None:
                raise ne.Stop("ANTHROPIC_API_KEY is not set in this container")
            _study(study)
            print("news label audit: ok to start")
            return 0
        if args.stage == "report":
            print("\n".join(status_lines(store)))
            man, labels = _study(study)
            engine = sr.make_engine(url)
            try:
                links = link_check(engine, man, labels)
            finally:
                engine.dispose()
            print("\n".join(format_report(labels, store, links)), flush=True)
            return 0
        store.init()
        if args.log:
            sys.stdout = sys.stderr = open(store.log_path, "a", buffering=1, encoding="utf-8")
        ne._be_nice()
        with store.lock():
            store.set_state(status="running", started_at=ne._iso(), message="")
            try:
                done = stage_run(store, study, url=url, client=client)
                store.set_state(status="finished" if finished(store, study) else "stopped", message=json.dumps(done))
                return 0
            except ne.Stop as e:
                store.set_state(status="stopped", message=str(e))
                raise
            except Exception as e:  # noqa: BLE001
                store.set_state(status="failed", message=ne.mask(f"{type(e).__name__}: {e}"))
                raise
    except ne.Stop as e:
        print(f"news label audit: {e}", flush=True)
        return 3
    except Exception as e:  # noqa: BLE001 - one masked line for the public log
        print(f"news label audit failed: {type(e).__name__}: {ne.mask(e)}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
