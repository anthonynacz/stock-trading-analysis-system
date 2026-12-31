from datetime import date, datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


# ── Users (multi-tenancy root) ──────────────────────────────────────────────

class User(Base):
    """Tenant root. Mirror of an external auth provider's user identity.

    `provider` + `provider_user_id` are the source-of-truth identifier; `email`
    is mirrored from the provider for human-readable display and for linking
    pre-provider rows (the legacy admin user) to a real auth identity later.

    The retrofit creates a single LEGACY_USER row and backfills every owned
    row to point at it; once frontend auth integration ships, real users
    upsert here on first JWT validation.
    """

    __tablename__ = "users"
    __table_args__ = (
        Index("ix_users_provider_sub", "provider", "provider_user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    provider: Mapped[Optional[str]] = mapped_column(String(50))  # supabase, clerk, auth0, legacy, dev
    provider_user_id: Mapped[Optional[str]] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="USER")  # USER, ADMIN
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


# ── Subscriptions / entitlements / credits ──────────────────────────────────

class Subscription(Base):
    """One row per user representing their current paid (or free) tier.

    Stripe / Paddle webhooks update this row in place — `external_provider` +
    `external_subscription_id` are the link back to the billing system. A
    user with no subscription is implicitly on the FREE tier; the entitlements
    service treats absence as FREE.
    """

    __tablename__ = "subscriptions"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_subscription_user"),
        Index("ix_subscription_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    tier: Mapped[str] = mapped_column(String(20), nullable=False, default="FREE")
    # ACTIVE | TRIAL | PAST_DUE | CANCELED | EXPIRED
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="ACTIVE")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    current_period_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    current_period_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    canceled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    external_provider: Mapped[Optional[str]] = mapped_column(String(20))  # stripe, paddle, manual
    external_subscription_id: Mapped[Optional[str]] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CreditBalance(Base):
    """Per-(user, feature) credit ledger summary.

    `balance` is the live remaining count. `last_grant_at` tracks when the
    monthly subscription quota was last applied so the entitlements service
    can lazily refresh on consume rather than via a cron job.
    """

    __tablename__ = "credit_balances"
    __table_args__ = (
        UniqueConstraint("user_id", "feature", name="uq_credit_user_feature"),
        Index("ix_credit_balance_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    feature: Mapped[str] = mapped_column(String(40), nullable=False)
    balance: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_grant_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CreditLedger(Base):
    """Append-only audit log of every credit grant / consumption / expiry.

    Every change to CreditBalance.balance is paired with one row here so we
    can answer "where did my credits go?" and reconcile against Stripe for
    purchased packs. balance_after is the post-change balance for at-a-glance
    inspection without re-summing the ledger.
    """

    __tablename__ = "credit_ledger"
    __table_args__ = (
        Index("ix_credit_ledger_user_feature", "user_id", "feature"),
        Index("ix_credit_ledger_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    feature: Mapped[str] = mapped_column(String(40), nullable=False)
    delta: Mapped[int] = mapped_column(Integer, nullable=False)  # signed
    balance_after: Mapped[int] = mapped_column(Integer, nullable=False)
    # monthly_grant | feature_use | credit_pack | tier_change | manual_adjust | expiry
    reason: Mapped[str] = mapped_column(String(40), nullable=False)
    ref_id: Mapped[Optional[str]] = mapped_column(String(255))  # stripe event id, etc.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Alert log (dedup ledger for the alerts worker) ──────────────────────────

class AlertLog(Base):
    """Append-only log of alerts fired per user.

    The `key` column is a deterministic dedup key composed by the alerts
    worker — e.g. `rec_change:NVDA:2026-05-07:HOLD->BUY`. Re-runs of the
    scanner check this table before re-firing a duplicate.
    """

    __tablename__ = "alert_log"
    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_alert_log_user_key"),
        Index("ix_alert_log_user_fired", "user_id", "fired_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    alert_type: Mapped[str] = mapped_column(String(40), nullable=False)
    ticker: Mapped[Optional[str]] = mapped_column(String(10))
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    payload: Mapped[Optional[dict]] = mapped_column(JSON)
    fired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    delivered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    delivery_channel: Mapped[Optional[str]] = mapped_column(String(20))


# ── Pipeline run log (scheduler observability) ─────────────────────────────

class PortfolioPnlSnapshot(Base):
    """Per-user daily snapshot of portfolio P&L.

    Written nightly post-market-close by services/pnl.py::run_pnl_snapshot.
    Powers /api/positions/pnl-history and the day/month rollup on the
    Positions page. `unrealized_pnl` is the SUM across OPEN positions at
    snapshot time. `realized_pnl_today` is the SUM across positions CLOSED
    that day (closed_at::date == snapshot_date). Cumulative variant aids
    "lifetime realized" totals without re-summing the whole table.
    """

    __tablename__ = "portfolio_pnl_snapshot"
    __table_args__ = (
        UniqueConstraint("user_id", "snapshot_date", name="uq_pnl_snapshot_user_date"),
        Index("ix_pnl_snapshot_user_date", "user_id", "snapshot_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False)
    unrealized_pnl: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0"))
    realized_pnl_today: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0"))
    realized_pnl_cumulative: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=Decimal("0"))
    open_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    closed_count_today: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PipelineRunLog(Base):
    """Append-only log of pipeline phase + worker invocations.

    Rows are written by the scheduler wrapper around each phase / worker
    invocation. Global phases (discovery, watchlist, ratings, ...) write a
    single row with user_id NULL. Per-user workers (digest_dispatch,
    alerts_scan) write one global summary row plus one row per user that
    received meaningful work (digest sent, alerts fired).

    Powers the /schedule frontend page. Pruning policy is TBD — for now the
    table grows unbounded; expect a retention sweep job once volume
    justifies it.
    """

    __tablename__ = "pipeline_run_log"
    __table_args__ = (
        Index("ix_pipeline_run_log_started", "started_at"),
        Index("ix_pipeline_run_log_user_started", "user_id", "started_at"),
        Index("ix_pipeline_run_log_phase_started", "phase", "started_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    phase: Mapped[str] = mapped_column(String(50), nullable=False)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # RUNNING / SUCCESS / FAILED
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer)
    error_message: Mapped[Optional[str]] = mapped_column(Text)
    # `meta` not `metadata` — the latter is reserved by SQLAlchemy's Base.
    meta: Mapped[Optional[dict]] = mapped_column(JSON)


# ── User preferences (personalization) ─────────────────────────────────────

class UserPreferences(Base):
    """Per-user personalization config — single row per user.

    Each JSON column is a structured blob the preferences service validates
    and merges. Storing as JSON (not normalized child tables) is a deliberate
    trade — these are read together, written together, and the schema
    evolves quickly as we add personalization features. Validation lives in
    `services/preferences.py`, not at the DB layer.
    """

    __tablename__ = "user_preferences"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_user_pref_user"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    # conservative | moderate | aggressive — drives strike recommender + risk-leaning weights
    risk_profile: Mapped[str] = mapped_column(String(20), nullable=False, default="moderate")
    # signal_group → multiplier in [0.0, 2.0]; 1.0 = neutral, 0 = mute, 2 = double
    signal_group_weights: Mapped[Optional[dict]] = mapped_column(JSON)
    # sector_name → multiplier in [0.0, 2.0]; same semantics, applied at view-time
    industry_weights: Mapped[Optional[dict]] = mapped_column(JSON)
    # list of tickers the user wants injected into the shared pipeline (capped by tier)
    custom_universe: Mapped[Optional[list]] = mapped_column(JSON)
    # structured alert toggles + thresholds (rec_change, conviction_breach, earnings, ...)
    alerts_config: Mapped[Optional[dict]] = mapped_column(JSON)
    # AM digest: enabled, send_time_utc, included sections
    digest_config: Mapped[Optional[dict]] = mapped_column(JSON)
    # the owner's own limits (services/scoreboard.DEFAULT_RULES); added by f7c1d9e4a230
    money_rules: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ── Saved chart configs (per user) ──────────────────────────────────────────

class ChartConfig(Base):
    __tablename__ = "chart_configs"
    __table_args__ = (
        UniqueConstraint("user_id", "name", name="uq_chart_user_name"),
        Index("ix_chart_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    dataset: Mapped[str] = mapped_column(String(50), nullable=False)
    spec: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Sectors ──────────────────────────────────────────────────────────────────

class Sector(Base):
    __tablename__ = "sectors"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    max_stocks: Mapped[int] = mapped_column(Integer, default=6)

    watchlist_items: Mapped[list["Watchlist"]] = relationship(back_populates="sector")
    universe_stocks: Mapped[list["UniverseStock"]] = relationship(back_populates="sector")


# ── Universe stocks ─────────────────────────────────────────────────────────

class UniverseStock(Base):
    __tablename__ = "universe_stocks"
    __table_args__ = (
        UniqueConstraint("ticker", name="uq_universe_ticker"),
        Index("ix_universe_sector", "sector_id"),
        Index("ix_universe_active", "is_active"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255))
    sector_id: Mapped[int] = mapped_column(ForeignKey("sectors.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False)  # SEED, DISCOVERED, MANUAL
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    sector: Mapped["Sector"] = relationship(back_populates="universe_stocks")


# ── Discovery candidates ───────────────────────────────────────────────────

class DiscoveryCandidate(Base):
    __tablename__ = "discovery_candidates"
    __table_args__ = (
        Index("ix_discovery_status", "status"),
        Index("ix_discovery_discovered", "discovered_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255))
    suggested_sector: Mapped[Optional[str]] = mapped_column(String(100))
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    source: Mapped[str] = mapped_column(String(20), nullable=False)  # MOST_ACTIVE, GAINER, LOSER, NEWS_TRENDING
    score: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    market_cap: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 2))
    avg_volume: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 2))
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    change_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4))
    rationale: Mapped[Optional[str]] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="PENDING")  # PENDING, APPROVED, DISMISSED
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


# ── Watchlist ────────────────────────────────────────────────────────────────

class Watchlist(Base):
    __tablename__ = "watchlist"
    __table_args__ = (
        UniqueConstraint("ticker", "added_date", name="uq_watchlist_ticker_date"),
        Index("ix_watchlist_active", "is_active"),
        Index("ix_watchlist_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255))
    sector_id: Mapped[Optional[int]] = mapped_column(ForeignKey("sectors.id"))
    # user_id nullable during retrofit; backfilled to legacy user by init_db.
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    added_date: Mapped[date] = mapped_column(Date, default=date.today)
    removed_date: Mapped[Optional[date]] = mapped_column(Date)
    entry_reason: Mapped[Optional[str]] = mapped_column(Text)
    exit_reason: Mapped[Optional[str]] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_manual: Mapped[bool] = mapped_column(Boolean, default=False)
    is_locked: Mapped[bool] = mapped_column(Boolean, default=False)
    # Consecutive automatic rotation runs on which this member ranked worse
    # than config.EXIT_RANK in its sector (or failed the filters); reset to 0
    # on a strong run. The member exits at config.EXIT_DAYS.
    weak_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    sector: Mapped[Optional["Sector"]] = relationship(back_populates="watchlist_items")


# ── Watchlist daily snapshot ─────────────────────────────────────────────────

class WatchlistDailySnapshot(Base):
    __tablename__ = "watchlist_daily_snapshot"
    __table_args__ = (
        UniqueConstraint("snapshot_date", "ticker", name="uq_snapshot_date_ticker"),
        Index("ix_snapshot_date", "snapshot_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_date: Mapped[date] = mapped_column(Date, default=date.today)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)  # EXISTING, NEW_ENTRANT, REMOVED
    sector: Mapped[Optional[str]] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Analyst ratings ──────────────────────────────────────────────────────────

class AnalystRating(Base):
    __tablename__ = "analyst_ratings"
    __table_args__ = (
        Index("ix_rating_ticker_date", "ticker", "published_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    analyst_firm: Mapped[str] = mapped_column(String(255), nullable=False)
    analyst_name: Mapped[Optional[str]] = mapped_column(String(255))
    rating_type: Mapped[str] = mapped_column(String(50), nullable=False)  # TIER_CHANGE, PT_CHANGE, INITIATION, REITERATION
    previous_rating: Mapped[Optional[str]] = mapped_column(String(50))
    new_rating: Mapped[Optional[str]] = mapped_column(String(50))
    previous_pt: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    new_pt: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    firm_tier: Mapped[Optional[int]] = mapped_column(Integer)  # 1, 2, 3
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    impact_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    source_url: Mapped[Optional[str]] = mapped_column(Text)
    # fmp, finnhub (scored) or yahoo (shown only); NULL before 2026-12-25 = a scored feed
    source: Mapped[Optional[str]] = mapped_column(String(10))


# ── Earnings calendar ────────────────────────────────────────────────────────

class EarningsCalendar(Base):
    __tablename__ = "earnings_calendar"
    __table_args__ = (
        UniqueConstraint("ticker", "earnings_date", name="uq_earnings_ticker_date"),
        Index("ix_earnings_date", "earnings_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    earnings_date: Mapped[date] = mapped_column(Date, nullable=False)
    earnings_time: Mapped[Optional[str]] = mapped_column(String(50))  # BMO, AMC, or EPS estimate
    fiscal_quarter: Mapped[Optional[str]] = mapped_column(String(50))  # Quarter or revenue estimate
    consensus_eps: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4))
    actual_eps: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4))
    consensus_revenue: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2))
    actual_revenue: Mapped[Optional[Decimal]] = mapped_column(Numeric(15, 2))
    surprise_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4))
    catalyst_window_start: Mapped[Optional[date]] = mapped_column(Date)
    catalyst_window_end: Mapped[Optional[date]] = mapped_column(Date)


# ── Market news ──────────────────────────────────────────────────────────────

class MarketNews(Base):
    __tablename__ = "market_news"
    __table_args__ = (
        Index("ix_news_ticker", "ticker"),
        Index("ix_news_published", "published_at"),
        Index("ix_news_content_hash", "content_hash"),
        # Extras by kind and date for the studies; its leading column also serves the legacy filter.
        Index("ix_news_extra_kind_published", "is_extra", "kind", "published_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[Optional[str]] = mapped_column(String(10))
    headline: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[Optional[str]] = mapped_column(Text)
    source: Mapped[Optional[str]] = mapped_column(String(100))
    category: Mapped[Optional[str]] = mapped_column(String(50))  # EARNINGS, ANALYST, MACRO, SECTOR, INSIDER, PRODUCT
    sentiment_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 3))
    impact_level: Mapped[Optional[str]] = mapped_column(String(20))  # HIGH, MEDIUM, LOW
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    source_url: Mapped[Optional[str]] = mapped_column(Text)
    # SHA-256 of normalized (headline + summary). Used as a sentiment cache key:
    # before calling FinBERT in scan_news(), we look up any existing row with
    # the same hash and reuse its sentiment_score. Catches wire-story reprints
    # and verbatim aggregations that defeat source_url dedup.
    content_hash: Mapped[Optional[str]] = mapped_column(String(64))
    # Where the row came from (migration f2b8c4d6a913). provider: finnhub / fmp / newsapi; NULL = stored
    # before the column existed and not knowable. kind: news / press_release / filing. is_extra: stored by
    # the store-only extras step (services/news_extras.py) for offline studies. Every live reader and the
    # two studies see only is_extra = false, through db.news_sets.legacy_news().
    provider: Mapped[Optional[str]] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="news", server_default="news")
    is_extra: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())

    ticker_relevances: Mapped[list["NewsTickerRelevance"]] = relationship(
        back_populates="news", cascade="all, delete-orphan"
    )


class NewsTickerRelevance(Base):
    """Junction table linking news articles to tickers with relevance scores."""

    __tablename__ = "news_ticker_relevance"
    __table_args__ = (
        UniqueConstraint("news_id", "ticker", name="uq_news_ticker_rel"),
        Index("ix_ntr_ticker", "ticker"),
        Index("ix_ntr_news_id", "news_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    news_id: Mapped[int] = mapped_column(
        ForeignKey("market_news.id", ondelete="CASCADE"), nullable=False
    )
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    relevance_score: Mapped[Decimal] = mapped_column(Numeric(3, 2), nullable=False)
    relevance_source: Mapped[str] = mapped_column(String(20), nullable=False)

    news: Mapped["MarketNews"] = relationship(back_populates="ticker_relevances")


# ── Options snapshots ────────────────────────────────────────────────────────

class OptionsSnapshot(Base):
    __tablename__ = "options_snapshots"
    __table_args__ = (
        Index("ix_options_ticker_time", "ticker", "snapshot_time"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    snapshot_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    stock_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    atm_iv: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 4))
    iv_rank: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    iv_percentile: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    put_call_ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 3))
    total_call_volume: Mapped[Optional[int]] = mapped_column(Integer)
    total_put_volume: Mapped[Optional[int]] = mapped_column(Integer)
    avg_call_volume: Mapped[Optional[int]] = mapped_column(Integer)
    total_call_oi: Mapped[Optional[int]] = mapped_column(Integer)
    total_put_oi: Mapped[Optional[int]] = mapped_column(Integer)
    unusual_activity: Mapped[bool] = mapped_column(Boolean, default=False)
    unusual_activity_detail: Mapped[Optional[str]] = mapped_column(Text)
    # Share of the volume above from contracts traded that day; low = the previous session's. NULL = not known.
    volume_today_share: Mapped[Optional[Decimal]] = mapped_column(Numeric(4, 3))
    # IV cost score (utils/iv_score.py) from the latest clean iv_daily reading. Added by c9e4b2a7d315.
    iv_score: Mapped[Optional[dict]] = mapped_column(JSON)


class IvDaily(Base):
    """One clean IV reading per ticker per trading day (utils/iv_measure.py, services/iv_collector.py).

    IV30 is the constant-maturity 30-day ATM IV from two-sided quotes, captured
    in-session; it is the history behind IV rank, percentile and the IV cost
    score. Fractions (0.32 = 32%).
    """

    __tablename__ = "iv_daily"

    ticker: Mapped[str] = mapped_column(String(16), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    iv30: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 4))
    iv_front: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 4))
    front_dte: Mapped[Optional[int]] = mapped_column(Integer)
    hv20: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 4))
    hv60: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 4))
    spot: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 4))
    # yahoo = the 15:00 ET live capture; eodhd = the backfill from end-of-day chains (services/iv_backfill.py)
    source: Mapped[str] = mapped_column(String(8), nullable=False, server_default="yahoo")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Recommendations ──────────────────────────────────────────────────────────

