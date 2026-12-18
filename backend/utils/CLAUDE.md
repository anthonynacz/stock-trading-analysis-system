# Utils — Data Sources, Sentiment, yfinance Gotchas

## Sentiment Analysis (FinBERT)

News sentiment uses `ProsusAI/finbert`, a BERT model fine-tuned on financial text. The wrapper is in `utils/finbert.py`:
- `score_sentiment(text)` — single text, returns float in [-1.0, 1.0]
- `score_batch(texts)` — batch scoring, used by news_scanner for efficiency
- Score = P(positive) - P(negative) from softmax output
- Model lazy-loads on first call (~500MB, cached by HuggingFace)
- Runs on CPU (torch CPU-only installed via `--index-url https://download.pytorch.org/whl/cpu`)

## Data Sources

Unified in `utils/data_sources.py` with rate limiting and fallback chains:
- **Analyst ratings**: FMP (primary) → Finnhub → yfinance
- **Earnings calendar**: FMP (primary, provides EPS estimates) → yfinance
- **Insider trades**: FMP (primary) → Finnhub
- **Prices/fundamentals/options**: yfinance (primary, no key needed); MarketData.app for on-demand option reads only (below)
- **News**: Finnhub → FMP → NewsAPI. Per-ticker Finnhub uses a **3-day rolling window** (`from=today-3,to=today`) so Monday's premarket scan catches Sat/Sun articles and Tuesday-after-holiday catches the holiday's news. URL + content-hash dedup in `scan_news` absorbs the overlap with prior runs at no cost.
- **Keys never travel in a URL**: `_fmp_get` sends the `apikey` header, `_finnhub_get` `X-Finnhub-Token`, `_newsapi_get` `X-Api-Key`. Only if FMP answers 401 to the header is the request repeated with `?apikey=` (then that API version, `/api/v3` or `/api/v4`, stays on the query parameter for the process, with one warning in the log).
- **Errors are key-free**: the helpers raise `DataSourceError` ("FMP /path: HTTP 401"), never httpx's own error, whose text quotes the full URL. `mask_secrets()` masks the three keys and any `apikey=` / `token=` value; use it on exception text that is stored or returned (`pipeline_run_log.error_message`, the rotate-out and Research error fields do). The `httpx` / `httpcore` loggers are held at WARNING because httpx logs each request URL at INFO. Tests: `tests/test_data_source_secrets.py`.
- **News times**: `published_at` leaves the client as UTC. FMP's `publishedDate` is US/Eastern without an offset, so `_get_news_fmp` converts it (`radar.context.et_to_utc`; an explicit offset or `Z` wins) and `NewsScanner._parse_datetime` always returns an aware UTC time (a string without an offset = UTC). FMP-fallback rows stored before 2026-12-18 are 4 (EDT) or 5 (EST) hours early and were not rewritten. Tests: `tests/test_news_published_at.py`.
- **Unverified with a real key (2026-12-18)**: that FMP reads the header on every endpoint above (the radar proves it for `/api/v3/quote` and friends; an anonymous probe cannot tell) and NewsAPI's `X-Api-Key` (documented; host not reachable from a cloud session). Finnhub's header was confirmed on all four endpoints by probe.

## MarketData (on-demand option reads)

`utils/marketdata_options.py`, config `MARKETDATA_ONDEMAND` in `config.py`, on only with `MARKETDATA_TOKEN`.
- **Opt-in per call:** `get_options_chain(..., source="marketdata", consumer=...)` and `get_option_contract_quote`. A default call is the unchanged Yahoo read (no tag). Users: Options Lab (`options_lab`), strike recommender routes (`strikes`), watchlist strike scan (`watchlist_strikes`, cached only), Research's suggested contracts (`research`), positions and the P&L snapshot (contract quotes). Scheduled jobs (pipeline options phase, scheduled recs, intraday rescore, rotation, 15:00 IV capture, unusual options, quant) never opt in: their histories are Yahoo's (`tests/test_marketdata_options.py` guards it).
- **Requests:** one cached `expiration=all` chain (1 credit, reused 60 s for every mode); on a miss a live read of the mode's expiries (expiry list 1 credit + |delta| 0.05-0.95, <= 60 strikes per expiry; iv30: 4 strikes), e.g. AAPL spread ~285-355 credits, iv30 ~25. Quotes: `/options/quotes/{OCC}/`, 1 credit; OCC = root (no padding) + YYMMDD + C/P + strike x 1000 in 8 digits; adjusted contracts get no symbol -> Yahoo.
- **Translation:** `radar.marketdata.translate`, cut to Yahoo's 7 contract fields. Greeks stay `utils/greeks.py` on the provider IV.
- **Budget:** 30k a day (radar 60k), stop at min(allowance - used, Remaining header - 2k) <= 0, live needs 1k left; 401/402/credits-429 off until 09:30 ET, 403 5 minutes; <= 4 requests in flight. State in `marketdata_budget` (key `backend`), shown in the radar's Scanner health (`ondemand_feed`).
- **Fallback:** any failure, stale chain (> 10 min old in session, age = receipt time minus `updated`; a cached answer's `updated` may be its serve time, see `backend/radar/CLAUDE.md` § MarketData's `updated` stamp), budget stop or missing token -> Yahoo for that call, tagged `quote_source.fallback_reason`. No token: no request, no log line, no DB access.
- **Unverified until a real token runs:** cached `expiration=all` hit rate and size, header values from the backend. Live band sizes were measured on the tokenless AAPL sample.

