# Phase study: does the 5-minute grid's phase matter? (pre-registration)

Written and committed **before** any analysis code or any FMP data existed (2026-12-09). This document is the
contract: `python -m radar.tools.phase_study report` prints one PASS / FAIL / NOT ENOUGH DATA line per
hypothesis against the rules below. Nothing here is tuned after seeing results. Not financial advice: the
radar's entries are rule checklists, and so is everything measured here.

## Why

On 2026-12-09 a read-only scratch study (Yahoo bars, 18 sessions of 1-minute bars, one quiet regime, ~2.8
entries a day) ran the unchanged engine on five phase-shifted 5-minute grids. Only 40% of entries fired in all
five, 24% in exactly one; entering once 3 offsets agreed scored prec30 59.5%, +19.6 bp (n=42), about 1.3
minutes later than the fixed grid. That came out of many comparisons on a small sample, so it is a hypothesis,
not a finding. The scan cadence stays 5 minutes; this study re-runs the phase experiment on the server's own
FMP 1-minute history with the rules fixed here.

## Data

- **Universe:** `radar/data/universe.csv` without the ETFs other than SPY, QQQ and IWM (`radar.replay.universe_filter`,
  as the live scan): 521 symbols at the time of writing.
- **Sessions:** the last **N = 60** complete regular NYSE sessions before the study's first start (scored), plus
  the **20** sessions before them (`PARAMS["baseline"]["sessions"]`), which only seed baselines. The session list
  and the request plan are written to the cache at the first start and never recomputed on a resume.
- **1-minute bars:** FMP `/api/v3/historical-chart/1min/{symbol}` (regular session only, ET bar-start stamps),
  requested in windows of at most 3 calendar days (`radar.fetch._fmp_windows`), the key in a header
  (`radar.fetch.HttpTransport`). Only minutes in `[open, close)` are kept (early closes included); a missing
  open/high/low is the close, as `radar.fetch._parse_fmp_bars` does.
- **Usable session:** SPY has at least 97% of the session's minutes. Other sessions are dropped (the report
  lists them). A symbol without data in a session is simply absent that day (the engine treats it as it would
  live).
- **Daily bars:** FMP `/api/v3/historical-price-full` (split-adjusted close), parsed by
  `radar.fetch._parse_fmp_daily`, from 150 calendar days before the first seed session. (Which daily source the
  recorded production replays used is not recorded in the repo; FMP's daily close equals Yahoo's: 1,560 rows
  compared in 2026-10, `radar/fetch.py`.)

### 5-minute bars at each offset

For offset **o in {0, 1, 2, 3, 4}** minutes, bar **k** (k = 0 .. n_slots-1) of a session aggregates the 1-minute
bars whose start stamp **t** satisfies `open + 300k <= max(t - 60o, open) < open + 300(k+1)`:

- first open, max high, min low, last close, summed volume (one-minute bars in time order);
- slot 0 therefore holds the first 5 + o minutes, and the last slot only the last 5 - o minutes;
- a minute missing from the data is absent from its bar; a bucket with no minute has no bar;
- bars carry the standard grid stamp `open + 300k`, so the engine and `radar.replay` run unchanged; the **real
  time** at which offset-o bar k is final is `T = open + 300(k+1) + 60o`.

