# API Routes

All routes in `routes.py`. User-owned endpoints (positions, research, deep-options, strikes/snapshots) are **scoped by `current_user.id`**: reads filter, writes set, cross-tenant id access returns 404. ADMIN role (legacy user) bypasses entitlement gating.

```
GET  /api/me                           # Current user (id, email, role, provider, legacy_mode)
GET  /api/me/entitlements              # Tier + feature flags + monthly quotas + credit balances
POST /api/dev/token                    # Mint dev HS256 JWT { email } (gated by DEV_TOKEN_ENABLED)
GET  /api/watchlist                    # Active watchlist with status tags; ?date= for historical
GET  /api/watchlist/history            # Historical snapshots; ?ticker=&days= (no portal consumer)
GET  /api/watchlist/changes            # Entrants/exiters for a date; ?date=
POST /api/watchlist                    # Add manual ticker { "ticker": "AAPL" } (appends a NEW_ENTRANT snapshot row)
DELETE /api/watchlist/{ticker}         # Remove manual ticker (appends a REMOVED snapshot row)
PUT  /api/watchlist/{ticker}/lock      # Toggle lock (protected from rotation)
POST /api/watchlist/rotate-out/preview # Preview manual rotate-out { tickers: [] } → per-ticker { gate{blocked,reasons}, candidate|null }. Read-only; scores universe for next-in-line. Gate = open position held, or "strong imminent potential" (PRE_POSITION / leading signal / active catalyst / unusual options / bullish high conviction)
POST /api/watchlist/rotate-out/commit  # Commit swap { pairs:[{remove,add}] }. Re-validates gate server-side (hard block → blocked[]); removes outgoing (auto OR manual — unlike DELETE which only removes is_manual), adds candidate grace-locked (is_locked=true, expires after LOCK_DAYS trading days), records its own snapshot rows, then spawns background rec generation. → { status, committed, blocked, analysis_started }
GET  /api/watchlist/rotate-out/status  # Poll background analysis state → { running, started_at, tickers{ticker:pending|analyzing|done|error}, errors }
GET  /api/pipeline-dates               # Distinct snapshot dates (last 90 days)
GET  /api/recommendations              # Recs; ?action=&min_conviction=&date=&sort=conviction|revised_at  (default conviction; revised_at suppresses the personalized weighted re-sort)
GET  /api/recommendations/{ticker}     # Ticker rec history (last 30 days)
GET  /api/news                         # News feed; ?mode=general|ticker|followed|held&ticker=&min_relevance=0.3&category=&impact_level=&limit=
GET  /api/news/breaking                # Material headlines (intraday materiality rule) for watchlist + held tickers; ?hours=4&limit=20. Each item lists tickers with today's rec + revision diff when that headline triggered the rescore (services/breaking_news.py)
GET  /api/analyst-changes              # Upgrades, downgrades, new coverage, moved targets, 14 days: followed names or ?ticker= (display only, Yahoo rows included)
GET  /api/earnings                     # Reports coming up (30 days) and just out (14 days: result, expectation, first-session move) for followed names, or ?ticker= (api/desk_routes.py)
GET  /api/reports/daily                # Download PDF daily report; ?date= (default today)
GET  /api/options/watchlist/strikes     # Strike recs for all watchlist tickers; ?budget=; per-ticker quote_source (MarketData cached only)
GET  /api/analysts/{ticker}            # Rating / price-target changes and open-market insider trades, 90 days (context for the page)
GET  /api/options/{ticker}             # Latest options snapshot (incl. iv_score, the IV cost score object)
GET  /api/options/{ticker}/iv-history  # Clean daily IV30 / HV20 from iv_daily, percent, oldest first; ?days=
GET  /api/options/{ticker}/strikes     # Strike rec for one risk level; ?risk=&budget=; + quote_source (MarketData-first)
GET  /api/options/{ticker}/strikes/all # Strike recs for all 3 risk levels; ?budget=; + quote_source
POST /api/options/deep/{ticker}        # Run expert-level options analysis (greeks, vol structure, strategy, hidden risks, iv_score, quote_source)
GET  /api/options/deep                 # List deep analyses; ?ticker=&limit=&offset=
GET  /api/options/deep/{id}            # Single deep analysis
DELETE /api/options/deep/{id}          # Delete a deep analysis
POST /api/strikes/snapshots            # Save strike scan results { budget, results }
GET  /api/strikes/snapshots            # Load saved snapshot; ?date=
GET  /api/strikes/snapshots/dates      # List dates with saved snapshots (no portal consumer)
GET  /api/trends/{ticker}               # Daily trend data with SMA; ?days=20&sma=5
GET  /api/status                       # Health check, last refresh times
POST /api/refresh                      # Legacy full pipeline trigger (same as /pipeline/run with no body; no portal consumer)
POST /api/pipeline/run                 # Start pipeline; body { phases?: string[] } for selective runs
GET  /api/pipeline/status              # Poll pipeline progress (status, current phase, completed phases)
POST /api/research/{ticker}            # On-demand full analysis for any ticker (~30-60s); options_data carries iv_score; quote_source = the suggested contracts' chain
GET  /api/research                     # List research results; ?ticker=&limit=&offset=
GET  /api/research/{id}                # Single research result
DELETE /api/research/{id}              # Delete research result
GET  /api/universe                     # Universe grouped by sector + pending candidate count (no UI page since 2026-10-23)
POST /api/universe                     # Add stock to universe { ticker, sector }
DELETE /api/universe/{ticker}          # Soft-remove stock from universe
GET  /api/universe/candidates          # List pending discovery candidates
POST /api/universe/candidates/{id}/approve  # Approve candidate into sector { sector }
POST /api/universe/candidates/{id}/dismiss  # Dismiss candidate
POST /api/universe/discover            # Trigger discovery (the only way it runs; not scheduled)
POST /api/positions                    # Create position { ticker, position_type, quantity, entry_price, recommendation_id?, opened_on?, ... } (opened_on = the New York day of a trade recorded later; rec link validated quietly; bogus id → unlinked)
GET  /api/positions                    # List positions; ?status=OPEN/CLOSED, ?ticker=
GET  /api/positions/{id}               # Single position with P&L + recommendation
PUT  /api/positions/{id}               # Update mutable fields (stop_loss, target, notes, current_price)
POST /api/positions/{id}/close         # Close position { close_price, notes?, closed_on? } (400 for a future day or one before the opening)
DELETE /api/positions/{id}             # Hard delete position
POST /api/positions/{id}/refresh-price # Refresh one price: stock via yfinance, option at the contract's MarketData mid (services/pnl.py)
POST /api/positions/refresh-all        # Refresh every OPEN position the same way. Position rows carry price_source (marketdata|yahoo|manual), price_basis (mid|last), price_as_of
GET  /api/fmp-usage                    # FMP downloads of the last 30 days by use against the 20 GB plan limit (radar/fmp_usage.py)
GET  /api/scoreboard                   # Recorded trades after fees vs the same money in SPY; option money and limits (api/desk_routes.py)
GET  /api/trade-check/contracts/{ticker} # Expiries and strikes with bid / ask for the trade check form
POST /api/trade-check                  # { ticker, side, strike, expiry, contracts } → verdict stop|warn|ok, checks, numbers
GET  /api/scanner/universe             # List scanner universe (active tickers, grouped by theme)
POST /api/scanner/universe             # Add ticker { ticker, theme? }
DELETE /api/scanner/universe/{ticker}  # Soft-remove ticker
GET  /api/scanner/dates                # Distinct scanner run dates (180 day window)
GET  /api/scanner/results              # Scanner rows; ?date=&tier=&theme=
POST /api/scanner/run                  # Trigger scanner run (background; poll /scanner/status)
GET  /api/scanner/status               # Poll run state (running, started_at, last_result)
GET  /api/industries                   # Latest industry recommendations (one row per sector); ?date=
GET  /api/industries/{name}            # Industry detail: latest + 30d history + today's member recs (uses :path so AI/Semiconductors works)
GET  /api/outcomes/summary             # Recommendation performance aggregates; ?days=90&min_signal_n=3 → overall / by_action / per-signal hit rates
GET  /api/charts/datasets              # List available chart datasets + their metric/aggregation options (drives form rendering)
POST /api/charts/query                 # Run chart query — { dataset, spec } → { series, x_label, y_label, chart_type, meta }
```