class Recommendation(Base):
    __tablename__ = "recommendations"
    __table_args__ = (
        UniqueConstraint("recommendation_date", "ticker", name="uq_rec_date_ticker"),
        Index("ix_rec_date_conviction", "recommendation_date", "conviction_score"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    recommendation_date: Mapped[date] = mapped_column(Date, default=date.today)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)  # STRONG_BUY, BUY, HOLD, SELL, STRONG_SELL
    conviction_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    signal_count: Mapped[Optional[int]] = mapped_column(Integer)
    signals: Mapped[Optional[dict]] = mapped_column(JSON)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    catalyst_type: Mapped[Optional[str]] = mapped_column(String(50))
    entry_strategy: Mapped[Optional[str]] = mapped_column(Text)  # PRE_POSITION, REACTIVE, WAIT
    exit_rules: Mapped[Optional[str]] = mapped_column(Text)
    risk_level: Mapped[Optional[str]] = mapped_column(String(20))  # LOW, MEDIUM, HIGH
    current_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    target_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    stop_loss_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))

    # Revision tracking — preserves the prior values on overwrite so the UI can
    # render a "revised" badge with hover diff. Single row per (date, ticker)
    # invariant is preserved; only the most recent prior is retained.
    prior_action: Mapped[Optional[str]] = mapped_column(String(20))
    prior_conviction_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    revised_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    revision_reason: Mapped[Optional[str]] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    suggested_options: Mapped[list["SuggestedOption"]] = relationship(back_populates="recommendation")


