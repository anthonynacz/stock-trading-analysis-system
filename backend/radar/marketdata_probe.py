"""What does MarketData's `updated` mean on a cached answer? A read-only probe, run on the server (the token lives there).

    python -m radar.marketdata_probe [--tickers AAPL,NVDA,...] [--gap 10] [--json]

Per ticker, with the radar's own cached parameters (radar/marketdata.py: mode=cached, maxage, dte window, the
strike_limit strikes nearest the money; 1 credit each when served, a 204 is free):
  1. one cached request ("cached1"); on a 204 (nothing within maxage, e.g. a closed market) the same request
     without maxage ("cached1*"), to see what the cache holds at all and what its `updated` says;
  2. the identical cached request again `--gap` seconds later ("cached2");
  3. ONE small live request: the front expiry (first >= OPTIONS.min_dte days), the 2 strikes nearest the money,
     so ~4 contracts = ~4 credits ("live").
For each answer: HTTP status, the server's Date header, our send / receipt times, min / max / distinct count of
`updated`, `updated` minus Date, receipt minus `updated`, the underlying price; between the two cached reads and
between cached and live, how many of the shared contracts changed bid / ask and the mid difference.

Reading the result (hypotheses):
- serve-time stamp: `updated` moves between the two cached reads by about the request gap while every quote stays
  identical. Then a cached answer's age cannot be measured from `updated`, and the radar's age-based rules (the
  "delayed" marker, the 600 s guard) cannot trigger.
- snapshot time: `updated` stays the same between the two cached reads (and the quotes too), or both move together
  (the cache refreshed in between). Then receipt minus `updated` is the cached copy's real age.

Budget and safety: the stored feed state (radar_runtime.option_feed) is read first; when the radar's feed is off,
blocked or out of credits (MarketDataFeed.blocked) nothing is requested, and the live leg is skipped at or below
MARKETDATA.live_floor. A 401 / 402 / 403 / 429 stops the probe at once (reported, never retried). At most
MAX_CREDITS (200) credits. Nothing is written to the database: the radar's budget stays truthful anyway, because
its next refresh takes the account-wide X-Api-Ratelimit-Remaining header, which counts these credits (writing
the feed document from here could overwrite a refresh's newer one). Output: tickers, times and numbers only, safe
for a public log; never the token or any header other than Date and the credit counts.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timezone
from typing import Any, Callable

from . import calendar_nyse as cal
from .config import MARKETDATA, OPTIONS
from .marketdata import MdFetch, _num, http_date, http_fetch, in_session, mask, stamp_stats, token, yahoo_epoch
from .options import pick_expiry

DEFAULT_TICKERS = ("AAPL", "NVDA", "SPY", "TSLA", "AMD")
RADAR_EXTRA = 3                      # plus up to this many names on the radar now (snapshot), when readable
MAX_CREDITS = 200
LIVE_STRIKES = 2                     # strikeLimit of the live leg: 2 strikes x call / put = ~4 contracts
GAP_S = 10.0
SAME_S = 2.0                         # a stamp shift within this of the request gap "moves with the request"
STOP = {401: "unauthorized", 402: "plan", 403: "ip_blocked", 429: "rate_limited"}


def _et(epoch: float | None) -> str:
    if epoch is None:
        return "-"
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone(cal.ET).strftime("%H:%M:%S")


def _q(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * (len(xs) - 1) + 0.5))], 2)


def _f(v: Any, suffix: str = "") -> str:
    return "-" if v is None else f"{v:g}{suffix}"


# ---------------------------------------------------------------- one answer (pure)

def quotes_of(body: Any) -> dict[str, tuple]:
    """{option symbol: (bid, ask, mid)} of one chain answer."""
    if not isinstance(body, dict) or not isinstance(body.get("optionSymbol"), list):
        return {}
    n = len(body["optionSymbol"])

    def col(k: str) -> list:
        v = body.get(k)
        return v if isinstance(v, list) and len(v) == n else [None] * n
    bid, ask, mid = col("bid"), col("ask"), col("mid")
    out = {}
    for i, sym in enumerate(body["optionSymbol"]):
        b, a = _num(bid[i]), _num(ask[i])
        m = round((b + a) / 2, 4) if b is not None and a is not None else _num(mid[i])   # as the radar computes it
        out[str(sym)] = (b, a, m)
    return out


def reading(ticker: str, leg: str, status: int, headers: dict, body: Any, sent: float, received: float) -> dict:
    """What one answer says about time and price. `quotes` stays internal (comparisons), not in the output."""
    h = {str(k).lower(): v for k, v in (headers or {}).items()}
    stats = stamp_stats(body) if status in (200, 203) else None
    server = http_date(h.get("date"))
    credits = _num(h.get("x-api-ratelimit-consumed"))
    spot = None
    if status in (200, 203) and isinstance(body, dict):
        under = body.get("underlyingPrice")
        if isinstance(under, list):
            spot = next((_num(x) for x in under if _num(x) is not None), None)
    upd = (stats or {}).get("max")
    return {"ticker": ticker, "leg": leg, "status": status, "sent_at": round(sent, 2), "received_at": round(received, 2),
            "latency_s": round(received - sent, 2), "server_date": server, "credits": None if credits is None else int(credits),
            "remaining": _num(h.get("x-api-ratelimit-remaining")), "limit": _num(h.get("x-api-ratelimit-limit")),
            "contracts": (stats or {}).get("n", 0), "updated_min": (stats or {}).get("min"), "updated_max": upd,
            "updated_distinct": (stats or {}).get("distinct"),
            "date_minus_updated_s": None if upd is None or server is None else round(server - upd, 1),
            "received_minus_updated_s": None if upd is None else round(received - upd, 1),
            "underlying": spot, "quotes": quotes_of(body) if status in (200, 203) else {}}


def compare(a: dict | None, b: dict | None) -> dict | None:
    """b against a: shared contracts, how many changed bid or ask, the median |mid difference| in %, how far
    `updated` moved and how far apart the two requests were sent."""
    if not a or not b or not a["quotes"] or not b["quotes"]:
        return None
    common = sorted(set(a["quotes"]) & set(b["quotes"]))
    changed = [s for s in common if a["quotes"][s][:2] != b["quotes"][s][:2]]
    mids = [abs(b["quotes"][s][2] - a["quotes"][s][2]) / a["quotes"][s][2] * 100
            for s in common if a["quotes"][s][2] and b["quotes"][s][2]]
    shift = None if a["updated_max"] is None or b["updated_max"] is None else b["updated_max"] - a["updated_max"]
    return {"common": len(common), "changed": len(changed), "mid_abs_diff_pct_median": _q(mids, 0.5),
            "updated_shift_s": shift, "request_gap_s": round(b["sent_at"] - a["sent_at"], 1),
            "underlying_diff": None if a["underlying"] is None or b["underlying"] is None
            else round(b["underlying"] - a["underlying"], 4)}


def classify(c: dict | None) -> str:
    """What two identical cached reads say about `updated`:
    follows_request  the stamp moved by about the request gap, every shared quote identical (serve-time stamp)
    fixed            the stamp did not move (a snapshot time; quotes identical, or a stamp that ignores changes)
    refreshed        stamp and quotes both moved (the cache was refreshed in between: a snapshot time)
    unclear / no_data otherwise."""
    if not c or c["common"] == 0 or c["updated_shift_s"] is None:
        return "no_data"
    shift, gap, changed = c["updated_shift_s"], c["request_gap_s"], c["changed"]
    if shift == 0:
        return "fixed" if changed == 0 else "unclear"
    if changed == 0 and abs(shift - gap) <= SAME_S:
        return "follows_request"
    if shift > 0 and changed > 0:
        return "refreshed"
    return "unclear"


def analyse(readings: list[dict], *, market_open: bool) -> dict:
    """Per ticker: the cached pair's class, cached vs live; overall: counts per class and the conclusions."""
    by: dict[str, dict[str, dict]] = {}
    for r in readings:
        by.setdefault(r["ticker"], {})[r["leg"].rstrip("*")] = r
    tickers = []
    for t, legs in by.items():
        c1, c2, live = legs.get("cached1"), legs.get("cached2"), legs.get("live")
        pair = compare(c1, c2)
        vs_live = compare(c2 or c1, live)
        tickers.append({"ticker": t, "cached_pair": pair, "class": classify(pair), "cached_vs_live": vs_live,
                        "nomaxage": any(r["leg"].endswith("*") for r in legs.values()),
                        "cached_statuses": [legs[k]["status"] for k in ("cached1", "cached2") if k in legs]})
    classes: dict[str, int] = {}
    for x in tickers:
        classes[x["class"]] = classes.get(x["class"], 0) + 1
    cached = [r for r in readings if r["leg"].startswith("cached") and r["updated_max"] is not None]
    live = [r for r in readings if r["leg"] == "live" and r["updated_max"] is not None]
    summary = {
        "classes": classes,
        "cached_received_minus_updated_s": {"n": len(cached), "median": _q([r["received_minus_updated_s"] for r in cached], 0.5),
                                            "max": max((r["received_minus_updated_s"] for r in cached), default=None)},
        "cached_date_minus_updated_s": _q([r["date_minus_updated_s"] for r in cached if r["date_minus_updated_s"] is not None], 0.5),
        "live_received_minus_updated_s": _q([r["received_minus_updated_s"] for r in live], 0.5),
        "one_updated_per_chain": sum(1 for r in cached + live if r["updated_distinct"] == 1),
        "several_updated_per_chain": sum(1 for r in cached + live if (r["updated_distinct"] or 0) > 1),
        "live_minus_cached_updated_s": _q([x["cached_vs_live"]["updated_shift_s"] for x in tickers
                                           if x["cached_vs_live"] and x["cached_vs_live"]["updated_shift_s"] is not None], 0.5),
        "cached_vs_live_mid_pct": _q([x["cached_vs_live"]["mid_abs_diff_pct_median"] for x in tickers
                                      if x["cached_vs_live"] and x["cached_vs_live"]["mid_abs_diff_pct_median"] is not None], 0.5),
        "cached_vs_live_changed": [sum(x["cached_vs_live"]["changed"] for x in tickers if x["cached_vs_live"]),
                                   sum(x["cached_vs_live"]["common"] for x in tickers if x["cached_vs_live"])],
        "cache_misses": sum(1 for r in readings if r["leg"] == "cached1" and r["status"] == 204),
    }
    return {"tickers": tickers, "summary": summary, "conclusions": conclusions(tickers, summary, market_open=market_open)}


