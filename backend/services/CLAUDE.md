# Services — Pipeline & Domain Logic

The daily workflow runs as a phased pipeline orchestrated by APScheduler in `scheduler.py`. All times US Eastern (intent; container is UTC — see `backend/CLAUDE.md`).

**Market-open order** (phases do not wait for each other, so the clock keeps them apart): options 09:35, news 09:45, recommendations 10:00 (30 minutes after the open; the first recommendations of the day), industries 10:45. After the close: options 16:15, recommendations 16:30, news 16:45, industries 17:15. `tests/test_schedule_order.py` pins the order.

## Pipeline Phases

0. **universe_discoverer.py** — Scans FMP market lists and news-trending tickers into `discovery_candidates` (`PENDING`). **Not scheduled and not a pipeline phase** (removed from `ALL_PHASES`, the cron and the presets on 2026-10-23); it runs only from `POST /api/universe/discover`, and approval is API-only (the Universe page was removed).
1. **watchlist_manager.py** — Daily rotation (05:30 ET), at most **once per ET day**: it writes a `pipeline_run_log` row (phase `watchlist_rotation`, meta `et_date` / added / removed / refreshed) in its own transaction, and a later run that day (the "Full" preset, a re-run) logs and returns `skipped`. Every rule is a commented constant in `config.py`:
   - **Candidates**: active `universe_stocks` minus `ROTATION_EXCLUDE` (SPY, QQQ, XLE, XLF, HYG, EWZ). Stock data (yfinance) first, then the liquidity filter (≥ $5B cap, ≥ 2M avg volume) BEFORE any FMP call.
   - **Scoring** (weights unchanged): analyst grades and earnings dates come from `analyst_ratings` / `earnings_calendar`. A ticker's inputs are re-fetched through `AnalystTracker.scan_ratings` + `EarningsCalendarService.refresh_calendar` (so they are stored) only when stale: members (and names removed within that window) are fresh while the ratings and earnings phases succeeded within `ROTATION_INPUTS_MAX_AGE_DAYS` (3), other tickers while an earlier rotation's marker lists them as refreshed within 3 days. yfinance `get_stock_data` is still called per ticker (no stored market cap / volume).
   - **Hysteresis**: enter if sector rank ≤ `ENTER_RANK` (10) or score ≥ weakest removable sector member + `ENTER_MARGIN` (5); catalyst / rating-change names first. A member exits after ranking worse than `EXIT_RANK` (15) or failing the filters on `EXIT_DAYS` (2) consecutive runs (`watchlist.weak_days`, reset on a strong run; a ticker without stock data that day is left unchanged). No automatic exit before `MIN_STAY_TRADING_DAYS` (5) NYSE trading days since `added_date` (`radar/calendar_nyse.py`).
   - **Caps**: `MAX_WATCHLIST` 60, `MAX_PER_SECTOR` 12, `MAX_CHANGES_PER_DAY` 10. Budget order: shrink while over a cap (lowest scores among removable names, rule exits first) → additions into free slots → rule exits → refill → one-in-one-out swaps (entrant beats the weakest removable member of its sector by `ENTER_MARGIN`).
   - **Protected** (never removed automatically): `is_manual`, `is_locked`, an OPEN `positions` row (any user), unusual options activity. The grace lock of a manual rotate-in (`entry_reason == GRACE_LOCK_REASON`) is cleared after `LOCK_DAYS` (10) trading days; user locks and manual entries do not expire.
   - **Unusual options** (`services/unusual_options.py`, shared with the routes): the last completed session's end-of-session snapshot (taken after the close) has call volume ≥ 3x the average end-of-session volume of the 20 sessions before it (≥ 5 of them). The 09:35 snapshots never count.
   - **Toxic** (`TOXIC_CONVICTION_DAYS` 3 consecutive SELL/STRONG_SELL): only when `DROP_TOXIC` (default False); then it overrides unusual-options protection but respects the minimum stay.
   - **Snapshots**: never deleted. The rotation writes EXISTING for members without a row today plus NEW_ENTRANT / REMOVED; manual add/delete, rotate-out and custom-universe injection append their own rows via `record_snapshot_change` (one row per date+ticker, status updated in place).
2. **analyst_tracker.py** — Detects rating changes since prior close, classifies as TIER_CHANGE/PT_CHANGE/INITIATION/REITERATION, scores by firm tier (T1=bulge bracket, T2=mid-tier, T3=boutique). `analyst_ratings.source`: `fmp` / `finnhub` (and NULL, older rows) are scored; `yahoo` (price targets, real times) is **shown, not scored**: every scoring read of the table goes through `scored_only()` (a test checks it). Display: `merge_for_display`, `insider_summary`, `GET /api/analysts/{ticker}`.
3. **earnings_calendar.py** — (`split_reports` / `report_reaction` feed `GET /api/earnings`) Tracks earnings dates, manages catalyst windows (T-14 to T+10). Sanitizes yfinance garbage in `earnings_time` (float values → null) and `fiscal_quarter` (revenue estimates → null). `refresh_calendar` (watchlist + held names) removes a stored date the provider has moved: no reported EPS, no longer listed, and another date within 45 days is (`moved_row_ids`); empty fields never overwrite stored ones. `next_earnings` + `report_before_expiry` answer "does it report before this option expires".
4. **news_scanner.py** — Fetches/categorizes news into 7 categories (EARNINGS, ANALYST, MACRO, SECTOR, INSIDER, PRODUCT, GEOPOLITICAL), scores sentiment via **FinBERT** (ProsusAI/finbert) using batch inference. FinBERT returns continuous scores in [-1.0, 1.0] with financial domain understanding. Model loads once (singleton in `utils/finbert.py`) and persists in memory. Tracks per-ticker relevance via `news_ticker_relevance` junction table (many-to-many). Relevance scored by text matching: HEADLINE=1.0, SUMMARY=0.7, API_RELATED=0.5, SEARCHED=0.3. **Two-tier dedup**: (1) same `source_url` → skip insert but backfill relevance rows for newly-relevant tickers; (2) for everything that passes URL dedup, compute SHA-256 over normalized `(headline + summary)` and look up `MarketNews.content_hash` — when a row with that hash already has a `sentiment_score`, **reuse it instead of calling FinBERT**. Catches wire-story reprints and verbatim aggregations across different URLs. **Per-ticker fetches run concurrently** via `asyncio.gather` bounded by `settings.NEWS_FETCH_CONCURRENCY` (default 10) — the general-market fetch is folded into the same gather so it overlaps with per-ticker work. Tune the env var down if upstream 429s appear, up if you've moved to a paid Finnhub/FMP tier.
4a. **news_extras.py** (store only, since 2026-12-18) — after the news phase's scan (06:30 / 09:45 / 16:45 ET and a manual news phase; never the hourly intraday scan) stores FMP stock news, press releases and SEC filings (8-K, 6-K, amendments) per watchlist ticker as `market_news` rows with `is_extra = true`, `provider = 'fmp'`, `kind` news / press_release / filing, no FinBERT score, no impact. Why: the 2026-12-18 measurement found the sentiment signals add nothing, and event-based news needs a history of primary sources that the Finnhub-first chain never stored. Rules:
   - **Every reader keeps to the legacy set** with `db.news_sets.legacy_news()` (engine, intraday, breaking strip, alerts, news / trends API, Research, Charts, reports, discovery, both studies). A query on `news_ticker_relevance` alone joins `market_news` for it. `tests/test_news_extras.py` fails when an extra reaches a reader or a file queries `market_news` without the helper.
   - **De-dup:** an extra is skipped when its URL or content hash is already stored (filings: URL only); legacy rows are never changed. `scan_news` de-dups against legacy rows only and deletes an extra copy of a story it inserts (legacy wins), so the live path is exactly as before.
   - **Requests:** 4 per ticker (news, press, 8-K, 6-K), ~240 a run, ~720 a day, paced at 3/s; 401/402/403 turn an endpoint off for the run, 429 stops it; fail soft, counts and errors (key masked) in the phase's `pipeline_run_log.meta.news_extras` (Schedule page "details"). Caps, forms, excerpt length: `config.NEWS_EXTRAS`. No FMP key: no-op.
   - **Times:** offset-less FMP times are US/Eastern; a date-only (or 00:00:00) press / filing date is 23:59:59 ET of that day; filings use `acceptedDate`.
   - **Unverified until production runs:** whether the plan serves press-releases and sec_filings, payload shapes and volumes, and whether `type=8-K` also returns 8-K/A.