# ── Suggested options ────────────────────────────────────────────────────────

class SuggestedOption(Base):
    __tablename__ = "suggested_options"

    id: Mapped[int] = mapped_column(primary_key=True)
    recommendation_id: Mapped[int] = mapped_column(ForeignKey("recommendations.id"), nullable=False)
    contract_type: Mapped[str] = mapped_column(String(4), nullable=False)  # CALL, PUT
    strike: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    expiry: Mapped[date] = mapped_column(Date, nullable=False)
    premium_estimate: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    delta_estimate: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 3))
    strategy: Mapped[Optional[str]] = mapped_column(String(50))  # NAKED_CALL, CALL_DEBIT_SPREAD, etc.
    strategy_rationale: Mapped[Optional[str]] = mapped_column(Text)
    days_to_expiry: Mapped[Optional[int]] = mapped_column(Integer)
    breakeven_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    # The quote behind premium_estimate (added by b6d1f3a8c524): price_basis "mid" (two-sided quote) or "last"
    # (last trade only), quote_at its time, earnings_date the next report when it falls before the expiry.
    # All null on rows written before.
    bid: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    ask: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    price_basis: Mapped[Optional[str]] = mapped_column(String(10))
    quote_source: Mapped[Optional[str]] = mapped_column(String(20))
    quote_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    earnings_date: Mapped[Optional[date]] = mapped_column(Date)

    recommendation: Mapped["Recommendation"] = relationship(back_populates="suggested_options")