def conclusions(tickers: list[dict], s: dict, *, market_open: bool) -> list[str]:
    out = []
    n = len([x for x in tickers if x["class"] != "no_data"])
    cl = s["classes"]
    follows, fixed, refreshed = cl.get("follows_request", 0), cl.get("fixed", 0), cl.get("refreshed", 0)
    if not market_open:
        out.append("The market is closed: quotes do not change, so identical quotes between reads are expected and the "
                   "age of a cached copy against live trading cannot be measured. What this run can show: whether the "
                   f"cache holds a copy at all ({s['cache_misses']} of {len(tickers)} radar-style cached reads found "
                   "nothing within maxage) and whether `updated` stays at the last snapshot or moves with the request.")
    if n == 0:
        out.append("No pair of cached reads with stamps: nothing can be said about `updated` from this run.")
    elif follows > n / 2:
        out.append(f"`updated` moved with the request time while every quote stayed identical in {follows} of {n} "
                   "tickers: on a cached answer it is a serve-time stamp, not the quote's time. The radar's quote age, its "
                   "'delayed' marker and its 600 s guard cannot see how old a cached quote is; the page's neutral "
                   "'read HH:MM:SS' wording is the right one.")
    elif fixed + refreshed > n / 2:
        out.append(f"`updated` stayed fixed between two identical cached reads ({fixed}) or moved together with the "
                   f"quotes ({refreshed}) in {fixed + refreshed} of {n} tickers: it is the snapshot's time, so receipt "
                   f"minus `updated` is a real age (median {_f(s['cached_received_minus_updated_s']['median'])} s here).")
    else:
        out.append(f"Mixed: {follows} follow the request, {fixed} fixed, {refreshed} refreshed, "
                   f"{cl.get('unclear', 0)} unclear of {n}. Run again in session.")
    out.append(f"Per chain: one `updated` value for every contract in {s['one_updated_per_chain']} answers, several in "
               f"{s['several_updated_per_chain']} (one value = a snapshot or serve time; several = per-contract quote times).")
    lc, tot = s["cached_vs_live_changed"]
    if tot:
        out.append(f"Cached vs live: live `updated` minus cached `updated` median {_f(s['live_minus_cached_updated_s'])} s; "
                   f"by price, {lc} of {tot} shared contracts had another bid / ask live, median |mid difference| "
                   f"{_f(s['cached_vs_live_mid_pct'])}%" + ("." if market_open else " (closed market: expected 0)."))
    if s["cached_date_minus_updated_s"] is not None:
        out.append(f"Server Date minus cached `updated`: median {_f(s['cached_date_minus_updated_s'])} s (our clock not involved).")
    return out


