# Utils — Data Sources, Sentiment, yfinance Gotchas

## Sentiment Analysis (FinBERT)

News sentiment uses `ProsusAI/finbert`, a BERT model fine-tuned on financial text. The wrapper is in `utils/finbert.py`:
- `score_sentiment(text)` — single text, returns float in [-1.0, 1.0]
- `score_batch(texts)` — batch scoring, used by news_scanner for efficiency
- Score = P(positive) - P(negative) from softmax output
- Model lazy-loads on first call (~500MB, cached by HuggingFace)
- Runs on CPU (torch CPU-only installed via `--index-url https://download.pytorch.org/whl/cpu`)

**Accuracy, measured 2026-12-24** (`services/finbert_review.py`, deploy request `finbert-review`, read-only, no model
call; bar 85% fixed beforehand): **not accurate enough**. Against the audit's referee on 283 pairs naming the company:
69% agreement [63, 74] (the study's small model 76%), 17 opposite calls (small model 1), 13 of its 82 negative calls
were good news. That sample over-represents real news. Over all 97,871 still-linked pairs FinBERT takes a side on 69%,
the small model on 27%, mostly on opinion pieces, recaps and macro. Label order (positive, negative, neutral) is
correct. One score per article, whatever company it is linked to. Better labels alone are no reason to expect
returns: the small model's event score did not predict them either (`docs/news-event-study.md`).

## Data Sources

Unified in `utils/data_sources.py` with rate limiting and fallback chains:
- **Analyst ratings** (scored): FMP (primary) → Finnhub; rows without a firm or a date are dropped. `get_rating_history` reads Yahoo's upgrades / downgrades with price targets for display only (`services/CLAUDE.md` § analyst_tracker)
- **Earnings calendar**: FMP (primary, provides EPS estimates) → yfinance
- **Insider trades**: FMP (primary) → Finnhub. `insider_side(code)` = BUY / SELL for open-market trades ("P-Purchase", "S-Sale", "P", "S"), None for awards, exercises, gifts
- **Prices/fundamentals/options**: yfinance (primary, no key needed); MarketData.app for on-demand option reads only (below)
- **News**: Finnhub → FMP → NewsAPI. Per-ticker Finnhub uses a **3-day rolling window** (`from=today-3,to=today`) so Monday's premarket scan catches Sat/Sun articles and Tuesday-after-holiday catches the holiday's news. URL + content-hash dedup in `scan_news` absorbs the overlap with prior runs at no cost. Each item carries `provider` (finnhub / fmp / newsapi), stored on the row. Separately, the store-only extras step reads FMP stock news, press releases and SEC filings through `radar.context.fmp_request` (key masked; `services/CLAUDE.md` § news_extras); those rows never reach this chain's readers. Known quirk, left as is: the FMP fallback stores `publishedDate` (US/Eastern) as a naive time.

## MarketData (on-demand option reads)

`utils/marketdata_options.py`, config `MARKETDATA_ONDEMAND` in `config.py`, on only with `MARKETDATA_TOKEN`.
- **Opt-in per call:** `get_options_chain(..., source="marketdata", consumer=...)` and `get_option_contract_quote`. A default call is the unchanged Yahoo read (no tag). Users: Options Lab (`options_lab`), strike recommender routes (`strikes`), watchlist strike scan (`watchlist_strikes`, cached only), Research's suggested contracts (`research`), positions, the P&L snapshot and the exit watch (contract quotes), and the engine's suggested contracts (`engine_contracts`, cached only, prices only). Nothing that is scored or kept as history opts in (pipeline options phase, Greek signals, 15:00 IV capture, unusual options, quant): that stays Yahoo's (`tests/test_marketdata_options.py` guards it).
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

## News labels (`news_kind.py`, display only)

`news_kind(headline)` gives the label shown with a headline (`kind` in `/api/news` and breaking news). The stored `category` stays what the score reads, but cannot be shown: its keywords match inside other words and MACRO is also its "nothing matched". Rules were tuned on ~9,000 real headlines (about 70% fit no label and get none); cases in `tests/test_news_kind.py`.