## Radar
- `GET /api/radar`: the snapshot state plus `stale`, or `{status:'no_data', stale, message}` before the first scan.
- `GET /api/radar` also carries `ondemand_feed`: the backend's own MarketData usage (credits by menu, left of the 30k, stops, last fallback); null without a token.
- `GET /api/radar` also carries `options` (metrics by ticker for members + heating, each with `iv_score` and `source` / `delayed` / `fallback`), `scan_request` and `option_feed` (MarketData credits, sources and fallbacks of the last full option refresh, `fast` = the fast refreshes, `quote_ages` = today's quote-age histogram with bucket summaries, `source_study` = the MarketData-vs-Yahoo study's state and counts; null without a token).
- `GET /api/radar` also carries `fast_quotes` (`radar/live.py` overlay: `{at, age_s, source, max_age_s, rows: {T: {price, at, chg_day_pct, since_entry_pct, chg_2m_pct, chg_4m_pct}}}`, null when none or aged out); the snapshot fields stay the scan's.
- `POST /api/radar/scan`: any user; 202 pending request, 409 `market_closed` / `already_requested`, 429 `cooldown` (30 s).
- `GET /api/radar/settings` (saved sensitivity + dials), `PUT /api/radar/settings {levels}`: 202, saves and queues a session recompute (`scan_request.kind = "rebuild"`); 422 invalid, 409 while a scan runs.
- `GET /api/radar/history?days=&ticker=`: ended stays (EXIT paired with its ENTER by session, ticker, episode), newest first, max 2000.
- `GET /api/radar/events?days=&ticker=`, `GET /api/radar/ticker/{ticker}?session=`, `GET /api/radar/health`.
- `POST /api/radar/housekeeping?mode=dry-run|apply`: admin only; returns 202 or 409 (already running) or 503 (backup dir missing).