# ---------------------------------------------------------------- running it

def run(tickers: list[str], fetch: MdFetch, *, state: dict | None = None, gap_s: float = GAP_S,
        clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
        params: dict = MARKETDATA, max_credits: int = MAX_CREDITS, tok: str = "") -> dict:
    """The probe itself; `fetch` is radar.marketdata.http_fetch (or a fake). Returns the report dict."""
    from .marketdata import MarketDataFeed
    now = clock()
    market_open = in_session(now)
    feed = MarketDataFeed(tok or "-", state, now, fetch=fetch, params=params)
    rep: dict = {"at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "market_open": market_open,
                 "tickers": list(tickers), "readings": [], "stopped": None, "credits_used": 0, "remaining": None, "limit": None}
    why = feed.blocked()
    if why:
        rep["stopped"] = f"not run: the radar's MarketData feed is {why}"
        return finish(rep)
    live_ok = feed.left() > float(params["live_floor"])
    base = f"{params['base_url']}/options"
    cached = {"mode": "cached", "maxage": f"{int(params['cached_maxage_min'])}min",
              "dte": f"0-{int(params['window_dte'])}", "strikeLimit": int(params["strike_limit"])}
    today = datetime.fromtimestamp(now, timezone.utc).astimezone(cal.ET).date()

    def get(t: str, leg: str, path: str, p: dict) -> dict | None:
        if rep["stopped"]:
            return None
        if rep["credits_used"] >= max_credits:
            rep["stopped"] = f"credit cap {max_credits} reached"
            return None
        sent = clock()
        try:
            status, headers, body = fetch(f"{base}/{path}", p, float(params["timeout_s"]))
        except Exception as e:  # noqa: BLE001 - reported per request
            rep["readings"].append({"ticker": t, "leg": leg, "status": 0, "error": mask(type(e).__name__, tok)})
            return None
        r = reading(t, leg, status, headers, body, sent, clock())
        if r["credits"] is None and status in (200, 203):
            r["credits"] = 1 if p.get("mode") == "cached" else max(r["contracts"], 1)
        rep["credits_used"] += r["credits"] or 0
        if r["limit"]:
            rep["remaining"], rep["limit"] = r["remaining"], r["limit"]
        if path.startswith("expirations/") and isinstance(body, dict):
            r["_exps"] = []
            for x in body.get("expirations") or []:
                try:
                    r["_exps"].append(yahoo_epoch(date.fromisoformat(str(x))))
                except ValueError:
                    continue
        rep["readings"].append(r)
        if status in STOP:
            rep["stopped"] = f"HTTP {status} ({STOP[status]}): stopped, not retried"
        return r

    firsts: dict[str, tuple[dict, dict, Any]] = {}
    for t in tickers:                                     # 1. one radar-style cached read each
        sent = clock()
        r = get(t, "cached1", f"chain/{t}/", cached)
        p = cached
        if r is not None and r["status"] == 204:          # nothing within maxage: what does the cache hold at all?
            p = {k: v for k, v in cached.items() if k != "maxage"}
            r = get(t, "cached1*", f"chain/{t}/", p)
        if r is not None:
            firsts[t] = (r, p, sent)
    for t, (r1, p, sent) in firsts.items():               # 2. the identical read gap_s later
        wait = sent + gap_s - clock()
        if wait > 0:
            sleep(wait)
        get(t, "cached2" + ("*" if "maxage" not in p else ""), f"chain/{t}/", p)
    if not live_ok:
        rep["live_skipped"] = "the radar's credits are at or below its live floor"
    for t in tickers if live_ok else []:                  # 3. one small live read of the front expiry
        exps = translate_exps(firsts[t][0]) if t in firsts else []
        if not exps:
            r = get(t, "expirations", f"expirations/{t}/", {})
            if r is None:
                continue
            exps = r.pop("_exps", [])
        chosen = pick_expiry(exps, today, int(OPTIONS["min_dte"])) if exps else None
        if chosen is None:
            continue
        get(t, "live", f"chain/{t}/", {"expiration": datetime.fromtimestamp(chosen, timezone.utc).date().isoformat(),
                                       "strikeLimit": LIVE_STRIKES})
    return finish(rep)


