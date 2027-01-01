# Momentum Radar: working notes

What the code does is in `docs/` (signal model, runtime, storage) and in the root `CLAUDE.md`. This file holds
what is not derivable from the code: the rules for changing the radar, what was tried and measured, and the
traps. Dates are when the result was obtained; re-measure before leaning on an old number.

## Rules for changing it

- **Replay before any signal change.** A change to `PARAMS` (or to anything the engine reads, baselines
  included) needs a replay against the current version on the same sessions, and a new `params_version`.
  Targets (`radar/replay.py` `TARGETS`): 3-12 entries a day, 53%+ still moving the same way against SPY
  30 minutes later ("prec30"), flap rate 6% or less. Ship only what is at least as good; say so when it is not.
- **Display lists never feed the engine.** `trending`, `movers`, option metrics and catalysts are read by
  the page only. The replay scorecard must not move when they change.
- **`radar/tick.py` stays import-light:** no numpy at import time (a test enforces it). A module it imports
  (`movers.py`) takes `radar.types` under `TYPE_CHECKING` only.
- **The snapshot's keys are pinned** (`STATE_KEYS` in `tests/radar/test_tick.py`). A new key must also be
  carried by the three places that build a snapshot without a scan: `Tick._carry`, `Tick._closed_state`
  and the worker's failure snapshot (`worker.py`).
- **`radar_events.move_since_entry_pct` is the raw price change.** Multiply by the direction (+1 up, -1
  down) before calling an entry a winner. Misreading it once produced "up entries win 28%, down 77%"; adjusted,
  both were about 25% (October 2026).
- **A sensitivity change recomputes the day** (`--rebuild`): it replaces that session's member rows and events.
  It replays the names Stage A lists now plus every name that was on the radar or warming up earlier.
- **Wording:** verdicts and setups are rule checklists and patterns, always labelled "not advice" / "not a
  forecast". Colour an option metric by what it means for someone buying now (lower IV = cheaper = good), and
  show holder-side risks (IV already crushed) apart, labelled as such.

## What was measured

Replays run the real engine (`radar.replay.run`) on FMP 1-minute history rebuilt into 5-minute bars.

