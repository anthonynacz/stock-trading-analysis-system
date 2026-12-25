from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    DATABASE_URL: str = "postgresql+asyncpg://edgeflow:edgeflow@localhost:5432/edgeflow"
    # Base URL of the portal, used for deep links in Discord alerts (no trailing slash).
    PUBLIC_APP_URL: str = ""
    FMP_API_KEY: str = ""
    FINNHUB_API_KEY: str = ""
    NEWSAPI_KEY: str = ""
    # EODHD (US stock options EOD, marketplace): only the one-off IV history backfill (services/iv_backfill.py).
    EODHD_API_KEY: str = ""

    # ── Auth / multi-tenancy ────────────────────────────────────────────────
    # When True, all protected routes resolve to the LEGACY_USER_EMAIL admin
    # user and JWTs are not required. Default ON during the SaaS retrofit so
    # existing UI keeps working; flip OFF when frontend auth integration ships.
    LEGACY_MODE: bool = True
    LEGACY_USER_EMAIL: str = "anthonynacouzy@gmail.com"

    # JWT verification — provider-agnostic. Configure ONE of:
    #   JWT_JWKS_URL   — for OIDC providers (Supabase / Clerk / Auth0)
    #   JWT_HS256_SECRET — for HS256-signed tokens (dev or simple flows)
    JWT_JWKS_URL: str = ""
    JWT_HS256_SECRET: str = ""
    JWT_ALGORITHMS: str = "RS256,HS256"  # comma-separated
    JWT_AUDIENCE: str = ""
    JWT_ISSUER: str = ""

    # Enables POST /api/dev/token (mints a short-lived HS256 JWT). Dev only.
    DEV_TOKEN_ENABLED: bool = False

    # Max in-flight per-ticker news fetches inside NewsScanner.scan_news. The
    # phase is bounded by Finnhub /company-news (60 calls/min on the free
    # tier); 10 is a safe default for a ~60-ticker watchlist.
    NEWS_FETCH_CONCURRENCY: int = 10

    # Anthropic API — used by research enrichment for narrative summary and
    # bull/bear/watch synthesis. When unset, enrichment skips the LLM calls
    # but still produces clustered news / sentiment timeline / top headlines.
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_MODEL: str = "claude-sonnet-4-6"

    model_config = {"env_file": [".env", "../.env"], "extra": "ignore"}

    @property
    def jwt_algorithms_list(self) -> list[str]:
        return [a.strip() for a in self.JWT_ALGORITHMS.split(",") if a.strip()]


settings = Settings()

# ── Sector universe ──────────────────────────────────────────────────────────

SECTORS: dict[str, dict] = {
    "AI/Semiconductors": {
        "universe": [
            "NVDA", "AMD", "AVGO", "MRVL", "QCOM", "INTC", "MU", "AMAT",
            "LRCX", "KLAC", "ASML", "TSM", "ARM", "SMCI", "ALAB", "CRDO", "CRWV",
        ],
        "max_stocks": 6,
    },
    "Fintech/Payments": {
        "universe": [
            "PYPL", "SQ", "SOFI", "V", "MA", "ADYEN", "FIS", "GPN",
            "COIN", "AFRM", "NU", "TOST", "BILL",
        ],
        "max_stocks": 6,
    },
    "Energy/Commodities": {
        "universe": [
            "XOM", "CVX", "COP", "SLB", "OXY", "EOG", "MPC", "VLO",
            "PSX", "HAL", "FSLR", "ENPH",
        ],
        "max_stocks": 6,
    },
    "Healthcare/Biotech": {
        "universe": [
            "LLY", "NVO", "ABBV", "JNJ", "PFE", "MRNA", "BMY", "AMGN",
            "GILD", "REGN", "VRTX",
        ],
        "max_stocks": 6,
    },
    "Consumer/Cloud/Enterprise": {
        "universe": [
            "AMZN", "MSFT", "GOOGL", "AAPL", "CRM", "SNOW",
            "PLTR", "NET", "SHOP", "UBER", "ABNB",
        ],
        "max_stocks": 6,
    },
    "Industrials/Defense": {
        "universe": [
            "LMT", "RTX", "NOC", "GD", "BA", "KTOS", "AVAV", "PWR",
            "CAT", "DE", "ETN", "HON",
        ],
        "max_stocks": 6,
    },
    "Power/Utilities/Nuclear": {
        "universe": [
            "VST", "CEG", "TLN", "NEE", "SO", "DUK", "AEP", "SRE",
            "GEV", "SMR", "OKLO", "CCJ",
        ],
        "max_stocks": 6,
    },
    "Communications/Media": {
        "universe": [
            "NFLX", "DIS", "META", "GOOG", "CMCSA", "VZ", "T",
            "TMUS", "SPOT", "TTD", "ROKU",
        ],
        "max_stocks": 6,
    },
}