# ── Recommendation outcomes (forward-return scoring) ────────────────────────

class RecommendationOutcome(Base):
    """One row per recommendation — spot forward returns at T+1/5/20 trading
    days, filled by the nightly outcome_scoring worker as each horizon
    matures. `hit_*` is direction-adjusted (BUY family wants return > 0,
    SELL family < 0; HOLD rows keep returns but hit stays NULL). Action /
    conviction are denormalized from the rec at scoring time so aggregation
    doesn't depend on later revisions."""

    __tablename__ = "recommendation_outcomes"
    __table_args__ = (
        UniqueConstraint("recommendation_id", name="uq_outcome_rec"),
        Index("ix_outcome_date", "recommendation_date"),
        Index("ix_outcome_ticker", "ticker"),
        Index("ix_outcome_matured", "matured"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    recommendation_id: Mapped[int] = mapped_column(ForeignKey("recommendations.id"), nullable=False)
    recommendation_date: Mapped[date] = mapped_column(Date, nullable=False)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    conviction_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    entry_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))

    price_t1: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    return_t1_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 2))
    hit_t1: Mapped[Optional[bool]] = mapped_column(Boolean)
    price_t5: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    return_t5_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 2))
    hit_t5: Mapped[Optional[bool]] = mapped_column(Boolean)
    price_t20: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    return_t20_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 2))
    hit_t20: Mapped[Optional[bool]] = mapped_column(Boolean)

    # True once t20 is filled (or the rec aged out without data) — the
    # nightly worker's cheap "nothing left to do" filter.
    matured: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), onupdate=func.now())


# ── Strike snapshots ─────────────────────────────────────────────────────────

class StrikeSnapshot(Base):
    __tablename__ = "strike_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    current_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    budget: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    results: Mapped[Optional[dict]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("snapshot_date", "ticker", name="uq_strike_snap_date_ticker"),
        Index("ix_strike_snap_date", "snapshot_date"),
        Index("ix_strike_snap_user", "user_id"),
    )


# ── Research results ────────────────────────────────────────────────────────