def translate_exps(r: dict) -> list[int]:
    """Yahoo-style expiry epochs of the contracts a reading saw (from its option symbols' dates)."""
    out = set()
    for sym in r.get("quotes") or {}:
        try:
            d = datetime.strptime(sym[-15:-9], "%y%m%d").date()
        except ValueError:
            continue
        out.add(yahoo_epoch(d))
    return sorted(out)


def finish(rep: dict) -> dict:
    ok = [r for r in rep["readings"] if "error" not in r]
    rep["analysis"] = analyse(ok, market_open=rep["market_open"])
    return rep


def public(rep: dict) -> dict:
    """The report without the per-contract quotes (compact JSON)."""
    out = dict(rep)
    out["readings"] = [{k: v for k, v in r.items() if k != "quotes"} for r in rep["readings"]]
    return out


def text(rep: dict) -> str:
    lines = [f"MarketData probe (radar/marketdata_probe.py) at {rep['at']}, market {'open' if rep['market_open'] else 'closed'}",
             "times ET; upd = MarketData `updated`; Date = the server's Date header", ""]
    lines.append(f"{'ticker':<7}{'leg':<10}{'HTTP':>5} {'sent':>9} {'recv':>9} {'Date':>9}  {'upd min':>9} {'upd max':>9}"
                 f" {'#upd':>4} {'recv-upd':>8} {'Date-upd':>8} {'under':>10} {'cr':>4} {'n':>4}")
    for r in rep["readings"]:
        if "error" in r:
            lines.append(f"{r['ticker']:<7}{r['leg']:<10} error {r['error']}")
            continue
        lines.append(f"{r['ticker']:<7}{r['leg']:<10}{r['status']:>5} {_et(r['sent_at']):>9} {_et(r['received_at']):>9} "
                     f"{_et(r['server_date']):>9}  {_et(r['updated_min']):>9} {_et(r['updated_max']):>9} "
                     f"{_f(r['updated_distinct']):>4} {_f(r['received_minus_updated_s']):>8} {_f(r['date_minus_updated_s']):>8} "
                     f"{_f(r['underlying']):>10} {_f(r['credits']):>4} {r['contracts']:>4}")
    lines.append("")
    for x in rep["analysis"]["tickers"]:
        p, v = x["cached_pair"], x["cached_vs_live"]
        pair = (f"cached x2: upd moved {_f(p['updated_shift_s'])} s over a {_f(p['request_gap_s'])} s gap, "
                f"{p['changed']}/{p['common']} quotes changed -> {x['class']}") if p else f"cached x2: {x['class']}"
        live = (f" · live vs cached: upd {_f(v['updated_shift_s'])} s, {v['changed']}/{v['common']} changed, "
                f"|mid| {_f(v['mid_abs_diff_pct_median'], '%')}") if v else ""
        lines.append(f"{x['ticker']:<7}{pair}{live}{' (no maxage: the radar-style read was a 204)' if x['nomaxage'] else ''}")
    lines += ["", "Conclusions:"] + [f"- {c}" for c in rep["analysis"]["conclusions"]]
    if rep.get("stopped"):
        lines.append(f"- Stopped: {rep['stopped']}")
    if rep.get("live_skipped"):
        lines.append(f"- Live reads skipped: {rep['live_skipped']}")
    acct = f" · account {int(rep['remaining'])} of {int(rep['limit'])} left" if rep.get("limit") else ""
    lines.append(f"Credits used by this probe: {rep['credits_used']}{acct}. Nothing was written to the database.")
    return "\n".join(lines)