# Representative sector ETFs — primary tape for industry-level technicals.
# Used by industry_analyzer for RSI / momentum computation.
SECTOR_ETFS: dict[str, str] = {
    "AI/Semiconductors": "SOXX",
    "Fintech/Payments": "XLF",
    "Energy/Commodities": "XLE",
    "Healthcare/Biotech": "XLV",
    "Consumer/Cloud/Enterprise": "XLK",
    "Industrials/Defense": "ITA",
    "Power/Utilities/Nuclear": "XLU",
    "Communications/Media": "XLC",
}

# ── Constants ────────────────────────────────────────────────────────────────

# ── Watchlist rotation rules (services/watchlist_manager.py) ────────────────
# Size caps, enforced by the daily rotation. Above a cap the rotation shrinks
# gradually: it drops the lowest-scoring removable names, at most
# MAX_CHANGES_PER_DAY per run, and exits get the budget before additions.
MAX_WATCHLIST = 60                  # total active names
MAX_PER_SECTOR = 12                 # active names per sector
MAX_CHANGES_PER_DAY = 10            # additions + removals per automatic rotation

# Hysteresis: a candidate enters only if it ranks in the top ENTER_RANK of its
# sector, or beats the weakest removable member of that sector by ENTER_MARGIN
# composite points. At a cap, an entrant needs a free slot or must beat the
# weakest removable member of its sector by ENTER_MARGIN (one in, one out).
ENTER_RANK = 10
ENTER_MARGIN = 5.0
# A member exits only after ranking worse than EXIT_RANK in its sector (or
# failing the liquidity filters) on EXIT_DAYS consecutive rotation runs.
# The count is stored in watchlist.weak_days and resets on a strong run.
EXIT_RANK = 15
EXIT_DAYS = 2
# No automatic exit (weak, toxic or shrink) before this many NYSE trading days
# since the stint's added_date.
MIN_STAY_TRADING_DAYS = 5
# The grace lock set by a manual rotate-in expires after LOCK_DAYS trading days
# since added_date. Locks set by the user (lock toggle) and manual entries
# (is_manual) do not expire.
LOCK_DAYS = 10
# Toxic exit (TOXIC_CONVICTION_DAYS consecutive SELL/STRONG_SELL recs). Off by
# default: bearish names are put candidates, not dead weight. When True, toxic
# names exit like before (overriding unusual-options protection), still
# subject to the minimum stay.
DROP_TOXIC = False
# Never rotated in, never offered as a rotate-out replacement: ETFs / index
# products in universe_stocks that are not single equities (they also fail
# the market-cap filter). The universe table itself is left untouched.
ROTATION_EXCLUDE = frozenset({"SPY", "QQQ", "XLE", "XLF", "HYG", "EWZ"})
# Scoring inputs (analyst grades, earnings dates) come from the analyst_ratings
# and earnings_calendar tables; a ticker's inputs are re-fetched from the API
# only when they are older than this many days (or missing).
ROTATION_INPUTS_MAX_AGE_DAYS = 3
# Unusual-options protection: the last end-of-session options snapshot of the
# last completed session has call volume >= UNUSUAL_OPTIONS_MULTIPLE x the
# average end-of-session call volume of the UNUSUAL_OPTIONS_LOOKBACK_SESSIONS
# sessions before it (at least UNUSUAL_OPTIONS_MIN_BASELINE of them).
UNUSUAL_OPTIONS_MULTIPLE = 3.0
UNUSUAL_OPTIONS_LOOKBACK_SESSIONS = 20
UNUSUAL_OPTIONS_MIN_BASELINE = 5

# Watchlist filters
MIN_MARKET_CAP = 5_000_000_000      # $5B
MIN_AVG_VOLUME = 2_000_000          # 2M shares/day
# Not a filter: scale of the options_liquidity sub-score (avg share volume of
# MIN_OPTIONS_VOLUME * 5000 scores 100).
MIN_OPTIONS_VOLUME = 1_000

# Scoring weights (must sum to 1.0)
WATCHLIST_WEIGHTS = {
    "catalyst_proximity": 0.25,
    "analyst_momentum": 0.20,
    "recommendation_conviction": 0.15,
    "options_liquidity": 0.10,
    "sector_momentum": 0.15,
    "volatility_profile": 0.05,
    "institutional_flow": 0.05,
    "price_vs_consensus_pt": 0.05,
}

# Watchlist toxic-removal: consecutive SELL/STRONG_SELL days to trigger removal
TOXIC_CONVICTION_DAYS = 3

# Firm tiers
TIER1_FIRMS = {
    "Goldman Sachs", "Morgan Stanley", "Bank of America", "JPMorgan",
    "Barclays", "Citigroup", "UBS", "Deutsche Bank", "Wells Fargo",
}
TIER2_FIRMS = {
    "Evercore", "Oppenheimer", "Stifel", "RBC Capital", "Cantor Fitzgerald",
    "Jefferies", "Piper Sandler", "Raymond James", "Wolfe Research",
    "Bernstein", "Cowen", "KeyBanc", "Truist", "BTIG", "Mizuho",
}
# Everything else is T3

