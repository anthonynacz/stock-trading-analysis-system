"""The MarketData probe (radar/marketdata_probe.py) against a fake server for both hypotheses about `updated`:
a serve-time stamp (it follows the request) and a snapshot time (it stays fixed while the cache holds the copy).
No network: the fetch seam is a fake built on the recorded AAPL responses (tests/radar/test_marketdata.py)."""
from __future__ import annotations

import copy
import email.utils
import json
import math

import pytest

from radar import marketdata_probe as probe
from radar.config import MARKETDATA
from tests.radar.test_marketdata import NOW, TOKEN, load

SAT = NOW + 3 * 86_400 - 6 * 3600           # Saturday 2026-11-28 09:59 ET: market closed


class Server:
    """A fake MarketData. `stamp`: "serve" (updated = the time each answer is served) or "snapshot" (updated =
    `snap_at` for cached answers). `live_moved`: the live answer's bid / ask are 5 cents higher."""

    def __init__(self, t0: float, stamp: str, *, snap_at: float | None = None, live_moved: bool = True,
                 statuses: dict | None = None, latency: float = 0.3):
        self.t = [t0]
        self.stamp, self.snap_at, self.live_moved = stamp, snap_at, live_moved
        self.statuses = statuses or {}
        self.latency = latency
        self.calls: list[tuple[str, dict]] = []

    def clock(self) -> float:
        return self.t[0]

    def sleep(self, s: float) -> None:
        self.t[0] += s

    def __call__(self, url: str, params: dict, timeout: float):
        self.calls.append((url, dict(params)))
        self.t[0] += self.latency
        served = self.t[0] - 0.1
        hdr = {"Date": email.utils.formatdate(served, usegmt=True), "X-Api-Ratelimit-Remaining": "88000",
               "X-Api-Ratelimit-Limit": "100000", "Set-Cookie": "session=abc", "X-Account": "owner@example.com"}
        key = (params.get("mode"), "maxage" in params)
        st = self.statuses.get(key, 203 if params.get("mode") == "cached" else 200)
        if st not in (200, 203):
            return st, {**hdr, "X-Api-Ratelimit-Consumed": "0"}, None
        if params.get("mode") == "cached":
            body = copy.deepcopy(load("chain_aapl_window"))
            upd = math.floor(served) if self.stamp == "serve" else self.snap_at
            consumed = 1
        else:
            body = copy.deepcopy(load("chain_aapl_front"))
            n = len(body["optionSymbol"])            # strikeLimit 2: two strikes x call / put
            near = set(load("chain_aapl_window")["optionSymbol"])
            keep = [i for i, sym in enumerate(body["optionSymbol"]) if sym in near][:2 * params["strikeLimit"]]
            body = {k: ([v[i] for i in keep] if isinstance(v, list) and len(v) == n else v) for k, v in body.items()}
            upd = math.floor(served)
            if self.live_moved:
                body["bid"] = [None if v is None else round(v + 0.05, 2) for v in body["bid"]]
                body["ask"] = [None if v is None else round(v + 0.05, 2) for v in body["ask"]]
            consumed = len(body["optionSymbol"])
        body["updated"] = [upd] * len(body["optionSymbol"])
        return st, {**hdr, "X-Api-Ratelimit-Consumed": str(consumed)}, body


def run(server: Server, tickers=("AAPL", "NVDA"), **kw) -> dict:
    return probe.run(list(tickers), server, clock=server.clock, sleep=server.sleep, tok=TOKEN, **kw)


def test_a_serve_time_stamp_is_recognised():
    s = Server(NOW, "serve")
    rep = run(s)
    a = rep["analysis"]
    assert a["summary"]["classes"] == {"follows_request": 2}
    for x in a["tickers"]:
        assert x["cached_pair"]["changed"] == 0 and x["cached_pair"]["updated_shift_s"] == pytest.approx(10, abs=1)
    assert any("serve-time stamp" in c for c in a["conclusions"])
    # Receipt minus `updated`: under a second, every time.
    assert a["summary"]["cached_received_minus_updated_s"]["max"] < 1