class ResearchResult(Base):
    __tablename__ = "research_results"
    __table_args__ = (
        Index("ix_research_ticker", "ticker"),
        Index("ix_research_analyzed", "analyzed_at"),
        Index("ix_research_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255))
    analyzed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    action: Mapped[str] = mapped_column(String(20), nullable=False)
    conviction_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    signal_count: Mapped[Optional[int]] = mapped_column(Integer)
    signals: Mapped[Optional[dict]] = mapped_column(JSON)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    catalyst_type: Mapped[Optional[str]] = mapped_column(String(50))
    entry_strategy: Mapped[Optional[str]] = mapped_column(Text)
    exit_rules: Mapped[Optional[str]] = mapped_column(Text)
    risk_level: Mapped[Optional[str]] = mapped_column(String(20))
    current_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    target_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    stop_loss_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    options_data: Mapped[Optional[dict]] = mapped_column(JSON)
    suggested_options: Mapped[Optional[list]] = mapped_column(JSON)

    # Deep-news enrichment (Tier 1) — clustered headlines, sentiment timeline,
    # source-quality breakdown, LLM-synthesized narrative summary.
    news_summary: Mapped[Optional[str]] = mapped_column(Text)
    news_clusters: Mapped[Optional[dict]] = mapped_column(JSON)
    sentiment_timeline: Mapped[Optional[list]] = mapped_column(JSON)
    top_headlines: Mapped[Optional[list]] = mapped_column(JSON)

    # Bull / bear / watch synthesis (Tier 3) — LLM-generated thesis trio.
    bull_case: Mapped[Optional[str]] = mapped_column(Text)
    bear_case: Mapped[Optional[str]] = mapped_column(Text)
    watch_text: Mapped[Optional[str]] = mapped_column(Text)

    # Enrichment status: PENDING / COMPLETE / PARTIAL / FAILED. PARTIAL means
    # news clustering succeeded but the LLM calls were skipped (no API key) or
    # failed for one of the two prompts.
    enrichment_status: Mapped[Optional[str]] = mapped_column(String(20))
    enrichment_error: Mapped[Optional[str]] = mapped_column(Text)
    # Quote source of the suggested contracts' chain (utils/marketdata_options.py tag); added by a5c3e8d1f247.
    quote_source: Mapped[Optional[dict]] = mapped_column(JSON)


# ── Deep options analyses (expert-level single-ticker options report) ──────


class DeepOptionsAnalysis(Base):
    __tablename__ = "deep_options_analyses"
    __table_args__ = (
        Index("ix_deep_opt_ticker", "ticker"),
        Index("ix_deep_opt_analyzed", "analyzed_at"),
        Index("ix_deep_opt_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255))
    analyzed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # Headline
    stock_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    iv_rank: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    iv_percentile: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    directional_bias: Mapped[Optional[str]] = mapped_column(String(20))  # BULLISH, BEARISH, NEUTRAL
    conviction_score: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    verdict: Mapped[Optional[str]] = mapped_column(String(50))  # BUY_CALL, SELL_CALL, BUY_PUT, SELL_PUT, etc.

    # Structured analysis blobs
    greeks_detail: Mapped[Optional[dict]] = mapped_column(JSON)  # per-expiry ATM greek table
    vol_structure: Mapped[Optional[dict]] = mapped_column(JSON)  # term structure, skew, expected move
    positioning: Mapped[Optional[dict]] = mapped_column(JSON)  # max pain, GEX, pin risk, P/C OI by exp
    liquidity: Mapped[Optional[dict]] = mapped_column(JSON)  # spread distribution, thin OI flags
    strategy: Mapped[Optional[dict]] = mapped_column(JSON)  # recommended strategy with legs
    hidden_risks: Mapped[Optional[list]] = mapped_column(JSON)  # list of risk dicts w/ severity
    iv_score: Mapped[Optional[dict]] = mapped_column(JSON)  # utils/iv_score.py; added by c9e4b2a7d315
    rationale: Mapped[Optional[str]] = mapped_column(Text)
    # Where the chain's quotes came from (utils/marketdata_options.py tag: source, delayed, quote_age_s, as_of,
    # fallback_reason); added by a5c3e8d1f247. Null on older rows and without a MarketData token's tag.
    quote_source: Mapped[Optional[dict]] = mapped_column(JSON)


# ── Positions (user portfolio tracking) ────────────────────────────────────

class Position(Base):
    __tablename__ = "positions"
    __table_args__ = (
        Index("ix_position_ticker", "ticker"),
        Index("ix_position_status", "status"),
        Index("ix_position_opened", "opened_at"),
        Index("ix_position_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255))
    position_type: Mapped[str] = mapped_column(String(10), nullable=False)  # CALL, PUT, STOCK
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    entry_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    current_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    strike_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    premium_paid: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    expiry: Mapped[Optional[date]] = mapped_column(Date)
    stop_loss: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    target_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    status: Mapped[str] = mapped_column(String(10), default="OPEN")  # OPEN, CLOSED
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    close_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    realized_pnl: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2))
    notes: Mapped[Optional[str]] = mapped_column(Text)
    # Hard link to the recommendation that prompted this position (set when
    # opened via "Open Position" on a rec) — enables realized-P&L attribution.
    # The display join in GET /positions/{id} stays ticker+date based.
    recommendation_id: Mapped[Optional[int]] = mapped_column(ForeignKey("recommendations.id"))
    # How current_price of an option position was marked (added by a5c3e8d1f247, services/pnl.py):
    # price_source marketdata | yahoo | manual, price_basis mid | last, price_as_of the quote's time (MarketData)
    # or the refresh time (Yahoo). Null for stock positions and rows never refreshed since.
    price_source: Mapped[Optional[str]] = mapped_column(String(20))
    price_basis: Mapped[Optional[str]] = mapped_column(String(10))
    price_as_of: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    # Highest option price seen by the exit watch since it started following the position (services/exit_watch.py,
    # added by b6d1f3a8c524). Null until the first check; the price paid is the floor.
    peak_price: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 2))
    peak_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


# ── Multi-bagger scanner (positional, 3-12mo horizon) ──────────────────────

class MultibaggerUniverse(Base):
    __tablename__ = "multibagger_universe"
    __table_args__ = (
        UniqueConstraint("ticker", name="uq_mbu_ticker"),
        Index("ix_mbu_active", "is_active"),
        Index("ix_mbu_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255))
    theme: Mapped[Optional[str]] = mapped_column(String(80))  # e.g. AI_MEMORY, ROBOTICS, NUCLEAR, GLP1
    source: Mapped[str] = mapped_column(String(20), default="SEED")  # SEED, MANUAL
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MultibaggerSnapshot(Base):
    """One row per (run_date, ticker) — weekly positional signal snapshot."""

    __tablename__ = "multibagger_snapshot"
    __table_args__ = (
        UniqueConstraint("run_date", "ticker", name="uq_mbs_date_ticker"),
        Index("ix_mbs_run_date", "run_date"),
        Index("ix_mbs_tier", "tier"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    ticker: Mapped[str] = mapped_column(String(10), nullable=False)
    company_name: Mapped[Optional[str]] = mapped_column(String(255))
    theme: Mapped[Optional[str]] = mapped_column(String(80))

    # Composite + classification
    composite_score: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    tier: Mapped[str] = mapped_column(String(12), nullable=False)  # HOT, WATCH, MONITOR, IGNORE
    signals_fired: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Raw observations (nullable — some data sources may be unavailable)
    price: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 4))
    market_cap: Mapped[Optional[Decimal]] = mapped_column(Numeric(20, 2))
    stock_age_months: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 1))
    return_12m: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4))  # decimal (e.g. 3.5 = +350%)
    return_6m: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4))
    momentum_percentile: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    # Ratios intentionally wide — small-denominator inputs can produce very
    # large quotients (e.g. a company going from $1M to $500M revenue = 500x).
    rev_growth_latest: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 4))  # YoY latest Q
    rev_growth_prior: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 4))  # YoY prior Q
    rev_accel_pp: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 4))  # stored as decimal (pp/100)
    gross_margin_latest: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4))
    gross_margin_prior: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4))
    margin_delta_pp: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4))
    avg_pt: Mapped[Optional[Decimal]] = mapped_column(Numeric(14, 4))
    pt_chase_ratio: Mapped[Optional[Decimal]] = mapped_column(Numeric(10, 4))  # price / avg_pt
    revisions_90d: Mapped[Optional[int]] = mapped_column(Integer)

    # Per-signal details (JSON: [{signal, points, detail}, ...])
    signals: Mapped[Optional[list]] = mapped_column(JSON)
    rationale: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Industry recommendations (sector-level BUY/HOLD/SELL) ──────────────────

class IndustryRecommendation(Base):
    """One row per (rec_date, industry) — industry-level signal stack.

    The industry is the unit, not a ticker. Signals are industry-native
    (breadth, cap-weighted conviction, sector ETF technicals, aggregated
    news sentiment, geopolitical impact, catalyst density) — not just an
    average of ticker convictions.
    """

    __tablename__ = "industry_recommendations"
    __table_args__ = (
        UniqueConstraint("rec_date", "industry", name="uq_ind_rec_date_industry"),
        Index("ix_ind_rec_date", "rec_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    rec_date: Mapped[date] = mapped_column(Date, nullable=False, default=date.today)
    industry: Mapped[str] = mapped_column(String(100), nullable=False)

    # Classification
    action: Mapped[str] = mapped_column(String(20), nullable=False)  # BUY, HOLD, SELL, STRONG_BUY, STRONG_SELL
    conviction_score: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False)
    signal_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # Raw observations
    member_count: Mapped[Optional[int]] = mapped_column(Integer)
    bullish_count: Mapped[Optional[int]] = mapped_column(Integer)  # conviction >= 30
    bearish_count: Mapped[Optional[int]] = mapped_column(Integer)  # conviction <= -16
    breadth_positive_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    breadth_above_50d_pct: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    cap_weighted_conviction: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2))
    etf_symbol: Mapped[Optional[str]] = mapped_column(String(10))
    etf_rsi_14: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 2))
    etf_momentum_20d: Mapped[Optional[Decimal]] = mapped_column(Numeric(8, 4))
    avg_news_sentiment: Mapped[Optional[Decimal]] = mapped_column(Numeric(5, 4))
    news_article_count: Mapped[Optional[int]] = mapped_column(Integer)
    geopolitical_points: Mapped[Optional[Decimal]] = mapped_column(Numeric(6, 2))
    active_catalyst_count: Mapped[Optional[int]] = mapped_column(Integer)

    # Representative tickers (top 3 by market cap or conviction magnitude)
    representative_tickers: Mapped[Optional[list]] = mapped_column(JSON)

    # Per-signal details: [{signal, points, detail}, ...]
    signals: Mapped[Optional[list]] = mapped_column(JSON)
    rationale: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ── Momentum Radar (5-minute racing-stocks scanner) ─────────────────────────