Offset 0 is the live grid (FMP 1-minute sums, as the scan's FMP path and the recorded replays build bars).

### Baselines per offset (an approximation)

Each offset is replayed as its own world: `radar.replay._prepare` builds every session's pack from the same
offset's bars of the earlier sessions (the last 40 at most, as `radar.replay` does) and the daily bars before it.
What this approximates: an offset-o scanner would see its own bars, so its baselines come from them; but
everything the engine keys on slot numbers (time-of-day volume curve, first and last entry slot, session end)
moves o minutes later in real time, and the first bar is longer (5 + o minutes) and the last shorter.

## Engine

`radar.config.PARAMS` (`params_version` `radar-sm-2`), which equals `effective_params()` at notch 3 on every
sensitivity dial; the tool refuses to run otherwise. Stage A on. Each session is prepared by
`radar.replay._prepare` and driven by a loop identical to `radar.replay.simulate` (a test pins identical
episodes) that also records the heating ("warming up") names. No parameter, gate or engine code changes.

## Outcomes

1. **Replay scorecard** (per offset, on its own 5-minute grid): `radar.replay._metrics` exactly. prec30 = share
   of entries whose SPY-relative log return (beta from the pack) in the entry direction, from the entry bar's
   close to 6 bars later, is > 0; mean_f30_bp its mean in bp; flap_rate = (re-entries of the same symbol within
   6 bars of its previous exit + episodes of at most 2 bars) / entries. Used for the baseline-vs-production
   comparison only.
2. **Real-time outcomes** (all hypotheses; makes offsets comparable): for an event of direction d (+1 up, -1
   down) at real time T, `r(t0, t1) = d * [ln C(t1)/C(t0) - beta * ln SPY(t1)/SPY(t0)]`, where C(t) is the close of
   the 1-minute bar ending at t (the session's minute grid forward-filled, then back-filled, for missing minutes)
   and beta the pack's beta for that symbol and offset. **prec30** = share of events with `r(T, T+30m) > 0`
   among events with `T + 30m <= close`; **move30** = mean `r(T, T+30m)` in bp over the same events. On offset 0
   these equal outcome 1 except where minutes are missing.

## Clusters, consensus and halves (fixed definitions)

- **Cluster** (the scratch study's `analyse.py`): all entries of all five offsets, grouped by (session, symbol,
  direction) and sorted by T. An entry joins the current cluster when its T is at or before the cluster's end,
  where end = the latest of (its entries' exit times X, its entries' T + 15 minutes); otherwise it starts a new
  cluster. X = real time the exit bar is final (same formula as T).
- **Consensus entry, K = 3:** in each cluster take each offset's first entry; when at least 3 distinct offsets
  are present, the consensus entry is the 3rd of those first entries in time (its symbol, direction, T and
  beta). "Within W minutes" is therefore the chained window above: each entry extends the window to 15 minutes
  after it or to its exit, whichever is later. Everything it uses is known at T (causal).
  - its exit: the triggering entry's own exit. **Consensus flap** = (consensus entries of the same symbol and
    session starting at most 30 minutes after the previous consensus entry's exit, any direction + consensus
    entries exiting at most 10 minutes after entering) / consensus entries (replay's 6-bar / 2-bar rule in
    minutes).
  - **timing:** consensus T minus the offset-0 entry's T in the same cluster, in minutes (+ = later).
- **Halves:** the scored sessions sorted by date; the first floor(n/2) are the first half, the rest the second
  (as `radar.replay.run`'s calibration / validation split).

## Hypotheses and pass criteria

Per half, counts are events with a 30-minute outcome. Below a minimum the verdict is **NOT ENOUGH DATA**.

| | Hypothesis | PASS when (both halves unless stated) | Minimum per half |
|---|---|---|---|
| H1 | **Consensus.** Entering when 3 of 5 offsets have fired (above) beats the fixed grid (`radar-sm-2`, offset 0, same sessions, outcome 2) | prec30 consensus > prec30 offset 0 **and** move30 consensus > move30 offset 0 in each half; over the whole sample consensus entries/day within 3-12 and consensus flap <= 6% | 40 consensus and 40 offset-0 entries |
| H2 | **Single-offset entries are noise.** Clusters with entries from exactly one offset, scored at that entry | prec30 < 45% in each half | 20 |
| H3 | **Warming-up highlight is harmless.** Offset 0: every name the engine put in heating, scored at its heating bar's close (one record per session, symbol and heating slot; "confirmed" = entered on the next bar), against offset-0 entries scored at their entry bar | abs(prec30 heating - prec30 entries) <= 3.0 points in each half **and** prec30 of heating names that never confirmed < 45% in each half | 40 heating, 40 entries, 30 never confirmed |
| H4 | **Nothing to gain early.** Offset-0 entries with `r(T, T+30m) > 0` (winners) | mean `r(T, T+3m)` / mean `r(T, T+30m)` (ratio of means) < 0.15 in each half | 30 winners |

H1 also reports its timing distribution, the share of consensus entries without an offset-0 entry in their
cluster and the share of offset-0 entries whose cluster never reaches consensus.

What a verdict means: H1 PASS makes consensus a candidate for a live shadow test, nothing more (an engine
change still needs the replay rule in `backend/radar/CLAUDE.md`); FAIL closes it. H3 PASS allows a display-only
"Warming up (unconfirmed)" highlight; FAIL rules it out. H2 and H4 inform the cadence question (no change).

## Not tuned, reported apart

- No change to PARAMS, K (3), the 15-minute link, the offsets, horizons, thresholds or minimums after data exist.
  No alternative K or W is scored as a hypothesis.
- **Exploratory** (printed under that heading, never a verdict): K = 2 and K = 4, entering at the first offset
  that fires, per-offset replay scorecards and real-time outcomes, heating names that confirmed, the 3 minutes
  before entries.

## Caveats (printed with the report)

- **Multiple comparisons:** H1 was picked from many variants on 18 sessions; regression to the mean is the
  expected outcome. Four hypotheses x two halves; PASS is a point-estimate rule, not significance (Wilson 95%
  intervals are printed beside the shares).
- One sample, one market period; halves are not independent of regime changes inside it.
- Offsets share the same underlying minutes, so their entries are strongly correlated; clusters are not
  independent trades either.
- Bars are FMP 1-minute sums; the live scan builds today's bars from Yahoo by default (`FMP["bars_today"]`).
- Outcomes ignore spreads, option prices and the minutes between a bar's end and a live scan's result (+50 s).

## Amendments (2026-12-09, before any FMP data was fetched; implementation details, no rule changed)

- A scored session is replayed only with at least 20 usable earlier sessions (its baselines); otherwise it is
  dropped and listed, like a session without SPY coverage. Sessions FMP has no minutes for get no file.
- Consensus entries/day = all consensus entries / scored sessions; prec30 and move30 count only entries with a
  30-minute outcome.
- Like the fetch, the replay step waits outside 09:20-16:15 ET on trading days (CPU and memory next to the live scans).
- Validation (not FMP): imported into the tool, the 2026-12-09 Yahoo set reproduces the scratch study exactly
  (every offset's replay card; consensus K=3 59.5%, +19.6 bp, n=42, 1.32 minutes later; single-offset 11.8%, n=17).