| When | Question | Result | Decision |
|---|---|---|---|
| 2026-11-11 | `radar-sm-2` on 60 sessions (Aug 18 - Nov 10) | 7.2 entries/day, prec30 52.1%, +6.6 bp at 30 min, flap 3.5%. By period: Aug-Sep 57%, Oct 1-21 27% (-23 bp), Oct 22 - Nov 10 58% | the baseline to beat |
| 2026-11-11 | In-play gate at 1.5 or 2.0 instead of 2.5 | 1.5: 14.1/day, 47.0%, +3.0 bp. 2.0: 10.2/day, 48.9%, +3.9 bp | looser gates add losers; keep 2.5 |
| 2026-11-11 | Robust daily yardstick (market-adjusted returns, 60 or 21 sessions, extreme days clipped) | 60 sessions: 48.5%, +2.6 bp. 21 sessions: 50.2%, +8.3 bp, 8.4/day; every variant added November entries that lost 14-17 bp | not shipped; the inflated yardstick acts as a brake in choppy markets |
| 2026-10-21 | Does extension (day move, distance from VWAP) predict a top? | No (AUC 0.41-0.47). Only signal: up entries whose entry or heating bar accelerated 1.5+ topped within 30 min 33% of the time against 14% | the "Extended, don't chase" tag (display); an engine gate only after 20+ live tagged entries confirm it |
| 2026-10-21 | Catching slow grinds earlier (looser trend list, trend entries, lower in-play gate) | no variant had a robust edge on 54 sessions | trend list set "earlier" for display; no trend entries |
| 2026-10-16 | Every entry traded as an at-the-money option | +$17 a contract at mid, -$170 after spread and commissions; only the spread (15% or less) and liquidity filters helped, by avoiding costs | verdict rules: spread and liquidity first |
| 2026-10-16 | How stale are the 15-minute-delayed option quotes? | the option verdict differs from the one 15 minutes later 26% of the time | readings are logged in `radar_option_history` (`python -m radar.option_lag`) |
| 2026-10-15 | 1-minute detection | 2-5 minutes earlier, more weak entries, differences inside grid-phase noise | not shipped |
| 2026-12-09 | Scan every 2 minutes? Scratch study, Yahoo bars (39 sessions of 5-minute, 18 of 1-minute, one quiet regime, ~2.8 entries a day): the engine on 5 phase-shifted grids | only 40% of entries fire in all 5 offsets, 24% in one (those: prec30 12%, n=17); entering at the first offset that fires 47%, -9 bp; once 3 offsets agree 59.5%, +19.6 bp (n=42), ~1.3 min later. Small sample, many comparisons: exploratory | scan cadence stays 5 minutes; follow-up pre-registered (§ Phase study) |
| 2026-12-09 | Pre-registered phase study on the server (`radar/docs/phase-study.md`; FMP 1-minute bars, 60 scored sessions Sep 16 - Dec 9, 521 symbols, halves 30 + 30) | Baseline offset 0: 6.3/day, prec30 50.9% (n=379), +4.6 bp, flap 3.2% (halves 48.1% / 53.6%). H1 consensus (3 of 5 offsets) vs fixed grid: 49.7% vs 48.1% and 54.3% vs 53.6%, +5.8 vs +2.1 bp and +9.4 vs +7.0 bp, 5.8/day, flap 3.7%, 0.7 min later on average: PASS, but far from the scratch 59.5%. H2 entries seen in exactly one offset: 29.9% (n=67) and 27.7% (n=47), -34 / -45 bp: PASS. H3 warming-up names at the heating bar: 46.3% / 54.6% against entries 48.1% / 53.6%; never confirmed 37.4% / 43.8% (62% of heating names): PASS. H4 winners' first 3 minutes: 10.6% / 13.9% of the 30-minute move: PASS; in the 3 minutes before entry losers moved more (+25 bp) than winners (+16 bp). Exploratory only: prec30 by offset 50.9% to 55.5%; K=4 55.6% (n=297) | scan cadence stays 5 minutes: nothing to gain by entering earlier. Agreement across grid phases filters weak entries (15% of live entries never reach consensus) at a small gain in the mean: a candidate for a display-only shadow tag, not an engine change. All four are point-estimate rules on one period |
| 2026-12-11 | Source study after 5 sessions (Dec 4 - 10): MarketData vs a Yahoo shadow read in the same refresh, 3,478 pairs, 440 tickers, 637 ticker-sessions | MarketData cached quote age (receipt minus `updated`, 2,854 pairs): median 1.1 s, p90 1.7 s, max 4.6 s. Lag test on the mid (1,066 pairs, 67 ticker-sessions): Yahoo matches MarketData best 15 min earlier in 39%, 20 min in 28%, the same moment in 7%; 85% closer to 15 min earlier than to now. Option verdict differs in 21.5% of pairs (Yahoo worse 350, better 398); 36% on names that moved > 1% in 15 min (194 pairs). Mid differs 3.5% at the median (p90 16%), 13.4% on fast names, 12.9% in the first 30 minutes (114 pairs, MarketData higher in 75%). IV (MarketData minus Yahoo): median +0.5 pts overall (higher in 53%), -0.7 on radar names, +2.3 on movers; |difference| 4.2 pts at the median with no lag structure | MarketData's cached quotes are about a second old and Yahoo's run 15-20 min behind. No one-sided IV bias on radar names, but the two IVs differ by ~4 pts at random, so the IV label differs in 30-36% of pairs. First-30-minute and fast-name cuts are still thin; the study runs to 10 trading days |
| 2026-11-11 | Multi-day setups, daily bars, 536 names, 156 sessions, next 5 sessions against SPY | down 8%+ over 5 days and above the 50-day average: +1.6%, right 54% (48% for any stock-day; halves +1.7% / +1.3%). Same drop below the average: +0.7%, 51%. Up 15%+ over 5 days: 0.0%, 45% | the Movers setups (`config.MOVERS`) |

**What the radar is not built for** (2026-11-11, CRWV / NBIS / SNDK / AMD): gap-and-hold days in high-beta
names on a strong market day. The thrust is measured against the market, so a +1.3% SPY morning leaves little;
CRWV did heat up and missed the next-bar confirmation by 8 cents. The Movers view exists for these.

## Phase study (read-only, 2026-12-09)

- **What:** `python -m radar.tools.phase_study` re-runs the unchanged engine (`radar-sm-2`, notch 3) on five 5-minute
  grids shifted by 0-4 minutes, built from FMP 1-minute history (60 scored + 20 seed sessions), and judges four
  hypotheses against `docs/phase-study.md` (the pre-registration: rules, pass criteria, what is not tuned).