#
# Written by the `radar` worker container (radar/worker.py -> radar/tick.py)
# through radar/store.py, the only module that talks to these tables. Shared
# data, no user_id: every user sees the same radar. The JSON documents keep
# the GitHub version's shapes (backend/radar/docs/github-spec.md section 6)
# because the API and the page read them as is. The hot tables
# (member_ticks, events, scan_log) are archived and trimmed by
# radar/housekeeping.py. Migration: alembic/versions/d6e2a4c8b1f9_radar_tables.py.
# Keep the two in step (tests/radar/test_store.py checks it): every unique key
# is a named UniqueConstraint (the migration declares it inside CREATE TABLE
# under the same name) and every DB default in the migration is a
# server_default here, so autogenerate reports no radar changes.

# BIGSERIAL on Postgres. SQLite only auto-increments an INTEGER PRIMARY KEY,
# and the store tests run on SQLite, hence the variant.
_RADAR_BIGINT_PK = BigInteger().with_variant(Integer, "sqlite")


class RadarSnapshot(Base):
    """Singleton (id = 1): the latest published state.json document.

    GET /api/radar serves `state` as is, so it stays one JSON document rather
    than normalized rows. Every tick overwrites it.
    """

    __tablename__ = "radar_snapshot"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_radar_snapshot_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    state: Mapped[Optional[dict]] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MarketdataBudget(Base):
    """The backend's MarketData.app budget (utils/marketdata_options.py), one row per consumer key ("backend").

    `state` holds today's credits by consumer, the last X-Api-Ratelimit-* header values, the stops (off until the
    09:30 ET reset after 401 / 402 / a credits 429, blocked for 5 minutes after a 403) and the last fallback.
    Written only by the backend while MARKETDATA_TOKEN is set; the radar keeps its own in radar_runtime.option_feed.
    """

    __tablename__ = "marketdata_budget"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    state: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class RadarRuntime(Base):
    """Singleton (id = 1): the engine's carry-over between ticks.

    `engine` is the engine.json document (schema, session, engine, source_health,
    dynamic_adds, pack_gaps, ops, loop). `source_health_live` is written by the
    Fetcher's on_health during a tick, so the circuit breaker still advances
    when the worker kills a hung tick; a committed tick clears it.
    `alert_cursor` is the last radar event id dispatched to alerts.
    `scan_request` is the latest "Scan now" request from the radar page
    (POST /api/radar/scan writes it pending, the worker runs it and records
    the outcome). `settings` holds the scan sensitivity levels set from the
    radar page (PUT /api/radar/settings). `option_feed` is the MarketData
    option-chain budget and counters (radar/marketdata.py). `fast_quotes` is the
    fast stock-price overlay between scans (radar/live.py).
    """

    __tablename__ = "radar_runtime"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_radar_runtime_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    engine: Mapped[Optional[dict]] = mapped_column(JSON)
    source_health_live: Mapped[Optional[dict]] = mapped_column(JSON)
    alert_cursor: Mapped[Optional[str]] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Added by migration f3a9c2d7e510 (ALTER TABLE ... ADD COLUMN), hence after updated_at.
    scan_request: Mapped[Optional[dict]] = mapped_column(JSON)
    # Added by migration a8d4e6f2c913: the scan sensitivity levels (radar.config.SENSITIVITY).
    settings: Mapped[Optional[dict]] = mapped_column(JSON)
    # Added by migration d1f6a3c8e502: the latest extended-hours movers scan (radar/extended.py), pre-market
    # and after hours, display only.
    extended: Mapped[Optional[dict]] = mapped_column(JSON)
    # Added by migration b7e2f4a9c618: the MarketData option feed (radar/marketdata.py): today's credits, the
    # breakers and the last refresh's counts per source. Written only while MARKETDATA_TOKEN is set.
    option_feed: Mapped[Optional[dict]] = mapped_column(JSON)
    # Added by migration e4b9d2f6a170: the fast stock-price overlay (radar/live.py): the latest FMP quote of each
    # radar name and mover plus a short ring of recent prices for the 2 / 4 minute moves. Display only.
    fast_quotes: Mapped[Optional[dict]] = mapped_column(JSON)


class RadarContextCache(Base):
    """The slow parts of the radar's market context (radar/context.py): key "earnings" (the calendar of one ET day),
    "t:<TICKER>" (its recent analyst actions and float) and "radar" (the radar's names at the last refresh)."""

    __tablename__ = "radar_context_cache"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    doc: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class FmpUsage(Base):
    """Downloads from FMP per UTC day and use, summed (radar/fmp_usage.py). Written by the backend and the radar."""

    __tablename__ = "fmp_usage"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    use: Mapped[str] = mapped_column(String(32), primary_key=True)
    requests: Mapped[int] = mapped_column(BigInteger, nullable=False)
    bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    wire_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)


class RadarOptionMetric(Base):
    """Latest option-chain and liquidity metrics of one radar name (radar/options.py).

    One row per ticker, overwritten after each scan for the current members
    and warming-up names, so the table stays small (rows older than
    OPTIONS.keep_days are pruned on write). Display and filtering only: the
    engine never reads it.
    """

    __tablename__ = "radar_option_metrics"

    ticker: Mapped[str] = mapped_column(String(16), primary_key=True)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metrics: Mapped[Optional[dict]] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RadarOptionHistory(Base):
    """Every option-metrics reading of a radar name (radar/options.py refresh), slimmed to the quote
    fields (radar.options.history_doc). Kept OPTIONS.history_days, pruned on write. Measures the staleness
    of the delayed option quotes (radar/option_lag.py); nothing else reads it.
    """

    __tablename__ = "radar_option_history"
    __table_args__ = (
        UniqueConstraint("ticker", "as_of", name="uq_radar_option_history_ticker_as_of"),
        Index("ix_radar_option_history_as_of", "as_of"),
    )

    id: Mapped[int] = mapped_column(_RADAR_BIGINT_PK, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(16), nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    direction: Mapped[Optional[str]] = mapped_column(String(4))  # up, down (the radar's direction then)
    metrics: Mapped[Optional[dict]] = mapped_column(JSON)


class RadarOptionShadow(Base):
    """One MarketData-vs-Yahoo pair of a full option refresh (radar/shadow.py, config.SOURCE_STUDY): the
    MarketData reading the refresh stored and a Yahoo "shadow" reading of the same ticker taken right after it,
    both slimmed like radar_option_history (radar.options.history_doc). Read by radar/source_compare.py only;
    pruned on write (SOURCE_STUDY.keep_days) and by housekeeping's retention.
    """

    __tablename__ = "radar_option_shadow"
    __table_args__ = (
        UniqueConstraint("ticker", "as_of", name="uq_radar_option_shadow_ticker_as_of"),
        Index("ix_radar_option_shadow_as_of", "as_of"),
    )

    id: Mapped[int] = mapped_column(_RADAR_BIGINT_PK, primary_key=True)
    ticker: Mapped[str] = mapped_column(String(16), nullable=False)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)   # the refresh's time
    direction: Mapped[Optional[str]] = mapped_column(String(4))  # up, down: the side the verdict reads
    tier: Mapped[Optional[str]] = mapped_column(String(8))       # radar (members, warming up, ...) or mover
    md: Mapped[Optional[dict]] = mapped_column(JSON)             # the MarketData reading (as stored)
    yahoo: Mapped[Optional[dict]] = mapped_column(JSON)          # the Yahoo shadow reading