# MarketData.app for the on-demand option menus (utils/marketdata_options.py): Options Lab, the strike
# recommender, Research's suggested contracts and the positions marks. Opt-in per call; off without
# MARKETDATA_TOKEN; every failure falls back to Yahoo for that call. Scheduled jobs use
# it for contract prices only (suggested contracts, position marks), never for anything that is scored.
# Account: Trader plan, 100,000 credits a day shared with the radar (radar/config.py MARKETDATA daily_cap
# 60,000), reset 09:30 ET. Live chain / quote = 1 credit per contract; mode=cached = 1 credit per request.
MARKETDATA_ONDEMAND: dict = {
    "base_url": "https://api.marketdata.app/v1",
    "timeout_s": 10,
    "cached_maxage_min": 5,        # a cached chain older than this is a miss (204, free)
    "memo_s": 60,                  # one ticker's chain is reused for this long (Options Lab + strikes = 1 read)
    # Daily allowance: the backend stops at min(this - used today, account Remaining - account_reserve) <= 0.
    # 60k (radar) + 30k (backend) leaves 10k of the 100k for the owner's own use of the token.
    "daily_allowance": 30_000,
    "account_reserve": 2_000,
    "live_min_left": 1_000,        # a live read (up to ~1,000 credits) only with at least this much left
    # Many tickers in one go: a cache miss goes to Yahoo. "engine_contracts" = the scheduled recommendations'
    # suggested contracts (1 credit a name, ~25 names twice a day); their conviction is still scored on Yahoo.
    "cached_only": ("watchlist_strikes", "engine_contracts"),
    # Live read on a cache miss: the mode's expiries (one request each), strikes whose |delta| is within
    # delta_band (both sides), at most strike_limit strikes per expiry; iv30 needs the at-the-money pair only.
    "delta_band": ".05-.95",
    "strike_limit": 60,
    "iv30_strike_limit": 4,
    # Freshness of the chain's newest `updated` stamp: during the regular session older than max_age_s is a
    # failure (Yahoo serves); older than delayed_after_s is shown as not current.
    "max_age_s": 600,
    "delayed_after_s": 300,
    "ip_block_s": 300,             # a 403 (token used from another address) blocks the account 5 minutes
    "max_in_flight": 4,            # concurrent backend requests (the account allows 50; the radar uses <= 4)
    "slot_wait_s": 20,
    # Positions: the mid of the exact contract when bid > 0, ask >= bid and (ask - bid) / mid <= this;
    # else MarketData's last trade, else Yahoo's last trade. A quote older than quote_max_age_s during the
    # session is not used.
    "quote_max_spread": 0.40,
    "quote_max_age_s": 900,
}
# The 16:45 ET P&L snapshot's option mark: "marketdata" (MarketData mid, the rules above; Yahoo when it cannot)
# or "yahoo" (Yahoo's last trade, the mark before 2026-12-04). Switching moves the P&L chart once.
PNL_SNAPSHOT_OPTION_MARK = "marketdata"

# ── News extras (store only, services/news_extras.py) ───────────────────────
# After the scheduled news phase's normal scan (06:30, 09:45, 16:45 ET; also a manual news phase run, never
# the hourly intraday scan), FMP stock news, press releases and SEC filings of each active watchlist ticker are
# stored in market_news with is_extra = true, for offline studies. No live reader sees them (db/news_sets.py).
# Needs FMP_API_KEY (empty: a silent no-op). Requests per ticker: 1 news + 1 press + one per filing form below,
# i.e. 4 x 60 tickers = 240 per run, ~720 a day, paced at requests_per_second (production shares the key).
NEWS_EXTRAS = {
    "enabled": True,
    "requests_per_second": 3.0,        # pacing; FMP allows ~300 a minute and the radar uses the same key
    "timeout_s": 10,
    # Newest items considered per ticker per run (FMP returns newest first); older ones in the reply are
    # dropped. News is the voluminous one (large caps: dozens a day).
    "news_per_ticker": 50,
    "press_per_ticker": 20,
    "filings_per_ticker": 20,          # per form request
    # Press releases: the title is the headline; the first this-many characters of the text (whitespace
    # collapsed) are the summary.
    "press_excerpt_chars": 1500,
    # SEC forms requested (one request each) and kept. 8-K: US issuers' material events; 6-K: the same for
    # foreign private issuers (ASML, TSM, NVO, ARM, NU in the universe file no 8-K). Amendments are kept.
    "filing_requests": ("8-K", "6-K"),
    "filing_forms": ("8-K", "8-K/A", "6-K", "6-K/A"),
}