- **Read-only:** no store, no database (started without `DATABASE_URL`), no snapshot, alerts or worker state; a test
  enforces it. Cache: `RADAR_BACKUP_DIR/phase-study/` (radar backup volume; never `/app`; no `*.jsonl.gz` or
  `*.tmp-hk` names there, which housekeeping owns). Disk ~2.5 MB a session of minutes, ~200 MB in all.
- **Run it:** deploy request `radar-phase-study` (starts `auto` = fetch then run, detached, outside 09:20-16:15 ET;
  start it again to resume), `radar-phase-report` (status, then the report). Stages also `status`, `clean`, `import`.
- **Fetch:** ~17.3k requests (521 symbols x 33 windows of <= 3 calendar days + 105 daily batches) at 3 a second,
  ~1 h 40 min; 20k budget per run; stops on 401-403, 20 rate limits in a row, or a window with > 2% failed symbols.
- **Run:** ~0.75 s per session and offset here (60 sessions x 5: ~4-10 min); peak 190 MB (the 40-session history is
  held as close and volume of the base sessions only; `prepare_day` is pinned to `replay._prepare` by a test).
- **Validated** on the 2026-12-09 Yahoo set (`import`): every offset's card and the scratch numbers reproduced exactly.
- **Unknown until it runs:** how far back FMP's 1-minute history goes (a window without SPY minutes ends the fetch;
  status shows the first session) and whether 3 calendar days per request still holds.

## Movers view (display only)

- `movers.py` `plain_movers`: plain percentage change since the prior close for every eligible name, no
  market adjustment. Kept in the snapshot (`movers`, `movers_as_of`): the 60 largest gainers and losers of
  2%+ today, the 25 largest per side over each of 3 / 5 / 10 / 20 sessions (5%+), and up to 40 dips in an
  uptrend. It stays listed after the close and across failed scans.
- Multi-day numbers come from `SymbolBaseline.closes` (the last 60 daily closes, stored in the day's baseline
  pack). A pack built before a field existed simply lacks it: new pack fields must default to empty and show
  up with the next morning's pack.
- `options.py` refreshes 50 movers per scan after the radar's own names (oldest reading first), carries their
  FMP context for 30 minutes, and keeps them out of `radar_option_history`. For radar names, news, press releases and 8-Ks
  are read on every refresh; the earnings calendar once per ET day and a name's analyst history and float hourly, or at
  once when it joins the radar (`radar_context_cache`, `context.py`).
- `swing`: what one at-the-money call / put costs for the first expiry 14-31 days out (one more chain request
  per ticker). `implausible_swing_sides` drops stale quotes (time value above 300% annualised volatility,
  price well under intrinsic, put-call parity off by more than 8% of the price).

## Fast refreshes between scans (display only, 2026-12-04)

- **Slots:** the worker's `fast_slot`: `OPTIONS.fast.interval_s` (120) after each scan start, i.e. boundary + 2:50
  and + 4:50 (scan at + 0:50, its full option refresh right after, next scan + 5:50). A slot runs only if
  `LIVE.timeout_s + OPTIONS.fast.timeout_s + guard_s` fit before the next scan; a slot reached > `late_s` late is
  skipped, never queued; each refresh skips a slot within `min_gap_s` of its own last run. Both run inside the
  worker loop, so they never overlap a scan, a "Scan now", a rebuild or each other. Regular session only.