class RadarBaseline(Base):
    """One gzip'd BaselinePack per (session_date, kind).

    `main` is the session's universe pack (built at warmup), `extra` holds that
    session's dynamic adds and pack-gap fills. The tick accepts a stored pack
    only when its params_version matches radar.config.PARAMS.
    """

    __tablename__ = "radar_baselines"
    __table_args__ = (
        UniqueConstraint("session_date", "kind", name="uq_radar_baselines_date_kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # main, extra
    params_version: Mapped[str] = mapped_column(String(40), nullable=False)
    pack_gz: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)  # gzip of BaselinePack.to_json()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RadarMemberTick(Base):
    """One row per radar member or heating name per processed 5-minute slot.

    `tick` is the bar close (slot start + 300 s). Unique on (tick, ticker), so
    a re-run tick inserts nothing twice (ON CONFLICT DO NOTHING).
    """

    __tablename__ = "radar_member_ticks"
    __table_args__ = (
        UniqueConstraint("tick", "ticker", name="uq_radar_member_ticks_tick_ticker"),
        Index("ix_radar_member_ticks_ticker_tick", "ticker", "tick"),
        Index("ix_radar_member_ticks_tick", "tick"),
    )

    id: Mapped[int] = mapped_column(_RADAR_BIGINT_PK, primary_key=True)
    tick: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    slot: Mapped[int] = mapped_column(Integer, nullable=False)
    ticker: Mapped[str] = mapped_column(String(16), nullable=False)
    role: Mapped[Optional[str]] = mapped_column(String(10))  # member, heating
    dir: Mapped[Optional[str]] = mapped_column(String(4))  # up, down
    state: Mapped[Optional[str]] = mapped_column(String(10))  # racing, cooling, halted, heating
    price: Mapped[Optional[float]] = mapped_column(Float)
    chg_day_pct: Mapped[Optional[float]] = mapped_column(Float)
    chg_5m_pct: Mapped[Optional[float]] = mapped_column(Float)
    move_since_entry_pct: Mapped[Optional[float]] = mapped_column(Float)  # NULL for heating rows
    vol_5m: Mapped[Optional[int]] = mapped_column(BigInteger)
    intensity: Mapped[Optional[float]] = mapped_column(Float)
    signals: Mapped[Optional[dict]] = mapped_column(JSON)


class RadarEvent(Base):
    """ENTER / EXIT events. `id` is the github-spec event id
    (`<YYYYMMDDTHHMMZ>-<TICKER>-<ENTER|EXIT>-<episode>`), so a re-run tick
    cannot duplicate an event."""

    __tablename__ = "radar_events"
    __table_args__ = (
        Index("ix_radar_events_ts", "ts"),
        Index("ix_radar_events_ticker_ts", "ticker", "ts"),
    )

    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    session_date: Mapped[date] = mapped_column(Date, nullable=False)
    slot: Mapped[int] = mapped_column(Integer, nullable=False)
    ticker: Mapped[str] = mapped_column(String(16), nullable=False)
    type: Mapped[str] = mapped_column(String(8), nullable=False)  # ENTER, EXIT
    dir: Mapped[Optional[str]] = mapped_column(String(4))
    price: Mapped[Optional[float]] = mapped_column(Float)
    intensity: Mapped[Optional[float]] = mapped_column(Float)
    reason: Mapped[Optional[str]] = mapped_column(String(20))  # ENTRY or an exit code (FADE, DRY, ...)
    detail: Mapped[Optional[str]] = mapped_column(Text)
    episode: Mapped[Optional[int]] = mapped_column(Integer)
    held_min: Mapped[Optional[int]] = mapped_column(Integer)
    move_since_entry_pct: Mapped[Optional[float]] = mapped_column(Float)
    late: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    signals: Mapped[Optional[dict]] = mapped_column(JSON)
    params_version: Mapped[Optional[str]] = mapped_column(String(40))


class RadarScanLog(Base):
    """One row per tick run (scan, warmup, closed heartbeat or failure).

    `row` is the full github-spec scan_log document; the other columns are
    copies for indexing and filtering. Unique on (tick, run_id), so a re-run
    tick is idempotent.
    """

    __tablename__ = "radar_scan_log"
    __table_args__ = (
        UniqueConstraint("tick", "run_id", name="uq_radar_scan_log_tick_run"),
        Index("ix_radar_scan_log_tick", "tick"),
    )

    id: Mapped[int] = mapped_column(_RADAR_BIGINT_PK, primary_key=True)
    tick: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    written_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    session_date: Mapped[Optional[date]] = mapped_column(Date)  # NULL for closed heartbeats
    phase: Mapped[Optional[str]] = mapped_column(String(16))
    status: Mapped[Optional[str]] = mapped_column(String(16))
    row: Mapped[Optional[dict]] = mapped_column(JSON)


class RadarBackupManifest(Base):
    """One row per monthly backup partition `<BACKUP_DIR>/<table>/<YYYY-MM>.jsonl.gz`
    written by radar/housekeeping.py. `sha256` (of the .gz) and
    `content_sha256` (of the canonical rows) let `verify` detect a corrupt or
    missing file."""

    __tablename__ = "radar_backup_manifest"
    __table_args__ = (
        UniqueConstraint("table_name", "month", name="uq_radar_backup_manifest_table_month"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    table_name: Mapped[str] = mapped_column(String(40), nullable=False)
    month: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    path: Mapped[str] = mapped_column(Text, nullable=False)
    rows: Mapped[Optional[int]] = mapped_column(BigInteger)
    bytes: Mapped[Optional[int]] = mapped_column(BigInteger)
    raw_bytes: Mapped[Optional[int]] = mapped_column(BigInteger)
    sha256: Mapped[Optional[str]] = mapped_column(String(64))
    content_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    min_ts: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    max_ts: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    writes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    last_run_id: Mapped[Optional[str]] = mapped_column(String(64))


class RadarHousekeepingRun(Base):
    """One row per radar housekeeping run (measure, archive, retention).
    `report` is the report radar.housekeeping.run returns."""

    __tablename__ = "radar_housekeeping_runs"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_radar_housekeeping_runs_run_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    trigger: Mapped[Optional[str]] = mapped_column(String(20))  # schedule, manual, worker_request
    mode: Mapped[Optional[str]] = mapped_column(String(10))  # apply, dry-run
    status: Mapped[Optional[str]] = mapped_column(String(20))
    report: Mapped[Optional[dict]] = mapped_column(JSON)


class RadarTableMetric(Base):
    """Per hot table and housekeeping run: size, lookup latency and the
    OK / WARN / DEGRADED / ERROR verdict that decides whether rows are archived."""

    __tablename__ = "radar_table_metrics"
    __table_args__ = (
        Index("ix_radar_table_metrics_table_measured", "table_name", "measured_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    table_name: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False)  # OK, WARN, DEGRADED, ERROR
    reasons: Mapped[Optional[list]] = mapped_column(JSON)
    rows: Mapped[Optional[int]] = mapped_column(BigInteger)
    bytes: Mapped[Optional[int]] = mapped_column(BigInteger)  # NULL where the size is unknown (SQLite)
    lookup_ms: Mapped[Optional[dict]] = mapped_column(JSON)
    lookup_max_ms: Mapped[Optional[float]] = mapped_column(Float)
    write_p95_ms: Mapped[Optional[float]] = mapped_column(Float)
    action: Mapped[Optional[str]] = mapped_column(String(40))
    archived_rows: Mapped[Optional[int]] = mapped_column(BigInteger)
    purged_rows: Mapped[Optional[int]] = mapped_column(BigInteger)
    rows_after: Mapped[Optional[int]] = mapped_column(BigInteger)


# ── Quant layer (backend/quant/, display only) ──────────────────────────────
# Written only by quant/store.py. Nothing here feeds conviction scores, the radar engine or any verdict.

_QUANT_JSON = JSON().with_variant(JSONB(), "postgresql")


class QuantDailyBar(Base):
    """One completed daily session of one ticker. OHLC and close are split-adjusted as the vendor sent them
    on the last fetch; adj_close also carries dividends. A split or dividend re-scales the vendor's history,
    so quant/bars.py re-fetches a ticker whole when re-read bars no longer match the stored ones."""

    __tablename__ = "quant_daily_bars"
    __table_args__ = (
        Index("ix_quant_daily_bars_date", "bar_date"),
    )

    ticker: Mapped[str] = mapped_column(String(16), primary_key=True)
    bar_date: Mapped[date] = mapped_column(Date, primary_key=True)
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    adj_close: Mapped[Optional[float]] = mapped_column(Float)
    volume: Mapped[Optional[int]] = mapped_column(BigInteger)
    source: Mapped[str] = mapped_column(String(8), nullable=False)  # fmp, yahoo
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuantChainSnapshot(Base):
    """Per-strike option quotes of one expiry, taken once a session (~15:40 ET) because they cannot be bought
    back later. `contracts` is columnar: {"strike": [...], "side": ["C"|"P", ...], "bid", "ask", "last", "iv",
    "volume", "oi"} (parallel arrays, one entry per contract). atm_iv / forward are derived at write time
    (put-call parity forward, Black-76 ATM IV; quant/iv.py)."""

    __tablename__ = "quant_chain_snapshots"
    __table_args__ = (
        Index("ix_quant_chain_snapshots_date", "snapshot_date"),
    )

    ticker: Mapped[str] = mapped_column(String(16), primary_key=True)
    snapshot_date: Mapped[date] = mapped_column(Date, primary_key=True)    # ET session date
    expiry: Mapped[date] = mapped_column(Date, primary_key=True)
    snapshot_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    underlying_price: Mapped[Optional[float]] = mapped_column(Float)
    dte: Mapped[int] = mapped_column(Integer, nullable=False)
    n_contracts: Mapped[int] = mapped_column(Integer, nullable=False)
    atm_iv: Mapped[Optional[float]] = mapped_column(Float)
    forward: Mapped[Optional[float]] = mapped_column(Float)
    iv_method: Mapped[Optional[str]] = mapped_column(String(20))
    earnings_date: Mapped[Optional[date]] = mapped_column(Date)   # Yahoo quote's next earnings date (no timing)
    contracts: Mapped[dict] = mapped_column(_QUANT_JSON, nullable=False)


class QuantModelRun(Base):
    """Every fit and evaluation of a quant model, so the number of things tried is on record."""

    __tablename__ = "quant_model_runs"
    __table_args__ = (
        Index("ix_quant_model_runs_kind_created", "kind", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)     # fit, evaluation
    model: Mapped[str] = mapped_column(String(40), nullable=False)
    version: Mapped[str] = mapped_column(String(40), nullable=False)
    params: Mapped[Optional[dict]] = mapped_column(_QUANT_JSON)
    window_start: Mapped[Optional[date]] = mapped_column(Date)
    window_end: Mapped[Optional[date]] = mapped_column(Date)
    n_obs: Mapped[Optional[int]] = mapped_column(Integer)
    n_tickers: Mapped[Optional[int]] = mapped_column(Integer)
    metrics: Mapped[Optional[dict]] = mapped_column(_QUANT_JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuantVolForecast(Base):
    """A volatility forecast for one ticker at the close of `as_of_date`, with the ~30-day implied vol it is
    compared with and the relative reading (quant/reading.py). Display only."""

    __tablename__ = "quant_vol_forecasts"
    __table_args__ = (
        Index("ix_quant_vol_forecasts_date", "as_of_date"),
    )

    ticker: Mapped[str] = mapped_column(String(16), primary_key=True)
    as_of_date: Mapped[date] = mapped_column(Date, primary_key=True)
    model_version: Mapped[str] = mapped_column(String(40), primary_key=True)
    horizon: Mapped[int] = mapped_column(Integer, primary_key=True)       # trading days
    price: Mapped[Optional[float]] = mapped_column(Float)
    forecast_vol: Mapped[float] = mapped_column(Float, nullable=False)    # annualised
    realized_vol_21d: Mapped[Optional[float]] = mapped_column(Float)      # annualised, same estimator
    implied_vol_30d: Mapped[Optional[float]] = mapped_column(Float)
    iv_source: Mapped[Optional[str]] = mapped_column(String(24))          # chain_cm30, radar_iv30, options_snapshot_atm
    iv_detail: Mapped[Optional[dict]] = mapped_column(_QUANT_JSON)
    iv_to_forecast: Mapped[Optional[float]] = mapped_column(Float)
    ratio_pctl: Mapped[Optional[float]] = mapped_column(Float)
    reading: Mapped[str] = mapped_column(String(24), nullable=False)
    reading_basis: Mapped[Optional[str]] = mapped_column(String(24))
    earnings_in_horizon: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    earnings_date: Mapped[Optional[date]] = mapped_column(Date)
    flags: Mapped[Optional[list]] = mapped_column(_QUANT_JSON)
    model_run_id: Mapped[Optional[int]] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