def test_a_fixed_snapshot_time_is_recognised_and_gives_a_real_age():
    s = Server(NOW, "snapshot", snap_at=NOW - 95)
    rep = run(s)
    a = rep["analysis"]
    assert a["summary"]["classes"] == {"fixed": 2}
    assert any("it is the snapshot's time" in c for c in a["conclusions"])
    assert 95 <= a["summary"]["cached_received_minus_updated_s"]["median"] <= 107
    # Cached vs live: live `updated` ~100 s later, every shared contract quoted differently.
    lc, tot = a["summary"]["cached_vs_live_changed"]
    assert tot > 0 and lc == tot and a["summary"]["live_minus_cached_updated_s"] > 90


def test_requests_and_credits_stay_small():
    s = Server(NOW, "snapshot", snap_at=NOW - 30)
    rep = run(s, tickers=probe.DEFAULT_TICKERS + ("AMZN", "META", "MSFT"))
    cached = [p for _, p in s.calls if p.get("mode") == "cached"]
    live = [p for _, p in s.calls if p.get("mode") != "cached"]
    assert len(cached) == 16 and len(live) == 8
    assert all(p["maxage"] == f"{MARKETDATA['cached_maxage_min']}min" and p["dte"] == "0-70"
               and p["strikeLimit"] == MARKETDATA["strike_limit"] for p in cached)
    assert all(p["strikeLimit"] == probe.LIVE_STRIKES and p["expiration"] == "2026-12-02" for p in live)
    assert rep["credits_used"] < probe.MAX_CREDITS and rep["remaining"] == 88000


def test_a_closed_market_reads_the_cache_without_maxage_after_a_204_and_says_what_it_can_show():
    s = Server(SAT, "snapshot", snap_at=NOW + 60, live_moved=False, statuses={("cached", True): 204})
    rep = run(s, tickers=("AAPL",))
    legs = [r["leg"] for r in rep["readings"]]
    assert legs == ["cached1", "cached1*", "cached2*", "live"]
    assert rep["market_open"] is False
    a = rep["analysis"]
    assert a["summary"]["cache_misses"] == 1 and a["summary"]["classes"] == {"fixed": 1}
    assert a["conclusions"][0].startswith("The market is closed")
    assert "no maxage" in probe.text(rep)


@pytest.mark.parametrize("status", [401, 402, 403, 429])
def test_a_blocking_status_stops_the_probe_without_a_retry(status):
    s = Server(NOW, "serve", statuses={("cached", True): status})
    rep = run(s, tickers=("AAPL", "NVDA", "SPY"))
    assert len(s.calls) == 1 and rep["stopped"].startswith(f"HTTP {status}")


def test_nothing_is_requested_while_the_radar_feed_is_off_and_live_is_skipped_under_its_floor():
    s = Server(NOW, "serve")
    rep = run(s, state={"schema": 1, "reset_at": "2026-11-26T14:30:00Z", "disabled": "unauthorized"})
    assert s.calls == [] and rep["stopped"].startswith("not run")
    s = Server(NOW, "serve")
    low = {"schema": 1, "reset_at": "2026-11-26T14:30:00Z",
           "day": {"credits_used": MARKETDATA["daily_cap"] - MARKETDATA["live_floor"]}}
    rep = run(s, state=low)
    assert [p.get("mode") for _, p in s.calls] == ["cached"] * 4 and rep["live_skipped"]


def test_the_cap_stops_further_requests():
    s = Server(NOW, "serve")
    rep = run(s, tickers=("AAPL", "NVDA", "SPY", "TSLA"), max_credits=5)
    assert rep["credits_used"] >= 5 and rep["stopped"] == "credit cap 5 reached"