## yfinance Data Quality

yfinance returns inconsistent types that cause asyncpg crashes if not sanitized:
- **NaN for integers**: `volume`, `openInterest` can be `float('nan')`. Use `_safe_int()` helper in `options_analyzer.py`.
- **NaN/Inf for Decimals**: `stock_price`, `iv_rank`, `put_call_ratio` need NaN/Inf guards. Use `_safe_decimal()`.
- **Float for VARCHAR fields**: `earnings_time` and `fiscal_quarter` may be float or large numbers. Sanitized in `earnings_calendar.py` via `_sanitize_earnings_time()` (keeps BMO/AMC, drops numeric garbage) and `_sanitize_string_field()` (drops large numeric strings like revenue estimates).
- **Fields widened**: `earnings_time` is `String(50)` (was 20), `fiscal_quarter` is `String(50)` (was 10).

## Geopolitical Detection

`utils/geopolitical.py` detects keyword events (MILITARY_CONFLICT, TRADE_WAR, SANCTIONS, DIPLOMATIC_BREAKTHROUGH, OIL_DISRUPTION, REGULATION) and maps each event to per-sector point impacts via `_SECTOR_IMPACT` (8 sectors × 6 event types). Used by both ticker recommendation engine and `industry_analyzer.py`. Net geopolitical contribution is capped at ±20 per ticker, ±25 per industry per run.

## Greeks

`utils/greeks.py` computes Black-Scholes delta/gamma/theta/vega/rho using the chain's IV per contract (yfinance, or MarketData on on-demand reads; never the provider's Greeks). Used by strike recommender (`options_analyzer.py`), deep options analyzer, and Greek signals in `recommendation_engine.py`. `RISK_FREE_RATE` (0.045) is the one rate for every pricer; `radar/options.py` imports it too.

## IV measurement and the IV cost score

Design: `docs/iv-score-design.md`.
- **`utils/iv_measure.py`** is the one IV definition. IV30 is the constant-maturity 30-day ATM IV: the call/put average at the strike nearest spot, interpolated in total variance. Front IV is the first expiry ≥ 7 DTE. HV20/HV60 are close-to-close realised vols.
- **Quality gate:** only two-sided quotes count (spread ≤ 25% of mid, IV 5–300%). After-hours chains give **no reading**, never a junk number. The old front-week `atm_iv` history mixed 0.00 and 5.88 readings, so it is no longer used.
- **`utils/iv_score.py`** turns IV30, HV20 and the clean history into the 0–100 IV cost score:
  - Parts: a size-damped percentile in the history, with a regime window and a spike note, plus IV/HV.
  - Weights: 50/50 once 120+ clean days exist.
  - Labels and confidence: cheap/fair/pricey/expensive at 35/60/80; confidence high/medium/low.
  - Events: an earnings date or a front IV ≥ 1.2× IV30 floors the label at pricey.
  
  It is pure and tested in `tests/test_iv_score.py`.
- **Rank and percentile** now come only from the `iv_daily` history (`history.rank` / `history.percentile` in the score).

## Maintaining this file

Update this file when you add/swap a data source, change a fallback chain, discover a new yfinance sanitization gotcha, change the FinBERT model or scoring contract, or extend the geopolitical event/sector map. Full rules in the root `CLAUDE.md` § Maintaining these files. Surface what you changed in your reply.