## Quant (`api/quant_routes.py`, included in `main.py`)
- `GET /api/quant/vol`: latest forecast per ticker → `{as_of, model_version, disclaimer, rows:[{ticker, sector, price, forecast_vol, realized_vol_21d, implied_vol_30d, iv_source, iv_to_forecast, ratio_pctl, reading, reading_basis, earnings_in_horizon, earnings_date, flags}]}`.
- `GET /api/quant/vol/{ticker}?days=365`: `{ticker, sector, model_version, disclaimer, rows:[{as_of, ...same fields}]}` (current model version only; 422 bad ticker).
- `GET /api/quant/status`: coverage (bars, chains, forecasts), last run per job, `running`, latest evaluation scorecard, model run counts. The `evaluation` block carries `har_verdict` (`better_significant` | `lower_not_significant` | `not_better`), `har_beats_trailing` (true only for `better_significant`), `har_lower_qlike`, `har_t_vs_trailing`, `long_run_beats_har` and `cleaning`, recomputed from `models` for older scorecards.
- `POST /api/quant/run/{job}` (`bars|chains|forecast`): admin only; 202, 403, 404 unknown job, 409 running.

## Maintaining this file

Update this file every time a route is added, removed, renamed, or has its method / query params / body shape changed. Keep the one-line descriptions concise — anything longer belongs in route docstrings or the relevant service file. Full rules in the root `CLAUDE.md` § Maintaining these files. Surface what you changed in your reply.