def test_the_output_never_carries_the_token_or_other_headers(monkeypatch, capsys):
    monkeypatch.setenv("MARKETDATA_TOKEN", TOKEN)
    s = Server(NOW, "serve")
    for args in ([], ["--json"]):
        assert probe.main(args + ["--tickers", "AAPL"], fetch=s, clock=s.clock, sleep=s.sleep,
                          read_state=lambda n: (None, [])) == 0
        out = capsys.readouterr().out
        assert TOKEN not in out and "session=abc" not in out and "owner@example.com" not in out
        assert "AAPL" in out
    rep = json.loads(out)
    assert "quotes" not in rep["readings"][0]                      # compact: no per-contract quotes
    # A token that ends up in an exception text is masked too.
    def boom(url, params, timeout):
        raise RuntimeError(TOKEN)
    assert probe.main(["--tickers", "AAPL"], fetch=boom, clock=s.clock, sleep=s.sleep,
                      read_state=lambda n: (None, [])) == 0
    assert TOKEN not in capsys.readouterr().out


def test_no_token_no_request(monkeypatch, capsys):
    monkeypatch.delenv("MARKETDATA_TOKEN", raising=False)
    def never(*a):
        raise AssertionError("requested without a token")
    assert probe.main([], fetch=never, read_state=lambda n: (None, [])) == 1
    assert "no MARKETDATA_TOKEN" in capsys.readouterr().out


def test_default_tickers_add_a_few_radar_names():
    s = Server(NOW, "serve")
    seen = []
    def reader(n):
        seen.append(n)
        return None, ["ZZZ", "AAPL"]
    import os
    os.environ["MARKETDATA_TOKEN"] = TOKEN
    try:
        probe.main([], fetch=s, clock=s.clock, sleep=s.sleep, read_state=reader)
    finally:
        del os.environ["MARKETDATA_TOKEN"]
    assert seen == [probe.RADAR_EXTRA]
    assert sorted({u.rsplit("/", 2)[-2] for u, _ in s.calls}) == sorted(set(probe.DEFAULT_TICKERS) | {"ZZZ"})


def test_classify_edge_cases():
    base = {"common": 10, "changed": 0, "updated_shift_s": 0, "request_gap_s": 10.0}
    assert probe.classify(None) == "no_data" and probe.classify({**base, "common": 0}) == "no_data"
    assert probe.classify(base) == "fixed"
    assert probe.classify({**base, "changed": 3}) == "unclear"
    assert probe.classify({**base, "updated_shift_s": 11}) == "follows_request"
    assert probe.classify({**base, "updated_shift_s": 60, "changed": 4}) == "refreshed"
    assert probe.classify({**base, "updated_shift_s": 60}) == "unclear"


def test_radar_probe_is_a_fixed_deploy_request_and_unknown_ones_are_refused():
    import os
    import re
    import shutil
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parents[3]
    script = (root / "scripts" / "deploy.sh").read_text()
    requests = [x.strip() for x in re.search(r"^\s*(auto \|[^)]*)\) ;;", script, re.M).group(1).split("|")]
    workflow = (root / ".github" / "workflows" / "deploy.yml").read_text()
    options_line = re.search(r"options: \[([^\]]*)\]", workflow).group(1)
    assert "radar-probe" in requests and [x.strip() for x in options_line.split(",")] == requests
    branch = script.split('if [ "$want" = radar-probe ]; then', 1)[1].split("fi", 1)[0]
    assert "docker compose exec -T radar python -m radar.marketdata_probe" in branch and "exit 0" in branch
    assert "git pull" not in branch and "build" not in branch
    assert "radar-probe" in (root / "docs" / "deploy.md").read_text()
    if shutil.which("bash"):
        assert subprocess.run(["bash", "-n", str(root / "scripts" / "deploy.sh")]).returncode == 0
        for bad in ("radar-probe; ls", "radar-probe x", "radar-probes"):
            r = subprocess.run(["bash", str(root / "scripts" / "deploy.sh")], env={**os.environ, "SSH_ORIGINAL_COMMAND": bad},
                               capture_output=True, text=True, timeout=30)
            assert r.returncode == 2 and "unknown request" in r.stderr