5. **options_analyzer.py** — Pulls chains via yfinance. Its snapshot stores the IV cost score (`iv_score`) of the latest clean `iv_daily` reading, from `iv_collector.score_for_ticker`; a ticker with no reading in 7 days is measured on demand, which gives nothing outside market hours. IV rank and percentile come from that clean history only. Detects unusual activity (a contract's volume > 1.5 × its open interest; `detect_unusual_activity` also needs volume > 500). Suggested contracts (`select_optimal_contracts`) read **every expiry in the playbook's DTE window** (chain mode `dte:min-max`, else the next one within 21 days), need open interest ≥ 500, a cost of at most `MAX_CONTRACT_COST` ($1,200: the owner's limit; buy price × 100) and ask/bid ≤ 1.15, and are priced at the middle of the bid and ask; `price_basis` "last" marks a contract without a quote. The row keeps bid, ask, source, quote time and the earnings date when it falls before expiry. Includes **strike recommender** (`recommend_strikes` / `recommend_strikes_all`) with three risk profiles (conservative/moderate/aggressive) and budget-filtered contract selection.
5a. **deep_options_analyzer.py** — Expert-level single-ticker options report. Consumes a DTE-spread chain (`DataSourceClient.get_options_chain(ticker, mode="spread")` returns up to 8 expirations bucketed 0-7/7-21/21-45/45-90/90-180/180+d); the Options Lab route passes `consumer="options_lab"`, so the chain is MarketData-first (`utils/CLAUDE.md` § MarketData) and the report / row carry `quote_source`. Its live IV score is never stored; on MarketData it notes that the history is Yahoo's. Computes: ATM greeks table with Rho/Vanna/Charm/Vomma, a live IV cost score from its chain (the latest clean reading off-hours), vol term structure (contango/backwardation), 25-delta skew, expected moves, max pain per expiry, signed gamma exposure (GEX), pin magnets, P/C OI by expiry, liquidity rating. Outputs a strategy verdict (LONG_CALL / LONG_PUT / BULL_CALL_SPREAD / BEAR_PUT_SPREAD / BULL_PUT_SPREAD / BEAR_CALL_SPREAD / IRON_CONDOR / LONG_STRADDLE / NO_TRADE) selected by bias × IV bucket (LOW = cheap, HIGH = pricey/expensive IV cost) × earnings proximity, plus a `hidden_risks` list (IV_CRUSH, THETA_BURN, VEGA_EXPOSURE, PIN_RISK, LIQUIDITY, NEGATIVE_GEX, BACKWARDATION, PUT_SKEW, ASSIGNMENT_RISK). ATM IV falls back to median of valid near-ATM strikes when direct-ATM contract has stale weekend quotes.
6. **recommendation_engine.py** — Stacks signals into conviction scores (-100 to +100), generates rationale text, selects optimal options contracts, classifies STRONG_BUY through STRONG_SELL. Each day's recommendation is stored independently (`uq_rec_date_ticker` constraint). `analyze_single(ticker)` runs the same pipeline but returns a data dict without persisting — used by the Research feature **and** the intraday news rescore path (and rotate-out). Only Research passes `chain_source="marketdata"`: its suggested contracts come from a MarketData-first chain (`quote_source` in the result); its Greek signals, the `options_snapshots` row and any `iv_daily` reading stay on Yahoo, so conviction uses the scheduled engine's inputs. Every other caller prices its contracts from MarketData's cache (consumer `engine_contracts`, Yahoo on a miss). A same-day rerun without real quotes (16:30, after hours) keeps the day's earlier quoted contracts when the direction is unchanged (`choose_contracts`). `persist_revision(ticker, result, reason=, min_conviction_delta=)` writes that dict back to `recommendations`, bumping `revision_number` / `revised_at` / `revision_reason`; when `min_conviction_delta` is set, the write is skipped if action is unchanged and |Δconviction| is below it (used by intraday news to suppress cosmetic churn).
7. **intraday_news.py** — Hourly news poll + targeted rescore. Runs 08:15–16:15 ET, Mon–Fri (9 ticks/day). Each tick: scans news for last ~75min (15min overlap absorbs upstream lag, `source_url` dedup makes it free) → runs `filter_material_news()` → for each affected ticker with a rec today, calls `engine.analyze_single()` + `persist_revision(reason=..., min_conviction_delta=5.0)`. Materiality: `relevance ≥ 0.7` (ticker named in headline/summary — `API_RELATED` 0.5 tags from the per-ticker query are tangential and never qualify) AND any of `impact_level == HIGH`, `|sentiment| ≥ 0.4`, or `category ∈ {EARNINGS, ANALYST, GEOPOLITICAL} AND |sentiment| ≥ 0.3` — the `|sentiment|` threshold is **symmetric** so negative shocks trigger rescores equally with positive surprises. Skipped if main pipeline is mid-run. After the rescore loop, `alerts.dispatch_breaking_news()` pushes every material trigger to users with `news_spike` enabled (Discord when configured) immediately — same `news_spike:{ticker}:{news_id}` dedup key as the 30-min alerts scan, message carries the rec diff when a revision persisted and a `?ticker=` deep link when `PUBLIC_APP_URL` is set. `services/breaking_news.py` reuses `filter_material_news()` to build the Dashboard breaking strip.

## IV cost score (daily capture + rules)

`services/iv_collector.py` runs the `iv_capture` cron at 15:00 ET, only while the regular session is open (`capture_skip_reason`; the loop stops at the close, counted as `after_close`); early-close days get theirs at 12:00 (`run_iv_capture_early_close`). Names without a reading are tried once more 5 minutes after the first pass; the run's meta lists what is still `missing`. An on-demand reading (`score_for_ticker`) is also taken only during the session.
- **Universe:** the watchlist, open positions, research tickers of the last 30 days and the Radar universe (`radar/universe.py`), about 550 tickers and about 25 minutes of yfinance calls (blocking calls in the default executor, one at a time). It shares Yahoo with the quant chains job at 15:40 ET and the radar worker's 5-minute chains: a capture running past 15:40 overlaps the quant job.
- **Output:** one `iv_daily` row each (IV30, front IV, HV20, HV60), logged to `pipeline_run_log` as phase `iv_capture`.
- **Rules that read the score** (`utils/iv_score.py`, design in `docs/iv-score-design.md`):
  - Options Lab IV bucket: from the score number (LOW < 35, HIGH ≥ 60), not the event-floored label, because the matrix branches on earnings itself.
  - IV_CRUSH: a BUY verdict with an event priced in, which floors the label at pricey.
  - Rich IV signal at 70 or more.
  - Risk level LOW needs a score below 60; a missing score never counts as LOW.
  - Suggested contracts: 60 or more adds a "pricey" note. It is always one contract (older rows say `*_DEBIT_SPREAD`,
    but no second contract was ever chosen).
  - The Radar's option_lag class.
- **Radar:** reads `iv_daily` read-only for each name's history (`RadarStore.load_iv_histories`).
- **Backfill:** `python -m services.iv_backfill --days 365` (`EODHD_API_KEY`) rebuilds the history from EODHD end-of-day chains with the same IV30 code.
  - It needs only the options add-on (`/api/mp/unicornbay/options/eod`), not an EODHD price plan. Daily closes come from Yahoo (`DataSourceClient.get_daily_prices`, one call per ticker). Yahoo's closes are split-adjusted while EODHD keeps the listed strikes, so days before a split get no reading.
  - One request per ticker and day. The API filters on the contract's last trade date, so only the record whose id ends in that day is kept.
  - Rows are stored as `source='eodhd'` and never overwrite existing rows, so a rerun resumes where it stopped.
  - Live captures are `source='yahoo'`. On 2026-10-19, AMZN's front IV was 29.2% at about 15:00 (Yahoo) and 29.4% at the close (EODHD).

## Manual rotate-out (user-driven swap + on-demand rec)

Lets a user select watchlist/recommendation tickers and swap each out for the strongest next-in-line universe candidate, generating the replacement's recommendation immediately in the background. Two `WatchlistManager` helpers back it:
- **`propose_replacements(remove_tickers, n_per=1)`** — scores only the non-watchlist universe (never `ROTATION_EXCLUDE`) via `score_candidates()` + `apply_filters`, returns the top candidate per removed ticker, **preferring the same sector** (keeps the sector-balanced watchlist intact); falls back to the global top with `cross_sector=True` when the sector is exhausted. De-dupes candidates across removals.
- **`evaluate_rotation_gate(ticker, ...)`** — hard-block gate. Blocks if ANY of: an OPEN position in the ticker; latest rec `entry_strategy=PRE_POSITION`; a leading positioning signal fired (`LEADING_PRE_POSITION_SIGNALS` — now a module constant in `recommendation_engine.py`, points>0); active earnings catalyst window (T-14..T-0); unusual options activity (`services/unusual_options.py`); or bullish high conviction (BUY/STRONG_BUY & conviction ≥ 40).

API: `POST /api/watchlist/rotate-out/{preview,commit}` + `GET .../status` (see `backend/api/CLAUDE.md`). The commit's background worker `_run_rotation_analysis_background` (in `routes.py`) reuses the `/research` refresh chain (ratings→earnings→news→options) then `analyze_single` + `persist_revision(reason="watchlist_rotation")` — writing to the shared `recommendations` table, **not credit-gated** (it's a watchlist action, not premium Research). New entrants are marked `is_locked=True` with `entry_reason = GRACE_LOCK_REASON` (grace lock, expires after `LOCK_DAYS` trading days) so the next daily rotations won't immediately evict them.

## Signal Stacking (conviction scoring)

Signals are stacked across eight categories. Classification thresholds: ≥60 STRONG_BUY, 30-59 BUY, -15 to 29 HOLD, -30 to -16 SELL, ≤-31 STRONG_SELL.

**Analyst signals** (ratings dated today or in the previous session, or first seen since then and at most 5 sessions old: `analyst_tracker.is_recent`): T1/T2/T3 upgrades (+15 to +40) / downgrades (-15 to -40), PT raises (+10/+15) / cuts (-10/-15). **Analyst Revision Cluster** (+10/+15 or -10/-15): ≥2 distinct T1/T2 firms acting bullish (or bearish) within the last 14 days — captures sustained positioning shifts rather than single-firm reactions.
**Earnings signals**: Beat (+20), Beat+Raised (+30), Miss (-20), Miss+Lowered (-30), Active Catalyst Window (+5). Window spans **T-14 to T+10** (ACTIVE) — extended from T-7 to get ahead of IV expansion / institutional positioning typically seen 10-14 days pre-earnings.
**Technical signals**: RSI oversold/overbought (±10/±15), price vs 50d SMA (±10), price vs 200d SMA (±5), 5d/20d momentum (±10), volume-confirmed moves (±10), short squeeze setup (+15), high short interest (-5).
**Drawdown signals**: Sharp 1d drop >5% (-15), rapid 2d drawdown >7% (-20), rapid 3d drawdown >10% (-15), distribution/heavy selling volume (-10). These fire independently and stack.
**Reversal signals**: Oversold Bounce Setup (+15/+20) and Strong Reversal Setup (+20/+25) fire only when drawdown is active AND RSI <30 AND price near support (200d SMA or 52w low). Selling exhaustion (low down-day volume) adds confidence.
**52-week & value signals (context-gated)**: Near 52w high (+5), deep pullback (+10 normally, +5 if actively declining). Below consensus PT (+10 normally, +5 if actively declining). Gating prevents value traps during falling-knife scenarios.
**Relative strength**: Stock vs SPY 5d momentum comparison. Outperforming (+10), underperforming (-10). SPY data fetched once per pipeline via `get_market_benchmark()`.
**OHLC candlestick signals**: Gap-Down After Up Day (-12), Upper Wick Rejection (-8), Close Near Low (-5), Close Near High (+5). Derived from Open/High/Low in yfinance 2-month history. Silently skip when OHLC unavailable — all close-only signals unaffected.
**Options signals**: Unusual call volume (+15) / put volume (-15) vs 20-day historical avg, put/call OI skew (±10), **Rich IV** (-10 at IV cost score ≥ 70; named "High IV Rank" before 2026-10-23). **Smart Money Positioning** (+12): fires when 3-day trailing avg call volume ≥2x 20d baseline AND the clean 30-day IV rose ≥10% over ~5 trading days — institutional accumulation ahead of a catalyst.
**Greek signals**: Computed from Black-Scholes (`utils/greeks.py`) using yfinance IV per contract. Heavy Theta Decay (-8 if ATM theta >3% premium/day, -5 if >2%). IV Crush Risk (-12 if earnings within 7 days AND vega >8% premium per 1% IV). IV Spike Warning (-12 if the clean 30-day IV rose ≥25% over ~5 trading days; skipped when IV Crush Risk fired). Favorable Theta (+5 if theta <1%, near-term DTE ≤14, and score >30). Greeks replace the crude moneyness-based delta estimate with proper BS delta. Gamma, theta, vega are computed on-the-fly (not persisted — too ephemeral).
**News signals**: FinBERT sentiment scaled by magnitude and article count (±5 to ±15), sector tailwind/headwind (±10). **When geopolitical signals fire, news sentiment points are halved** to reduce double-counting (same articles drive both signals).
**Geopolitical signals**: Keyword-detected events (MILITARY_CONFLICT, TRADE_WAR, SANCTIONS, DIPLOMATIC_BREAKTHROUGH, OIL_DISRUPTION, REGULATION) from MACRO/SECTOR/GEOPOLITICAL news. Sector-specific impact mapping — same event has different points per EdgeFlow sector (e.g., military conflict: Energy +18, Semis -12). Points scaled by FinBERT sentiment magnitude (0.6x–1.0x of base), clamped ±20 per signal. One signal per event type (deduplicated). **Total geopolitical contribution capped at ±20** to prevent correlated events (e.g., MILITARY_CONFLICT + OIL_DISRUPTION) from stacking beyond a single event's impact. Detection in `utils/geopolitical.py`.
**Other**: Insider buying (+5) / selling (-5), stock already moved (-5). **Insider Buy Cluster** (+8/+12) supersedes the generic "Insider Buying" signal when ≥2 distinct insiders bought in the last 30 days AND buy count > sell count — convergent accumulation is a stronger pre-position trigger than raw dollar value.

## Entry strategy (PRE_POSITION) triggers

`_determine_entry_strategy()` marks a rec as `PRE_POSITION` when EITHER:
- Catalyst window is ACTIVE (T-14 to T-0) AND conviction ≥ 30, OR
- A leading pre-position signal is present AND conviction ≥ 25. Leading signals: **Analyst Revision Cluster**, **Smart Money Positioning**, **Insider Buy Cluster**. This lets PRE_POSITION fire weeks before an earnings catalyst when institutional positioning clusters. Rationale text names the leading signal instead of "catalyst window active" when it triggers this branch.

Otherwise, with conviction ≥ 30 the move today decides, by direction: **REACTIVE** when the stock is up > 3% (the move agrees with the bullish call, entry chases it) and **PULLBACK** when it is down > 3% (a red day against the call: wait for the selling to stabilize). Before 2026-10-12 REACTIVE used |move| > 3%, so a BUY on a falling stock read "catalyst already in motion". The rationale states the actual move ("stock down 3.9% today against the call").

## Geopolitical signals

`utils/geopolitical.py` (used by the recommendation engine and the industry analyzer) scans 48 h of general news. An article is an event only when its HEADLINE carries an anchor term for that event (tariff, export control, sanctions, missile, OPEC cut, Strait of Hormuz, ...) and headline + summary give >= 2 keyword hits. Matching is whole-word (plural/verb endings count once, overlapping phrases merge; a multi-word anchor in the headline counts double). Skipped: single-company results stories ("X's margins/sales/earnings ..."), tariff or sanctions RELIEF headlines, defense contracts ("missile deal"); fuel export bans are oil events, not trade wars; "nuclear deal" means Iran, not a utility's power deal. Tests: `tests/test_geopolitical.py` (real headlines from 2026-10-05..12).

## Third-party partner news

**Which articles name a company** is decided only by `utils/company_match.py::find_company` (used by
`compute_ticker_relevance` and `is_third_party_mention`): explicit tickers, whole-word names, and extra evidence for
names or tickers that are ordinary words (`utils/ordinary_words.py`: Target, Visa, NOW). Never go back to lower-cased
substring matching. Measured 2026-12-24 on 8,983 real headlines x 400 large companies (Yahoo's own tags as the key,
which miss some real mentions): links Yahoo does not confirm fell from 5,720 to 282 on the held-back half, confirmed
ones from 3,583 to 3,524. A bank named only as the analyst ("UBS Adjusts Amgen Price Target") is THIRD_PARTY (0.6).
Rows stored before the fix keep their old relevance, so studies over older news still contain the wrong links.

`utils.scoring.is_third_party_mention()` flags headlines that are another company's announcement naming the ticker only as a partner or platform ("Aviz Networks Delivers ... for the Marvell ..."): the ticker is not in the first 3 words, the headline starts with a named company and an announcement verb, and a linking word (for / with / on / built on / partners with ...) precedes the mention. For such pairs `compute_ticker_relevance` returns 0.6 `THIRD_PARTY` (below the intraday rescore bar of 0.7) and `assign_impact_level(..., third_party=True)` never returns HIGH. Tests: `tests/test_entry_strategy_and_partner_news.py`.

Technical indicators (RSI-14, 5d/20d momentum, volume ratio, drawdown metrics, consecutive down days, down-day volume ratio, OHLC candlestick metrics) are computed from yfinance 2-month price history via `DataSourceClient.get_technical_indicators()`. Moving averages (50d, 200d), short interest, and 52-week range come from yfinance `.info` via `get_stock_data()`. SPY benchmark comes from `get_market_benchmark()`.

## Strike Recommender

Three risk profiles control delta ranges, DTE windows, and contract filtering:
- **Conservative**: delta 0.50-0.80, DTE 7-30 — ITM/ATM, high probability
- **Moderate**: delta 0.30-0.55, DTE 14-50 — ATM to slightly OTM, balanced
- **Aggressive**: delta 0.10-0.35, DTE 21-75 — OTM, maximum leverage

Reads the DTE-spread chain (`get_options_chain(ticker, mode="spread")`, shared cache with the deep analyzer): the default next-4-expirations chain misses the moderate/aggressive DTE windows. Filters: OI ≥ 10, ask/bid ratio ≤ 1.50, premium * 100 ≤ budget. Delta computed via Black-Scholes using yfinance IV per contract (`utils/greeks.py`). Gamma, theta, vega also returned per contract. Contracts with heavy theta (>3% premium/day) are scored lower. Explanation text includes greek warnings (HIGH THETA, HIGH VEGA). The `/strikes/all` endpoint fetches the options chain once and returns all three profiles in a single response. The routes pass `consumer=` (MarketData-first, `quote_source` in the result; the 60-ticker watchlist scan is cached-only); a call without it is the plain Yahoo read.

## Industry (Sector-level) Recommendations

Separate analyzer in `services/industry_analyzer.py` produces one BUY/HOLD/SELL recommendation per industry as its own unit — not an aggregation of ticker convictions. Runs as final pipeline phase `industries` after ticker-level `recommendations`; scheduled at 10:45 and 17:15 ET (45 min after each recommendations run) so the Dashboard sector cards stay fresh on cron-only days. UI: card grid on Dashboard + full detail view at `/industries` with 30d conviction sparkline.

- **Signals** (7): Breadth (% bullish members, % above 50d SMA), Cap-Weighted Conviction (large caps matter more), Sector ETF technicals (RSI-14 + 20d momentum of SOXX/XLF/XLE/XLV/XLK/ITA/XLU/XLC per `config.SECTOR_ETFS`), Aggregated News Sentiment (FinBERT avg across sector-relevant articles), Geopolitical Impact (via `utils/geopolitical.py` — sector map extended to 8 sectors), Catalyst Density (sector earnings in next 14d).
- **Scoring**: composite clamped [-100, +100]. Same classification bands as ticker recs: ≥60 STRONG_BUY, ≥30 BUY, ≥-15 HOLD, ≥-30 SELL, ≤-31 STRONG_SELL.
- **Table**: `industry_recommendations` with `uq_ind_rec_date_industry`. Re-runs same-day replace via delete-before-insert. Stores raw observations + JSON signals array + top-3 representative tickers.
- **ETF RSI/momentum**: fetched via yfinance `history(period="3mo")`; RSI computed with Wilder's method inline.
- **Geopolitical sector impact map**: `_SECTOR_IMPACT` in `utils/geopolitical.py` now covers all 8 sectors across 6 event types. Net geopolitical contribution is capped at ±25 per industry per run to prevent correlated events from dominating.

## Charts (dynamic visualization builder)

Dataset-first BI in `services/chart_builder.py`, UI at `/charts`. Three curated datasets — picked over universal pivot to avoid nonsensical column combinations on a heterogeneous schema:

- **ticker_time_series**: one ticker, multi-metric line chart over date range. Metrics span recommendations (price, conviction, signal_count, target/stop), options snapshots (iv_rank, iv_percentile, put_call_ratio, atm_iv, volumes), and aggregated news (avg sentiment, article count). Optional SMA smoothing window.
- **signal_breakdown**: bar chart of recommendation signal occurrences. Aggregations: count / sum / avg / min / max over signal points. Filters: tickers, actions, date range. Top-N limit.
- **industry_comparison**: industry-level metric across industries. Two views — `trend` (line per industry over date range) or `snapshot` (bar at latest date). Metrics from `industry_recommendations` columns (conviction, breadth %, ETF RSI/momentum, news sentiment, geopolitical, catalysts).

Each dataset has its own handler that builds parametrized SQL (no string concat). Standardized response: `{dataset, x_label, y_label, chart_type, series: [{name, data: [{x, y}], ...}], meta}`. Frontend uses Recharts (`LineChart` / `BarChart`) with `unifyRows` to merge multi-series across a shared X axis. Form state syncs to URL params (`useSearchParams`) so charts are shareable / bookmarkable.

To add a new dataset: define a handler method in `ChartBuilder.query()` dispatch and add the dataset entry to `/api/charts/datasets`. Frontend form picks up new metric keys automatically; new dataset shapes need a new form component in `ChartsPage.tsx`.

## Multi-bagger Scanner (positional, separate from tactical engine)

Separate universe + separate signal stack in `services/multibagger_scanner.py`, UI at `/scanner`. Targets 3–12 month horizon "shooting stars" (SNDK/NVDA/SMCI-type multi-baggers) rather than tactical 2-week setups. Do **not** mix this into the recommendation engine — the horizons are incompatible.

- **Universe**: `multibagger_universe` table, ~95 growth candidates seeded from `services/multibagger_seed.py` grouped by theme (AI_MEMORY, AI_COMPUTE, AI_APPS, POWER_NUCLEAR, ROBOTICS_SPACE, AUTONOMY_MOBILITY, FINTECH_CRYPTO, BIOTECH_GLP1, QUANTUM, SAAS_GROWTH, RECENT_IPO_SPINOFF). Extendable via `POST /api/scanner/universe` or the page UI.
- **Signals** (6): Revenue Growth Accelerating (YoY Q-latest vs Q-prior in pp, up to +25), Margin Expansion (gross margin YoY Δ in pp, up to +20), Top-Decile 12m Momentum (percentile rank of 12m return vs scanner universe, up to +25), Analysts Chasing (price ≥ avg PT, up to +15), Recent IPO/Spinoff (stock age ≤24mo via `firstTradeDateEpochUtc`, up to +15), Revision Cluster (90d count of bullish actions from `analyst_ratings`, up to +20).
- **Scoring / tier**: composite clamped [0, 120]. Tier: HOT (≥4 signals fired AND composite ≥60), WATCH (≥3 signals OR composite ≥40), MONITOR (≥2 signals), IGNORE otherwise.
- **Data sources** (added in `utils/data_sources.py`): `get_income_statement_quarterly` (FMP quarterly income statements, 5 periods), `get_long_horizon_returns` (yfinance 1y history → 3m/6m/12m returns), `get_stock_age_months` (yfinance `firstTradeDateEpochUtc`).
- **Run cadence**: Weekly cron Friday 17:30 ET (`weekly_multibagger_scan` job) + manual via `POST /api/scanner/run` (background task; ~3–5 min for 95 tickers on cold cache). Both paths call `run_multibagger_scan()` in `multibagger_scanner.py`, which owns the module-level `scanner_run_state` single-flight guard (backs `GET /api/scanner/status`) and logs to `pipeline_run_log` under phase `multibagger_scan`. Each run replaces same-date rows via delete-before-insert; `uq_mbs_date_ticker` prevents duplicates.
- **Numeric column widths**: Ratios (`rev_growth_*`, `pt_chase_ratio`, margins) use `Numeric(10–12, 4)` to accommodate small-denominator blowups (a company going from $1M → $500M revenue produces a 500.0 YoY ratio that overflows narrower types).

## Outcome Scoring (recommendation feedback loop)

`services/outcome_tracker.py`, cron `outcome_scoring` at 18:00 ET weekdays. Marks every recommendation's spot forward return at **T+1/5/20 trading days** into `recommendation_outcomes` (one row per rec, `uq_outcome_rec`). `hit_*` is direction-adjusted (BUY family wants return > 0, SELL family < 0, HOLD keeps returns but no hit). Entry = the rec's captured `current_price`, falling back to last close ≤ rec date. Pending = last 180 days (`BACKFILL_DAYS`) without a matured row; one `get_daily_closes` yfinance fetch per ticker per run; recs older than 60 days with no data are force-matured. Aggregation lives in `GET /api/outcomes/summary` (overall / by-action / per-signal hit rates, sign-adjusted by signal points) and renders at `/performance`. Positions carry an optional `recommendation_id` FK (set by the "Open Position" deep-link) for realized-P&L attribution.

**Signal report** (`services/signal_report.py`, read-only: SELECTs in a read-only session; deploy request
`signal-report`, `docs/deploy.md`). What the Performance page does not measure: forward returns from
`quant_daily_bars` minus SPY (second line: minus the sector ETF), each signal vs the other recs of the same date
(moving-block bootstrap over dates), episodes (first day of a ticker's run) instead of repeated daily rows,
dose-response of the news signals, and four pre-declared exploratory news-sentiment variants scored by IC.
Entries: close of the rec date, and the next session's open (the tradable one). A rec row is deleted and
re-inserted on every write, so its signals and `created_at` are those of the last write (mostly 16:30 ET, after
the close). `python -m services.signal_report [--days 180] [--signals "A,B"] [--json]`; minimums, variants and
the time limit are constants at the top of the module.

**Measured 2026-12-18** (10,581 recs, 2026-06-22..12-17, 166 tickers, returns minus SPY, against the other recs of
the same day, episodes): "Positive News Sentiment" (1,369 episodes) -4 bp at T+1, -31 at T+5, -46 at T+20
[-152, -3]; "Negative News Sentiment" (450 episodes) intervals all include 0; no dose-response (stronger
sentiment or more articles does not mean a larger move). The 48-hour sentiment average itself has an information
coefficient of +0.016 / -0.004 / -0.020 at T+1 / T+5 / T+20, and the three alternative averages (relevance >= 0.7,
relevance x 12-hour decay, distinct stories) are no better. So the news sentiment signals add nothing as built, and
re-weighting the average does not fix it. One period, the 16:30 run's signals only. The same table shows the
trend signals pointing the wrong way in this period ("Strong 5d Momentum" -83 bp at T+5 against same-day names,
"Above 50d SMA" -75): not yet examined.

**News event study** (`services/news_event_study.py`, offline; result below: inconclusive). Tests the follow-up to the measurement
above: a small LLM (`MODEL`, Haiku tier) labels each stored article-ticker pair (relevance >= 0.7, one per content hash
and ticker) with fixed enumerations (event type, subject, direction, materiality, novelty, confidence), and the
labels are scored with `signal_report`'s machinery. The rules, hypotheses and pass criteria are pre-registered in
`docs/news-event-study.md`; anything changed there or in the prompt after labels exist is a new version, reported apart.
- **Read-only:** DB access only through `signal_report.make_engine` (SELECT guard); labels, manifest and state go to
  `RADAR_BACKUP_DIR/news-event-study/` (the backend mounts the radar backup volume). Never the live pipeline.
- **Spend gate:** `classify` refuses above `APPROVED_MAX_DOLLARS` (0 = no spend; the owner approved $25 on 2026-12-22 after
  reading `plan`; raising it or `MAX_DOLLARS` needs a new approval). Hard caps (`MAX_*`) count the API's own usage across resumes. Prices are an assumption in a constant: verify.
- **Run:** deploy requests `news-event-plan`, `news-event-study` (detached, resumable, single flight), `news-event-report`
  (`docs/deploy.md`). Prompt text is untrusted data (escaped, delimited; parser accepts only the enumerations).
- **Result: INCONCLUSIVE** (2026-12-24; 208,316 pairs, recs 2026-06-26..12-23, $14.88). H1, H2+, H2- and H4 failed, but
  the label audit then missed its bar, so this is not evidence against event-based news. A re-test needs a new version
  on new data with better labels. Numbers: `docs/news-event-study.md` § Result and § Label audit.
- **Label audit** (`services/news_label_audit.py`, deploy requests `news-label-audit` / `news-label-report`, owner's blind
  reading `scripts/news-judge.sh`; $5 cap, $1.24 spent): on pairs that counted, the direction agrees with a stronger
  model in 81% [75, 86] (bar 85%) and with the same model's second run in 76%. Public log = counts only.
- **Wrong links in the stored history:** 53% of the study's 208,316 strong links (relevance >= 0.7) fail today's matching
  rule (ON 35,276 of 40,125; BILL, TTD, ET, GPN, FSLR nearly all). They hardly touched the event score (486 of 12,602
  counted pairs) but were in every FinBERT average, so the 2026-12-18 sentiment measurement above is of a polluted signal.

**News link re-test** (`services/news_link_retest.py`, deploy request `news-link-retest`, read-only): the engine's 48 h
average over the last 180 days with the links today's matching rule makes, same articles and scoring. Its pass rule was
fixed in the module docstring before any result; do not tune it on the report.
**Measured 2026-12-24: news points NOT SUPPORTED** (10,464 recs, 2026-06-27..12-24; 53% of the stored links survive).
Corrected links, T+5, next open, minus SPY: IC -0.015 (t -0.6; halves -0.049 / +0.023); positive episodes -43 bp
[-91, +15] against same-day names; negative ones did not lag (they beat the others by 42 bp, interval includes 0).
Correcting the links changes the IC by 0.000 (t 0.0): wrong links were not why the signal fails. The fix makes the
signal fire MORE often (4,007 rec days against 3,183). Context only, never a rule from this sample: names with
negative news that names them BEAT the others over 20 sessions by 187 bp [77, 258].

**Score review** (`services/score_review.py`, deploy request `score-review`, read-only): does the total conviction score
rank stocks, what does each signal family add, does news tone order names correctly, and four news tests (size of move,
already moved, unusual volume, sector / geopolitical points). Families, tests and pass marks were fixed in the module
docstring before any result; a new engine signal needs a family there (a test fails otherwise).
**Measured 2026-12-24** (10,464 recs, 131 dates to 2026-12-24, next open, minus SPY, T+5): **the total score does not rank
stocks**, IC -0.025 (t -0.9, both halves negative); strong-buy names -45 bp and strong-sell names +64 bp against the
day's average rec. No family of the main ones passes alone; one vote per family is no better (-0.028).
- **News tone points** decide or reverse 16,081 same-day pairs and are right in 49.5% [46.8, 52.3]; exact ties go from
  1.2% to 1.5% without them, so removing them costs almost no resolution. Sector and geopolitical points add nothing.
- **News is already priced:** over about two sessions before the entry, names with positive / negative tone had moved
  119 / 193 bp in the tone's direction; after it, nothing in that direction (negative ones rose 217 bp in 20 sessions).
- **Leads for new data only (small, may be chance among about 25 verdicts):** an unusual amount of news ranks the SIZE of
  the next 5 sessions' move (+0.030, t 2.2); options-flow points add +0.008 (t 2.1); `other` (high short interest,
  already moved) passes alone (+0.073, t 2.2), but short interest fires on few names.
Do not re-weight signals on this sample; test any new score on recommendations dated after 2026-12-24.

**New score test** (`services/score_v2.py`, `docs/score-v2-test.md`, deploy request `score-v2-report`, read-only): the leads
above as a fixed rule, judged only on recs from 2026-12-28, at 60 finished rec dates (about 1 April 2027, t >= 2.8) and
120 (late June 2027, t >= 2.0). It prints no result before a look is due; do not peek with `score-review` on the new
dates. Until it is done, a change to the options-flow signals, "High Short Interest", "Stock Already Moved", the matching
rule or the iv_daily capture changes the test's inputs: record it in the doc's change log.
- **Contract audit** (`services/contract_audit.py`, deploy request `contract-audit`, read-only): are the `suggested_options`
  contracts tradable, fairly priced and worth buying, judged on the 15:40 ET chain snapshots? Rules in its docstring. The
  owner's limits it uses: $500-1,200 a trade, a 20% trailing stop on the premium, mostly single calls and puts. The
  16:30 run replaces the day's row, so stored contracts were mostly picked from after-hours quotes.
  **2026-12-25:** 1,457 of 6,541 BUY / SELL recs since April have a contract (22%). Without one on snapshot days (400): 37% had
  a contract that passes every filter beyond the next 4 expiries, 31% open interest < 500, 20% premium > $10. 89% of stored
  contracts were picked outside market hours; of 88 with a quote that day the stored premium was below the bid in 32% and
  above the ask in 24%. A 20% stop: the spread uses a quarter of it, a 1.5% stock move the rest (62% chance within a
  day). Returns: 38 trades on 9 days, not enough data (held 10 sessions -15%, with the stop -43%, all 38 stopped).
- **Contract replay** (`services/contract_replay.py`; deploy requests `contract-replay` = the download, spends MarketData
  credits up to `MAX_CREDITS`, and `contract-replay-report`): past recs (up to 2026-12-24) replayed on MarketData's
  end-of-day option history: stored contracts, today's rules, longer / deeper contracts, exits and 20 / 30 / 40% stops.
  Rules in its docstring. Files in `/backups/radar/contract-replay`, never the database; resumable; refuses market hours;
  no results before the download is complete. One quote a session: it says nothing about same-day trades.
  **Result 2026-12-25** (5,099 credits; April to December 2026; bought at the ask, sold at the bid, before commissions):
  no test passed. After 10 sessions: stored contracts -14.6% a trade (1,398; 30% win), today's rules -15.2% (584; 31%),
  45-75 days -8.1%, delta 0.70 -12.8%, the opposite side -9.2%. Averaged per entry day (the test): stored -0.1%
  [-17.9, +15.0], rules -4.6% [-22.6, +7.8]; longer, deeper, exit timing and direction NOT SHOWN. Stops NOT SHOWN: a 20%
  stop closes 95% of trades, 84% of those that would have won; per day -2.6% (closing prices), -5.2% (intraday estimate)
  against no stop. Do not quote any of these variants as better than another.
  MarketData history facts (Trader plan, read 2026-12-25): from 2010, 1 credit per 1,000 quotes, row = 16:00 ET close,
  open interest = the prior session's, 404 = no data (free), asking for `columns` drops the `s` field.
- **Day-trade test** (`services/daytrade_study.py`, deploy request `daytrade-test`, read-only, no download): seven same-day
  setups on the phase study's stored 1-minute bars, bought as an at-the-money option at a modelled price with measured
  spreads and commission. Setups, exits, costs and pass marks were fixed in the module docstring before any result: do
  not tune them on the report; a changed rule needs new days.
  **Result 2026-12-26** (69 sessions, 6,323 signals, only 607 with a usable option): no setup passed. Late movers held to
  the close lose (-6.9% a day [-9.3, -5.1], strict NO); the other six NOT ENOUGH DATA (radar: 20 option trades). The stock's own
  move after the signals averaged -0.07% to +0.26%, before any cost. A 20% trailing stop: -2.3 points a day [-5.4, -0.2],
  NO (not strict). Pricing check: correlation 0.59, bias -0.3%, typical miss 3.1% (averages usable, single trades not).
  Coverage limit: only 203 names have stored chain spreads (watchlist side; Yahoo at 15:40), median 14.1% of the price.
- **Monthly study** (`services/monthly_study.py`; deploy requests `monthly-study` = the download, up to `MAX_CREDITS` of the
  day's MarketData credits, and `monthly-study-report`): single options against two-contract spreads on 12 funds and the 48
  most traded stocks, every monthly expiry since January 2018, with trend and option-price selection. Rules and pass marks
  were fixed in the docstring before any result: do not tune them. Files in `/backups/radar/monthly-study`. A contract
  without an ask at the exit is valued as if exercised: dropping it would drop the buyers' losers (a simulated fair market
  showed the bias).
  **Result 2026-12-26** (44,786 credits; 108 months, 6,468 name-months; ask in, bid out, $1.99 an order + 0.07%): **nothing
  passed**. Per month, on the most at risk: call +5.3% [-4.1, +15.3] (funds -0.6%), 0.70 call +2.8%, bull put -2.0% [-5.4, +2.1]:
  NOT SHOWN. Put -16.1%, call spread -9.8%: NO; put spread -26.3%, bear call -8.7%: strict NO. Spreads did worse than the
  single option (calls -16.8 points, strict; puts -10.0). Trend, cheap / rich choice, both recipes and the 20% stop: NOT SHOWN.
  Closing credit spreads at half the credit +1.0 point [+0.2, +1.8]: YES, not strict, and of a losing trade. Do not loosen
  the rules on this sample. **GAP section** (added after the result was seen, no verdicts): per month with the whole / half /
  none of the buy/sell gap paid: call +5.3 / +8.2 / +11.2%, 0.70 call +2.8 / +5.6 / +8.6%, call spread -9.8 / -2.6 / +5.1%
  [-2.4, +13.5], bull put -2.0 / -0.1 / +2.1% [-1.2, +6.0], put -16.1 / -13.2 / -10.1%, put spread -26.3 / -18.9 / -10.4%,
  bear call -8.7 / -7.0 / -5.1%. So the gap explains the call spread's loss, not the bearish trades' losses. Calls were
  never compared with holding the stock itself.
- **Earnings data check** (`services/earnings_data_check.py`, deploy request `earnings-data-check`, read-only): is FMP's past
  report data good enough to test the drift after surprises. **2026-12-26: all eight bars passed** (40 large names since 2018,
  20 vanished companies): reports present 100%, expected + reported EPS 99.9%, date within a day of Yahoo 99.5%, before / after
  market 99.9%, busiest session is the report's 85.9%, beat / miss as Yahoo 96.2%, vanished companies' prices 20 of 20 and
  last reports 16 of 20 (exactly the bar). Limits: FMP's rows were last updated a median of 1,276 days after the report, so an
  expectation "as known then" is not proven; the delisted list works only at `/api/v3/delisted-companies` (100 a page, page 50
  = Sept 2025; `/stable/` past page 0 is HTTP 402); 248 stored tickers have daily bars since early 2018 (today's list, so mostly survivors).
- **Earnings drift study** (`services/earnings_drift_study.py`; deploy requests `earnings-drift` = the FMP download, no extra cost,
  and `earnings-drift-report`): do shares keep moving for 20 sessions after a big beat / miss or a big reaction. Names come from
  FMP's past calendar, so vanished companies are in. Rules, six groups and pass marks were fixed in the docstring before any
  result: do not tune them. Entries from 2026-01-01 are sealed: counted, never measured, kept for one clean second look at a
  rule that passes. Files in `/backups/radar/earnings-drift`.
  **Result 2026-12-27** (1,500 names of 2,655, 349 no longer trading; 12,558 events, February 2018 to December 2025): **no group
  passed, no option test**. 20 sessions, over the other reporters, in the surprise's direction: beat -0.08% [-0.65, +0.48], miss
  +0.42% [-0.29, +1.22], up +0.27% [-0.23, +0.78], down +0.21% [-0.29, +0.75], miss and down -0.27% [-0.97, +0.38]: NOT SHOWN;
  beat and up -0.17% [-0.88, +0.57]: NOT ENOUGH DATA (59 months, 60 needed). Only "miss" could still reach the 1% options need. About
  names trading $50M+ a day only (11,137 smaller events left out). The sealed year was not opened.
- **Slow rules study** (`services/slow_rules_study.py`, deploy request `slow-rules`, read-only): monthly trend and momentum rules
  on funds (Yahoo, since the 1990s) and stocks (the `earnings-drift` files, eligible only by what was known at the time)
  against holding SPY and half IVW / half IWM, in a $17,000 account with the owner's fees. Textbook settings, six rules and
  pass marks fixed in the docstring before any result: do not tune them. A pass goes on to paper, not to money.
  **Result 2026-12-27: no rule passed.** Yearly return / worst fall against holding SPY over the same years: trend S&P +9.3% / 25%
  (SPY +10.7% / 55%, 1993-2026), trend own mix +7.0% / 27% (own mix +9.7% / 55%, 2001-2026), sectors +7.9% / 47% (+8.1% / 55%), two
  regions +8.3% / 34% (+11.2% / 55%), top 20 stocks +17.7% / 51% (+14.6% / 34%, December 2018-2026; +11.1% with 40 names, +20.9%
  with 10: not stable), stocks + trend +4.8% / 49%. Trend rules halve the worst fall but give no better return for their swings
  than holding, and cost 6 points a year in the second half of the time.
- **Operations audit** (`services/ops_audit.py`, deploy request `ops-audit`, read-only): scheduled jobs and radar scans on
  time, alerts that arrived, page speed, host and table sizes. `SLOTS` mirrors `scheduler.py` (a test compares them).
  First run 2026-12-29 (20 days): radar 1,504 of 1,504 scans; jobs all on time since the 2026-12-10 times (earlier days miss
  only because the slots are the new ones); **0 of 22,924 alerts left the server** (no webhook, 17,877 were `news_spike`);
  **`pnl_snapshot` never finished in 21 runs**: `session.rollback()` expires `user` even with `expire_on_commit=False`, so
  `user.id` in the `except` block raises `MissingGreenlet` and hides the first error (still unknown). Same pattern in
  `alerts.py`, `digest.py`, `retention.py`: read `user.id` before the `try`.
- **Source audit** (`services/source_audit.py`, deploy request `source-audit`, read-only): earnings dates, ratings, insider
  trades, prices and implied vol against fixed bars, from stored rows and ~40 names asked live at Yahoo, Finnhub and FMP.
  **2026-12-25:** OK: before / after market timing 92.5%, upgrades present 100% (n 42), rec prices 100%, daily closes 100%,
  IV 15:00 vs 15:40 93%. Failed:
  - Earnings: 23% of past stored dates never happened (a moved date leaves its old row) and `get_catalyst_window` takes the
    earliest row: 4 of 40 next dates wrong, all too early. Fixed 2026-12-25
    (item 3 above); after one earnings phase E1 95% of 40 (2 now too late: watch), E2 84.8% of 830 (names no longer
    watched or held are not refreshed).
  - Ratings: no fetcher filled price targets (0%) and 53% of rows had no firm or the detection time as their date (the
    old Yahoo summary fallback, removed 2026-12-25; targets now come from Yahoo's history, display only). Only
    41% of upgrades / downgrades were still inside the old 48-hour window at a run (Friday's gone on Monday, late feeds);
    replaced 2026-12-25 by `is_recent`. 101 of 172 were first seen 2 or more days after their date; the new rule
    catches all 172.
  - Insider: FMP sends "P-Purchase" / "S-Sale", the engine tested for "P" / "S": 0 of 147 recognised. Now read by
    `data_sources.insider_side` and shown, but FMP trades add **no points** until a test supports them
    (`_check_insider_activity` skips `source == "fmp"`). Finnhub trades still score; their size is now `change`, not
    `share` (the holding after the trade).
  - Options: 66% of 09:35 volume readings repeat the previous close, so the 10:00 run's flow signals are yesterday's.
    Since 2026-12-25 `options_snapshots.volume_today_share` measures it (contracts last traded that day) and the page and
    signal text say "previous session's" below 0.5; the points are unchanged (an input of `docs/score-v2-test.md`);
    85% of recommended names have an IV reading that day (120 of the 178 gaps are the two half days, which the
    15:00 run missed; 12:00 run and second try added 2026-12-25).

## Positions marks (`services/pnl.py`)

`mark_option_positions` prices OPEN calls / puts for `/positions/refresh-all`, `/positions/{id}/refresh-price` and the 16:45 ET `pnl_snapshot`: the exact contract's MarketData mid (bid > 0, ask >= bid, spread <= 40% of mid), else its MarketData last trade, else Yahoo's last trade; it stores `price_source` / `price_basis` / `price_as_of`. The snapshot follows `config.PNL_SNAPSHOT_OPTION_MARK` (`"marketdata"` since 2026-12-04, `"yahoo"` = the old last-trade mark): the switch moved the P&L chart once, by the gap between last trade and mid of each open option.

## Exit watch (`services/exit_watch.py`)

Every 5 minutes of the session (first check 5 minutes after the open) open calls and puts are priced and checked against the owner's limits in Settings → Alerts: `exit_drop_pct` (default 20) below the best price, `exit_days_left` (default 3), earnings before expiry. On by default. A reminder only, never an order.
- **Best price** = the premium paid or `positions.peak_price`, raised only by a two-sided quote with a spread ≤ 20%. `entry_price` is never used: for an option it is the stock's price. A `stop_loss` counts only when it is below the best price.
- **Dedup:** price and time once a day per position, earnings when known and on the last session before it. An alert Discord refused is retried on the next check (`_dispatch_alert(retry_undelivered=True)`).
- **Blind spots:** no price from either source = no price alert; positions not recorded in the app are not followed; without a Discord webhook the alert only reaches the log.
- The Schedule page lists only its next run.

## Scoreboard, trade check and labels (the honest home page)

No tested idea has passed (§ Outcome Scoring), so the app suggests no trade: it keeps the owner's score and checks the trade they chose. `api/desk_routes.py` loads the data; the two services are pure and their rules sit in the module docstrings.
- **`scoreboard.py`**: closed trades after fees against the same money in SPY (dividends included, `quant_daily_bars`) over the same days. Options and stocks apart, open trades apart, options without a premium left out and counted. No verdict below 30 closed trades, then only when the 95% range excludes zero.
- **`trade_check.py`**: cost, worst loss, gap, exit alert, break-even and the owner's money rules (`user_preferences.money_rules`; starting limits are proposals, not measured). It must never say a trade is good. Quotes go through the MarketData budget as consumer `trade_check`.
- **`utils/labels.py`**: stored actions stay `STRONG_BUY` ... `STRONG_SELL`; every screen, alert, digest and PDF shows "Strongly positive" ... "Strongly negative". Mirrored in `frontend/src/utils/theme.ts`.
- When an idea is tested, add its result to `frontend/src/data/evidence.ts` (home page count, Knowledge › Test results).

## Delivery (alerts + AM digest)

`services/delivery.py` holds outbound delivery. **Discord webhook is the only real channel**: both the alerts worker (`alerts.py::_dispatch_alert`) and the AM digest (`digest.py::_dispatch`) send to the user's webhook when `alerts_config.channel == "discord"` AND `alerts_config.discord_webhook_url` is set (configured in Settings → Alerts). Otherwise both fall back to the structured-log email stub (no SMTP wired). `send_discord()` chunks to Discord's 2000-char limit and never raises — a failed send writes the `alert_log` row with `delivered=False, delivery_channel="discord"` so misconfigured webhooks are auditable; a failed digest send falls back to the log stub.

## Momentum Radar (worker container, not a pipeline phase)

`backend/radar/` (see PORT_SPEC.md):
- **Schedule:** warmup at 09:10 ET, then ticks at every 5-minute boundary + 50 s through close + 50 s; regular session only.
- **Ticks:** each tick runs as a subprocess with a 270 s timeout.
- **Data:** Yahoo, falling back to Nasdaq, with a per-endpoint circuit breaker.
- **Engine and parameters:** a deterministic state machine; `radar/config.py` PARAMS. Changing a signal parameter means bumping `params_version`, and the Knowledge RadarTab mirrors the values.
- **Alerts:** after each tick the worker calls `services.alerts.dispatch_radar_entries()` for ENTER events past `radar_runtime.alert_cursor`. The dedup key is `radar_entry:{event_id}`, the tier is the same as news_spike, and the periodic alerts scan never sends these.

## Quant jobs (display only)

`services/quant_runner.py` runs `python -m quant.run <job>` as a subprocess with a timeout (`quant.config.JOB_TIMEOUT_S`), logged as phase `quant_<job>` in `pipeline_run_log` (meta `result`), one run per job at a time. Cron (ET): `quant_chains` 15:40 weekdays (skipped unless the regular session is open, so early-close days skip it), `quant_close` 17:05 weekdays (bars, then forecast). Scheduled runs skip NYSE holidays; `POST /api/quant/run/{job}` skips no check. Model and rules: `backend/quant/CLAUDE.md`.

## Sector Universe

8 sectors, ~195 names in `universe_stocks`: the hidden candidate / sector dictionary (no UI page since 2026-10-23; the `/api/universe` endpoints remain). Besides rotation and rotate-out replacements it maps ticker → company for news relevance and ticker → sector for geopolitical signals, rec sector labels, the news industry filter and report names. Seeded from `config.SECTORS` on first init. Active watchlist is max 60 (12 per sector). Sectors: AI/Semiconductors, Fintech/Payments, Energy/Commodities, Healthcare/Biotech, Consumer/Cloud/Enterprise, Industrials/Defense, Power/Utilities/Nuclear, Communications/Media.

## Maintaining this file

This file is the source of truth for pipeline phases, signal scoring, and scanner logic. Update it whenever you change signal point values, add/remove signals, alter phase ordering, tweak scoring thresholds, add datasets, or revise scanner tiers — these are the things that drift fastest and are hardest to recover from code. Full rules in the root `CLAUDE.md` § Maintaining these files. Surface what you changed in your reply.