def _read_state(n_extra: int) -> tuple[dict | None, list[str]]:
    """The stored feed state and up to n_extra radar names now; (None, []) when the database is not readable."""
    try:
        from .options import radar_tickers
        from .store import RadarStore
        store = RadarStore()
    except Exception:  # noqa: BLE001
        return None, []
    try:
        feed = store.get_option_feed()
        names = radar_tickers(store.load_state() or {}, n_extra)
        return feed, names
    except Exception:  # noqa: BLE001
        return None, []
    finally:
        store.close()


def main(argv: list[str] | None = None, *, fetch: MdFetch | None = None, clock: Callable[[], float] = time.time,
         sleep: Callable[[float], None] = time.sleep, read_state: Callable[[int], tuple] = _read_state) -> int:
    ap = argparse.ArgumentParser(prog="python -m radar.marketdata_probe", description=__doc__.splitlines()[0])
    ap.add_argument("--tickers", help=f"comma-separated; default {','.join(DEFAULT_TICKERS)} plus up to "
                                      f"{RADAR_EXTRA} names on the radar now")
    ap.add_argument("--gap", type=float, default=GAP_S, help="seconds between the two cached reads (default 10)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    tok = token()
    if not tok:
        print("MarketData probe: no MARKETDATA_TOKEN in this environment: nothing to probe.")
        return 1
    state, extra = read_state(0 if args.tickers else RADAR_EXTRA)
    names = ([t.strip().upper() for t in args.tickers.split(",") if t.strip()] if args.tickers
             else list(dict.fromkeys(list(DEFAULT_TICKERS) + list(extra))))
    try:
        rep = run(names[:12], fetch or http_fetch(tok), state=state, gap_s=args.gap, clock=clock, sleep=sleep, tok=tok)
    except Exception as e:  # noqa: BLE001 - never a traceback with request details in a public log
        print(f"MarketData probe failed: {mask(type(e).__name__, tok)}")
        return 1
    out = json.dumps(public(rep), indent=2, default=str) if args.json else text(rep)
    print(mask(out, tok))
    return 0


if __name__ == "__main__":
    sys.exit(main())