- **Prices** (`radar/live.py`, `config.LIVE`, in the worker process): one FMP batch `/quote` (1 request up to 600
  names: radar names + listed movers) after each scan and in each slot, into `radar_runtime.fast_quotes`
  (`{schema, at, source, tickers: {T: {prev_close, pts: [[epoch, price], ...]}}}`, points <= 330 s, <= 8).
  `GET /api/radar` serves `fast_quotes` = `live.overlay(...)`: price, today, since entry, `chg_2m_pct` (reference
  75-165 s older, nearest 120 s) and `chg_4m_pct` (180-300 s, nearest 240 s), else null. A row older than
  `max_age_s` (300) or than the scan is not served: it ages out after the close or a failed refresh. Movers'
  today % uses the snapshot's own prev_close and re-ranks the list; multi-day moves and setups stay per scan
  (exact only with the pack's closes). Off without `FMP_API_KEY`.
- **Option quotes** (`radar.options --fast`, `refresh_fast`): radar names plus `movers_per_refresh` (40) movers,
  oldest first, only tickers whose row is from MarketData and from today; MarketData cached only with
  `maxage=fast_maxage_min` (2 min: an older copy is what the row already has). Never Yahoo, never live, never
  FMP context (carried from the row); a miss, failure or empty quote keeps the row ("kept"), and so does an older
  snapshot (`updated` before the row's: `not_newer`) or a reading whose price and at-the-money bid / ask / mid / IV
  equal the row's (`unchanged`, decided by content: `options.quote_key`, since the stamp may follow the request). Same
  document as the full refresh (`iv_first` kept, IV score, verdict inputs); not in `radar_option_history`.
  Off without a token, in live mode, or while the stored feed is off / blocked / under its floor.
- **Budget:** floors as credits shrink: fast movers 35k, fast radar names 30k, live 25k, movers 10k, all 2k.
  Per day (~154 slots): radar names ~8 x 154 = ~1.2k, movers 40 x 154 = ~6.2k, plus the full refresh ~4.6k.
  Counters: `option_feed.fast` (`last`, `day`); `option_feed.last` stays the full refresh's.
- **Never:** engine state, the snapshot, members, events, scan_log / pipeline_run_log rows, alerts, verdicts or
  filters (the 2 / 4 MIN moves are display only). Tests: `tests/radar/test_fast_options.py`, `test_live.py`.
- **Unmeasured until live:** how often MarketData's cache changes within 2 minutes (the kept reasons in
  Scanner health show it) and how fresh FMP's batch quote is in session.

## Source study: MarketData vs Yahoo (display / study only, 2026-12-04)

- **Question:** does MarketData give fresher option quotes than Yahoo? Answered by `python -m radar.source_compare`
  (read-only; deploy request `radar-compare` prints it to the public Actions log: tickers and aggregates only).
- **Collection** (`radar/shadow.py`, `config.SOURCE_STUDY`): in the full option refresh only, with MarketData on and in
  the regular session, after the real rows, history and feed are stored: up to `per_refresh` (12) tickers that
  MarketData served in that refresh (radar names first, then movers) are read again from Yahoo (`ticker_metrics(...,
  swing=False)`: ~3 requests a ticker, ~36 a refresh, ~2.8k a day; far less than Yahoo served before MarketData).
  Pair -> `radar_option_shadow` (both readings as `history_doc`, Yahoo's with `read_at` and `yahoo_times`). No
  MarketData request; never the live row, `iv_first`, `radar_option_history`, the feed counters or fallbacks.
- **Time cap:** no shadow read starts after `start_by_s` (40) from the refresh's start; reads still running at
  `deadline_s` (58) are abandoned (daemon threads), inside `OPTIONS.timeout_s` (75). Failed / quote-less Yahoo
  reads are counted (`option_feed.source_study.day`), never stored.
- **Stops by itself:** `trading_days` (10) sessions from the first day it stored a pair (`source_study.started`,
  carried in `option_feed`), or `end_date` when set; `enabled: False` switches it off.
- **Storage:** its own table, not `radar_option_history` rows: one row per (ticker, refresh) would collide with that
  table's (ticker, as_of) key, and `option_lag` keeps pairing real Yahoo-served rows untouched. ~12 x 78 = ~940 rows
  a day; pruned on write after `keep_days` (45), then housekeeping's 3-month row retention.
- **Report:** pairs, tickers, sessions and ticker-sessions (pairs inside one ticker-session are not independent);
  splits radar / movers, first 30 min / midday / last hour, fast names (> 1% in the 15 minutes before, from the
  stored MarketData prices); quote ages (MarketData `updated`; Yahoo nominal 15 min, its stock quote time and ATM
  last trade shown as what Yahoo says); disagreement on ATM strike, liquidity, IV label, spread bucket, the
  option verdict (`option_lag.option_class`, the 26% figure's definition) and the option-side verdict (plus IV /
  earnings / DTE <= 3; the frontend's momentum and timing parts do not depend on the source); |mid|, |IV|,
  |spread|, |stock| differences.
- **Lag test:** Yahoo's ATM mid / IV at t against MarketData's same contract at t, t-5 ... t-20 min (history +
  pairs, within 2.5 min): share of pairs whose closest reading is at each lag (ties shared, pairs equal at every
  lag left out) and the median distance per lag. Best match at ~15 min = Yahoo runs 15 min behind and MarketData
  removes it; at 0 = no measurable delay. "Not enough data yet" below 200 pairs / 20 ticker-sessions.
- **Quote age** (`radar/quote_ages.py`): `option_feed.quote_ages` (`basis: "receipt"`), a fixed-bucket histogram per
  ET day of `quote_age_s`, full refreshes' rows and every fast-refresh reading apart, plus stamps ahead of the clock,
  one / many `updated` values per chain, `within_2s` (every age <= 2 s: the stamp follows the read) and the full
  refreshes' rows by source. A document without that basis is started over. Blocks `MarketDataFeed` does not compute
  survive its rewrites through `marketdata.CARRIED`.
- **Report on ages and IV:** MarketData's age only from `md.quote_stamp` (pairs before 2026-12-05 are counted as "not
  measured", never as 0 s); signed MarketData - Yahoo IV (pts) and mid (%) per section: median, p10, p90, share higher.
- **Not done:** the backend's on-demand adapter knows each answer's age but keeps no aggregate; adding one would
  change `utils/marketdata_options.py`, so Scanner health shows ages for the radar only.

## MarketData's `updated` stamp and the quote age (2026-12-05)

- **Measured:** `quote_age_s` = the time the answer arrived (`MarketDataFeed._request`, our clock) minus the newest
  `updated` of the chain; raw values in the row's `quote_stamp` (`received_at`, `server_date` = HTTP Date,
  `updated_min` / `updated_max` / `updated_distinct`, `ahead_s`) and `quote_mode` (cached / live), also in
  `history_doc` and so in the source study's pairs. `updated` later than the receipt by > `stamp_ahead_tol_s` (2) is
  counted (`option_feed.day.stamp_ahead`, `last` / `fast.last`) and the age floored at 0.
- **Documented** (marketdata.app chain docs, 2026-11-30): `updated` = "the date and time of this quote snapshot";
  cached mode "may be a few seconds to several minutes old ... freshness is not guaranteed".
- **Measured** (probe on the server, 2026-12-05, market closed, 8 tickers): `updated` is the snapshot's time, not
  a serve time. Two cached reads ~10 s apart and a live read all returned Friday 16:00:00 ET; one value per
  chain. So receipt minus `updated` is a real age, and the "delayed" marker (`delayed_after_s` 300) and the 600 s
  guard (`max_age_s`) work on cached reads.
- **`maxage` is not a quote-age limit:** `mode=cached&maxage=5min` answered 203 with quotes 14.8 hours old, so it
  bounds how recently MarketData stored the copy, not how old the quotes are. The radar's own guard on
  `updated` is what rejects old quotes.
- **Unknown until the probe runs in session:** how old a cached snapshot is while the market trades, and how far
  it sits from a live read. The page still claims a quote time only for live reads ("as of"); cached reads say
  "MarketData, read HH:MM:SS".
- **Probe:** `python -m radar.marketdata_probe [--tickers A,B] [--gap 10] [--json]` (deploy request `radar-probe`):
  per ticker two identical cached reads `--gap` s apart (a 204 is retried once without `maxage`) and one live read
  of ~4 at-the-money contracts; prints status, Date, receipt, `updated` min / max / distinct, the shift between the
  two reads and the verdict (`follows_request` / `fixed` / `refreshed`). Under 200 credits; refuses while the feed is
  off; a 401 / 402 / 403 / 429 stops it; writes nothing (the radar's next Remaining header counts its credits).
  On a closed market it shows only whether the cache holds a copy and whether `updated` moves with the request.

## Data and experiments

- **FMP** (primary: quotes, daily bars, movers, 1-minute history) allows about 300 requests a minute and
  production shares the key: keep experiments at 3 requests a second or less. It has no US option chains.
  **20 GB per rolling 30 days** (reached on 2026-12-09 and 2026-12-30): normal use was ~16.5 GB, so check
  `/api/fmp-usage` (Schedule page) before any bulk download, and estimate its size first (1-minute bars ~150 bytes each).
  Every new FMP call site calls `fmp_usage.count(use, response)`; a test looks for it.
- **Yahoo** serves the option chains without a MarketData token, and per ticker as the fallback: about 15
  minutes delayed, no bid/ask until about 09:46 ET and empty after hours (such readings are not stored; the
  previous row is kept). Thin contracts can carry absurd stale quotes. Extended hours always use Yahoo.
- **MarketData.app** (`radar/marketdata.py`, `config.MARKETDATA`, on only with `MARKETDATA_TOKEN`; decided
  2026-11-28, Trader plan): real-time chains translated into Yahoo's shape, so the metric code is shared.
  - **Billing (docs, 2026-11-28):** live = 1 credit per contract returned; `mode=cached` = 1 credit per request
    whatever its size (paid plans, not trials; 204 = nothing within `maxage`, free). Counter resets 09:30 ET.
  - **Request pattern:** one cached request per ticker (expiries 0-70 DTE, strikes within ±12% of the radar's
    price, else the 40 nearest); a radar name's cache miss is read live (expiry list + front expiry + the
    at-the-money pair of the ~30-day and swing expiries, ~50-90 credits). Movers never go live.
  - **Budget rule:** left = min(header remaining, 60k cap - used today); live stops at 25k, movers at 10k,
    everything at 2k; 401 / 402 stop it until the reset, 403 (another IP) for 5 minutes, a credits 429 until
    the reset. State persists in `radar_runtime.option_feed` (each refresh is its own process).
  - **Shared account (2026-12-04):** the backend's on-demand menus use the same token (`utils/marketdata_options.py`,
    30k a day, its own state in `marketdata_budget`). The cap went 90k -> 60k so 60k + 30k leaves 10k of the 100k for
    the owner. The radar does not read the backend's state: the account-wide Remaining header already counts it.
    Both containers share the server's one IPv4 address (no IPv6 in compose), so no 403.
  - **Measured 2026-12-04:** 58 cached reads per full refresh (~8 radar names + 50 movers) = ~4.6k a day; the
    whole account used ~9.2k credits that day (full refreshes, fast refreshes from 10:27 ET, on-demand menus).
    Mode "live" for everything would be ~400k a day: Trader (100k) only works with cached.
  - **Tagging:** every row has `source` / `delayed`; a source switch resets `iv_first`; `option_lag` pairs
    Yahoo rows only; the IV score notes when today's IV is MarketData against the Yahoo-captured `iv_daily`
    history (the radar never writes `iv_daily`). Greeks stay the radar's own Black-Scholes.
  - **Unmeasured:** the age of cached snapshots in session (§ MarketData's `updated` stamp); tune
    `cached_maxage_min` and the floors only after an in-session probe.
- **Replay inputs:** a 5-minute CSV (`symbol,ts,open,high,low,close,volume`, `ts` = bar start in UTC epoch
  seconds, regular session only) and a daily CSV; `tools/replay_cli.py` shows the calls. Convert timestamps
  with an explicit seconds division: pandas' default resolution is not always nanoseconds.
- **A change that needs live data** can be dry-run inside a one-off container that reads production and
  writes nothing (replace `Tick._finish`), before any deploy.

## Traps

- **The quote age was all zeros (2026-12-04, 624 readings):** it was the refresh's start time (`now`, fixed before
  any request) minus `updated`, clamped at 0, so any `updated` after the refresh began read as 0 s. It is now
  measured against the receipt time, and a stamp ahead of it is counted, not hidden. Pairs and rows of that day
  carry no `quote_stamp`: treat their `quote_age_s` as unmeasured.

- **Mounting a file into `/app` creates it on the host.** `docker compose run -v x.py:/app/radar/new.py`
  leaves an empty `backend/radar/new.py` in the server checkout (the service bind-mounts `./backend`), which
  then blocks `git pull`. Mount under another path, or delete the stub.
- **Pulled code runs before the rebuild:** scans are subprocesses reading the bind-mounted checkout, so the
  next scan after a `git pull` already runs the new code.
- **The daily yardstick (`sigma_d`) inflates after a volatile fortnight** and the radar goes quiet (0
  entries on 2026-11-11). That is known and, so far, better than the alternatives measured above.
- **MarketData without a token answers only AAPL** (the free sample: the last fully closed session, `updated`
  days old, headers all 0, `mode=cached` -> 402). Its `dte` is counted from the data's session, not today:
  request exact expiries (`expiration=`), never `dte=` values. `expiration` takes one date, not a list.
  `docker compose restart radar` keeps the old environment: a new token needs `up -d` (deploy request `radar`).
- **A MarketData token cannot be used from a cloud session** (2026-11-29): this container's requests leave from
  several addresses, so the second request got 403 "only one device is permitted" and blocked the account for
  5 minutes. The token belongs on the server only; test elsewhere with tokenless AAPL.
- **A Trader trial token cannot drive the radar** (2026-11-29): `mode=cached` answers 402 (which switches
  MarketData off until the reset) and its data is the last fully closed session (`updated` 92 h old on a Sunday),
  which the freshness guard rejects. Confirmed on it: live reads bill 1 credit per contract
  (`X-Api-Ratelimit-Consumed: 12` for 12 contracts), limit 100,000, reset at the next 09:30 ET trading open.
- **Do not poll the server over SSH in a loop:** a connection every 30 seconds for 10 minutes got further
  connections reset. Wait inside one session.
