export interface WatchlistItem {
  id: number;
  ticker: string;
  company_name: string | null;
  sector: string | null;
  added_date: string;
  is_active: boolean;
  is_manual: boolean;
  is_locked: boolean;
  entry_reason: string | null;
  status: 'NEW_ENTRANT' | 'EXISTING' | 'REMOVED';
  rotation_protected: boolean;
  protection_reasons: string[];
}

export interface StrikeRecommendation {
  strike: number;
  expiry: string;
  premium_estimate: number;
  delta_estimate: number;
  gamma_estimate: number | null;
  theta_estimate: number | null;
  vega_estimate: number | null;
  breakeven: number;
  days_to_expiry: number;
  open_interest: number;
  explanation: string;
}

/**
 * Where an on-demand option result's quotes came from (backend utils/marketdata_options.py): MarketData
 * (real-time, `delayed` when the chain is older than 5 minutes) or Yahoo (~15 minutes behind). `fallback` is
 * set only when MarketData is on and Yahoo answered instead; without a token every tag is a plain Yahoo one.
 */
export interface QuoteSourceTag {
  source: 'marketdata' | 'yahoo';
  delayed: boolean;
  quote_age_s: number | null;
  /** MarketData: the chain's newest `updated` stamp (on a cached answer possibly the serve time, not the quote's). */
  as_of: string | null;
  /** MarketData: when the answer arrived (absent on older results). */
  read_at?: string | null;
  mode?: 'cached' | 'live' | null;
  fallback: boolean;
  fallback_reason: string | null;
  credits?: number;
}

export interface StrikeRiskPair {
  recommended_call: StrikeRecommendation | null;
  recommended_put: StrikeRecommendation | null;
}

export interface StrikeAllResult {
  ticker: string;
  current_price: number | null;
  max_budget: number | null;
  conservative: StrikeRiskPair;
  moderate: StrikeRiskPair;
  aggressive: StrikeRiskPair;
  quote_source?: QuoteSourceTag | null;
}

export interface WatchlistStrikesResult {
  results: Record<string, StrikeAllResult>;
  scanned: number;
  with_results: number;
}

export interface StrikeSnapshotResult extends WatchlistStrikesResult {
  snapshot_date: string;
  budget: number | null;
}

export type RecAction = 'STRONG_BUY' | 'BUY' | 'HOLD' | 'SELL' | 'STRONG_SELL';

// Mirrors SuggestedOptionResponse (backend/utils/schemas.py): contract fields are
// optional there because research-fallback rows are rebuilt from stored JSON.
export interface SuggestedOption {
  id: number;
  contract_type: 'CALL' | 'PUT' | null;
  strike: number | null;
  expiry: string | null;
  premium_estimate: number | null;
  delta_estimate: number | null;
  strategy: string | null;
  strategy_rationale: string | null;
  days_to_expiry: number | null;
  breakeven_price: number | null;
  /** The quote behind premium_estimate; absent on contracts stored before it was recorded. */
  bid?: number | null;
  ask?: number | null;
  /** "mid" of a real bid / ask, or "last" = last trade only, which can be out of date. */
  price_basis?: 'mid' | 'last' | null;
  quote_source?: 'marketdata' | 'yahoo' | null;
  quote_at?: string | null;
  /** Set when the company reports earnings before the expiry. */
  earnings_date?: string | null;
}

export interface Recommendation {
  id: number;
  recommendation_date: string;
  ticker: string;
  action: RecAction;
  sector: string | null;
  conviction_score: number | null;
  signal_count: number | null;
  signals: SignalDetail[] | null;
  rationale: string;
  catalyst_type: string | null;
  entry_strategy: string | null;
  exit_rules: string | null;
  risk_level: 'LOW' | 'MEDIUM' | 'HIGH' | null;
  current_price: number | null;
  target_price: number | null;
  stop_loss_price: number | null;
  // Revision tracking — revision_number=0 means first run, prior_* will be null.
  // When >0, this row was overwritten by a later same-day run; UI renders a
  // "revised" badge with hover tooltip showing prior_action / prior_conviction_score.
  prior_action: RecAction | null;
  prior_conviction_score: number | null;
  revision_number: number;
  revised_at: string | null;
  revision_reason: string | null;
  suggested_options: SuggestedOption[];
}

export interface SignalDetail {
  signal: string;
  points: number;
  detail: string;
}

// ── Watchlist rotate-out ──────────────────────────────────────────────────
export interface RotationGate {
  blocked: boolean;
  reasons: string[];
}

export interface RotationCandidate {
  ticker: string;
  company_name: string | null;
  sector_name: string | null;
  composite_score: number;
  reasons: string[];
  cross_sector: boolean;
}

export interface RotationPreviewItem {
  ticker: string;
  gate: RotationGate;
  candidate: RotationCandidate | null;
}

export interface RotationPreviewResponse {
  items: RotationPreviewItem[];
}

export interface RotationCommitPair {
  remove: string;
  add: string;
}

export interface RotationBlockedItem {
  ticker: string;
  reasons: string[];
}

export interface RotationCommitResponse {
  status: string; // committed | already_running | no_op
  committed: RotationCommitPair[];
  blocked: RotationBlockedItem[];
  analysis_started: boolean;
}

export type RotationTickerState = 'pending' | 'analyzing' | 'done' | 'error';

export interface RotationStatus {
  running: boolean;
  started_at: string | null;
  tickers: Record<string, RotationTickerState>;
  errors: Record<string, string>;
}

export interface NewsTickerRelevance {
  ticker: string;
  relevance_score: number;
  relevance_source: string;
}

export interface BreakingNewsRec {
  id: number;
  action: RecAction;
  conviction_score: number | null;
  prior_action: RecAction | null;
  prior_conviction_score: number | null;
  revised_at: string | null;
  /** True when this exact headline produced the recommendation's latest revision. */
  triggered_revision: boolean;
}

export interface BreakingNewsTicker {
  ticker: string;
  relevance_score: number;
  held: boolean;
  recommendation: BreakingNewsRec | null;
}

/** What a headline is about (backend/utils/news_kind.py); looks in components/desk/newsKinds.ts. */
export type NewsKind =
  | 'UPGRADE' | 'DOWNGRADE' | 'TARGET_UP' | 'TARGET_DOWN' | 'ANALYST' | 'EARNINGS' | 'GEOPOLITICAL' | 'ECONOMY'
  | 'DEAL' | 'INSIDER' | 'LEGAL' | 'PRODUCT' | 'OTHER';

/** GET /analyst-changes: upgrades, downgrades, new coverage and moved price targets of the last 14 days. */
export interface AnalystChange {
  id: number;
  ticker: string;
  held: boolean;
  firm: string;
  date: string;
  change: 'UPGRADE' | 'DOWNGRADE' | 'NEW' | 'TARGET_UP' | 'TARGET_DOWN';
  previous_rating: string | null;
  new_rating: string | null;
  previous_pt: number | null;
  new_pt: number | null;
}

export interface BreakingNewsItem {
  id: number;
  headline: string;
  source: string | null;
  source_url: string | null;
  category: string | null;
  impact_level: 'HIGH' | 'MEDIUM' | 'LOW' | null;
  kind: NewsKind;
  sentiment_score: number | null;
  published_at: string | null;
  tickers: BreakingNewsTicker[];
}

export interface BreakingNewsRec {
  id: number;
  action: RecAction;
  conviction_score: number | null;
  prior_action: RecAction | null;
  prior_conviction_score: number | null;
  revised_at: string | null;
  /** True when this exact headline produced the recommendation's latest revision. */
  triggered_revision: boolean;
}

export interface BreakingNewsTicker {
  ticker: string;
  relevance_score: number;
  held: boolean;
  recommendation: BreakingNewsRec | null;
}

export interface NewsItem {
  id: number;
  ticker: string | null;
  headline: string;
  summary: string | null;
  source: string | null;
  category: string | null;
  sentiment_score: number | null;
  impact_level: 'HIGH' | 'MEDIUM' | 'LOW' | null;
  kind: NewsKind;
  published_at: string | null;
  source_url: string | null;
  related_tickers: NewsTickerRelevance[];
}

interface EarningsRow {
  ticker: string;
  date: string;
  /** Before the open / after the close; null when not known. */
  time: 'BMO' | 'AMC' | null;
  held: boolean;
  eps_expected: number | null;
}

export interface UpcomingReport extends EarningsRow {
  days: number;
}

export interface PublishedReport extends EarningsRow {
  /** Null while the result is not in yet. */
  eps_actual: number | null;
  revenue_over_pct: number | null;
  /** The stock's first session after the report; null until it has closed. */
  move_pct: number | null;
}

export interface EarningsData {
  today: string;
  upcoming: UpcomingReport[];
  reported: PublishedReport[];
}

// ── IV cost score (backend/utils/iv_score.py) ───────────────────────────────

/** What a buyer pays for volatility now: cheap < 35 <= fair < 60 <= pricey < 80 <= expensive. */
export type IvCostLabel = 'cheap' | 'fair' | 'pricey' | 'expensive';

export interface IvScorePart {
  key: 'history' | 'realised';
  label: string;
  /** 0-100, 50 = normal, higher = dearer. */
  sub_score: number;
  weight: number;
  /** weight / total weight of the parts present. */
  share: number;
}

export interface IvScoreHistory {
  days: number;
  window_days: number;
  percentile: number;
  rank: number;
  median_pct: number;
  /** Today's IV30 vs the window median, in %. */
  size_pct: number;
  low_pct: number;
  high_pct: number;
  /** Percentile far above rank: one spike stretches the range. */
  spike: boolean;
  regime: { recent_median_pct: number; year_median_pct: number } | null;
}

export interface IvScore {
  score: number;
  label: IvCostLabel;
  /** Raised to "pricey" because an event is priced in. */
  floored: boolean;
  confidence: 'high' | 'medium' | 'low';
  iv30_pct: number;
  iv_front_pct: number | null;
  term_ratio: number | null;
  hv20_pct: number | null;
  hv60_pct: number | null;
  iv_hv: number | null;
  history: IvScoreHistory | null;
  parts: IvScorePart[];
  event: { kind: 'earnings' | 'term'; date: string | null; note: string } | null;
  notes: string[];
  as_of: string | null;
}

export interface IvHistoryPoint {
  day: string;
  iv30_pct: number;
  hv20_pct: number | null;
}

export interface OptionsSnapshot {
  id: number;
  ticker: string;
  snapshot_time: string;
  stock_price: number | null;
  iv_rank: number | null;
  iv_percentile: number | null;
  put_call_ratio: number | null;
  total_call_volume: number | null;
  total_put_volume: number | null;
  unusual_activity: boolean;
  unusual_activity_detail: string | null;
  iv_score?: IvScore | null;
  /** Share (0-1) of the volume from contracts traded that day; low = the previous session's volume. */
  volume_today_share?: number | null;
}

export interface AnalystRatingRow {
  id: number;
  analyst_firm: string;
  rating_type: string | null;
  previous_rating: string | null;
  new_rating: string | null;
  previous_pt: number | null;
  new_pt: number | null;
  firm_tier: number | null;
  published_at: string;
}

/** GET /analysts/{ticker}: context; Yahoo targets and FMP insider trades are never scored. */
export interface AnalystInsider {
  ticker: string;
  ratings: AnalystRatingRow[];
  insiders: {
    days: number;
    buyers: number;
    sellers: number;
    bought: number;
    sold: number;
    latest: { date: string; name: string; title: string; side: 'BUY' | 'SELL'; value: number | null }[];
  } | null;
}

export interface SystemStatus {
  db_connected: boolean;
  scheduler_running: boolean;
  active_watchlist_count: number;
  last_refresh: Record<string, string | null>;
  version: string;
  /** Newest database backup; backup_late is null where none is configured. */
  last_backup?: string | null;
  backup_late?: boolean | null;
}

export interface PipelineRunStatus {
  status: 'idle' | 'running' | 'completed' | 'failed';
  phases: string[];
  completed: string[];
  current: string | null;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
}

export interface WatchlistChange {
  ticker: string;
  sector: string | null;
  reason: string | null;
}

export interface WatchlistChanges {
  date: string;
  entrants: WatchlistChange[];
  exiters: WatchlistChange[];
}

export interface PipelineDates {
  dates: string[];
}

export interface TrendDataPoint {
  date: string;
  price: number | null;
  target_price: number | null;
  conviction: number | null;
  signal_count: number | null;
  sentiment: number | null;
  article_count: number | null;
  price_sma: number | null;
  conviction_sma: number | null;
  signal_count_sma: number | null;
  sentiment_sma: number | null;
}

export interface TrendData {
  ticker: string;
  days: number;
  sma_window: number;
  data: TrendDataPoint[];
}

export interface ResearchResult {
  id: number;
  ticker: string;
  company_name: string | null;
  sector: string | null;
  analyzed_at: string;
  action: RecAction;
  conviction_score: number | null;
  signal_count: number | null;
  signals: SignalDetail[] | null;
  rationale: string;
  catalyst_type: string | null;
  entry_strategy: string | null;
  exit_rules: string | null;
  risk_level: 'LOW' | 'MEDIUM' | 'HIGH' | null;
  current_price: number | null;
  target_price: number | null;
  stop_loss_price: number | null;
  options_data: {
    stock_price: number | null;
    iv_rank: number | null;
    iv_percentile: number | null;
    iv_score?: IvScore | null;
    put_call_ratio: number | null;
    total_call_volume: number | null;
    total_put_volume: number | null;
    unusual_activity: boolean;
    unusual_activity_detail: string | null;
  } | null;
  suggested_options: SuggestedOption[] | null;
  /** Quote source of the suggested contracts' chain (null: no on-demand chain read, or an older row). */
  quote_source?: QuoteSourceTag | null;
  // Deep-news enrichment (Tier 1)
  news_summary: string | null;
  news_clusters: {
    by_category: Record<string, number>;
    by_source_quality: Record<string, number>;
    article_count_14d: number;
  } | null;
  sentiment_timeline: Array<{
    date: string;
    mean_sentiment: number;
    article_count: number;
  }> | null;
  top_headlines: Array<{
    headline: string;
    summary: string;
    source: string | null;
    source_quality: 'PRIMARY' | 'MAJOR_PRESS' | 'ANALYST' | 'AGGREGATOR' | 'OTHER';
    category: string;
    sentiment_score: number | null;
    impact_level: 'HIGH' | 'MEDIUM' | 'LOW' | null;
    published_at: string | null;
    url: string | null;
  }> | null;
  // Bull / bear / watch synthesis (Tier 3)
  bull_case: string | null;
  bear_case: string | null;
  watch_text: string | null;
  enrichment_status: 'PENDING' | 'COMPLETE' | 'PARTIAL' | 'FAILED' | null;
  enrichment_error: string | null;
}

// ── Deep Options Analysis ─────────────────────────────────────────────────

export interface ExtendedGreeks {
  delta: number | null;
  gamma: number | null;
  theta: number | null;
  vega: number | null;
  rho: number | null;
  vanna: number | null;
  charm: number | null;
  vomma: number | null;
  premium?: number | null;
  theta_pct?: number | null;
  vega_pct?: number | null;
}

export interface ExpiryGreeksRow {
  expiry: string;
  dte: number;
  atm_strike: number | null;
  atm_iv: number | null;
  atm_call: ExtendedGreeks | null;
  atm_put: ExtendedGreeks | null;
  straddle_price: number | null;
  expected_move_pct: number | null;
}

export interface GreeksDetail {
  risk_free_rate: number;
  spot: number;
  expirations: ExpiryGreeksRow[];
}

export interface TermStructurePoint {
  expiry: string;
  dte: number;
  atm_iv: number | null;
}

export interface SkewPoint {
  expiry: string;
  dte: number;
  skew_25d_iv_pts: number | null;
}

export interface ExpectedMovePoint {
  expiry: string;
  dte: number;
  expected_move_pct: number | null;
  expected_move_abs: number | null;
  straddle_price: number | null;
}

export interface VolStructure {
  term_structure: TermStructurePoint[];
  term_shape: 'CONTANGO' | 'BACKWARDATION' | 'FLAT' | 'UNKNOWN';
  front_minus_back_iv_pts: number | null;
  skew_25d_by_expiry: SkewPoint[];
  avg_skew_25d_iv_pts: number | null;
  expected_moves: ExpectedMovePoint[];
}

export interface MaxPainEntry {
  expiry: string;
  dte: number;
  max_pain_strike: number | null;
  max_pain_distance_pct: number | null;
}

export interface PinMagnet {
  strike: number;
  call_oi: number;
  put_oi: number;
  oi_share_of_near_spot: number;
  distance_from_spot_pct: number;
  expiry: string;
  dte: number;
}

export interface PCOIEntry {
  expiry: string;
  dte: number;
  pc_oi_ratio: number | null;
}

export interface Positioning {
  gex_total: number;
  gex_regime: 'POSITIVE' | 'NEGATIVE' | 'NEUTRAL';
  max_pain_by_expiry: MaxPainEntry[];
  pin_magnets: PinMagnet[];
  pc_oi_by_expiry: PCOIEntry[];
}

export interface LiquidityExpiryRow {
  expiry: string;
  dte: number;
  total_oi: number;
  median_spread_pct: number | null;
  thin_oi: boolean;
  wide_spreads: boolean;
}

export interface Liquidity {
  rating: 'TIGHT' | 'MODERATE' | 'WIDE' | 'UNKNOWN';
  avg_spread_pct: number | null;
  by_expiry: LiquidityExpiryRow[];
}

export interface StrategyLeg {
  action: 'BUY' | 'SELL';
  side: 'CALL' | 'PUT';
  strike: number;
  expiry: string;
  qty: number;
  rationale: string;
}

export type StrategyVerdict =
  | 'BUY_CALL'
  | 'BUY_PUT'
  | 'BUY_CALL_SPREAD'
  | 'BUY_PUT_SPREAD'
  | 'SELL_PUT_SPREAD'
  | 'SELL_CALL_SPREAD'
  | 'SELL_IRON_CONDOR'
  | 'BUY_STRADDLE'
  | 'NO_TRADE';

export interface StrategyRecommendation {
  verdict: StrategyVerdict | string;
  strategy: string;
  target_expiry: string | null;
  target_dte: number | null;
  legs: StrategyLeg[];
  notes: string[];
  iv_bucket: 'LOW' | 'MID' | 'HIGH';
  near_earnings: boolean;
  earnings_dte: number | null;
}

export type RiskSeverity = 'HIGH' | 'MEDIUM' | 'LOW';

export interface HiddenRisk {
  severity: RiskSeverity;
  code: string;
  title: string;
  detail: string;
}

export interface DeepOptionsAnalysis {
  id: number;
  ticker: string;
  company_name: string | null;
  analyzed_at: string;
  stock_price: number | null;
  iv_rank: number | null;
  iv_percentile: number | null;
  iv_score?: IvScore | null;
  directional_bias: 'BULLISH' | 'BEARISH' | 'NEUTRAL' | null;
  conviction_score: number | null;
  verdict: string | null;
  greeks_detail: GreeksDetail | null;
  vol_structure: VolStructure | null;
  positioning: Positioning | null;
  liquidity: Liquidity | null;
  strategy: StrategyRecommendation | null;
  hidden_risks: HiddenRisk[] | null;
  rationale: string | null;
  quote_source?: QuoteSourceTag | null;
}

// ── Universe management ──────────────────────────────────────────────────

export interface UniverseStock {
  id: number;
  ticker: string;
  company_name: string | null;
  sector: string | null;
  source: 'SEED' | 'MANUAL' | 'DISCOVERED';
  is_active: boolean;
  added_at: string;
}

export interface UniverseSectorGroup {
  name: string;
  stock_count: number;
  stocks: UniverseStock[];
}

export interface UniverseSummary {
  sectors: UniverseSectorGroup[];
  total_stocks: number;
  pending_candidates: number;
}

export interface DiscoveryCandidate {
  id: number;
  ticker: string;
  company_name: string | null;
  suggested_sector: string | null;
  discovered_at: string;
  source: string;
  score: number | null;
  market_cap: number | null;
  avg_volume: number | null;
  price: number | null;
  change_pct: number | null;
  rationale: string | null;
  status: 'PENDING' | 'APPROVED' | 'DISMISSED';
}

// ── Positions ─────────────────────────────────────────────────────────

export type PositionType = 'CALL' | 'PUT' | 'STOCK';
export type PositionStatus = 'OPEN' | 'CLOSED';

export type HealthSeverity = 'info' | 'warn' | 'critical';

/** Position-aware overlay flag computed server-side on every read (empty for CLOSED positions). */
export interface PositionHealthFlag {
  code:
    | 'EXPIRED' | 'DTE_WARNING' | 'STOP_BREACH' | 'TARGET_HIT' | 'SIGNAL_CONFLICT' | 'CONVICTION_DROP'
    | 'EXIT_LIMIT' | 'EARNINGS_BEFORE_EXPIRY';
  severity: HealthSeverity;
  message: string;
}

export interface Position {
  id: number;
  ticker: string;
  company_name: string | null;
  position_type: PositionType;
  quantity: number;
  entry_price: number;
  current_price: number | null;
  strike_price: number | null;
  premium_paid: number | null;
  expiry: string | null;
  stop_loss: number | null;
  target_price: number | null;
  status: PositionStatus;
  opened_at: string;
  closed_at: string | null;
  close_price: number | null;
  realized_pnl: number | null;
  unrealized_pnl: number | null;
  unrealized_pnl_pct: number | null;
  days_to_expiry: number | null;
  is_on_watchlist: boolean;
  recommendation: Recommendation | null;
  recommendation_id: number | null;
  health_flags: PositionHealthFlag[];
  /** Exit alerts (open options only): best price seen, and the price at which the alert is sent. */
  best_price?: number | null;
  exit_level?: number | null;
  notes: string | null;
  /** How an option's current_price was marked: MarketData mid / last, Yahoo last trade, or a manual price. */
  price_source?: 'marketdata' | 'yahoo' | 'manual' | null;
  price_basis?: 'mid' | 'last' | null;
  price_as_of?: string | null;
}

export interface PositionCreateRequest {
  ticker: string;
  position_type: PositionType;
  quantity: number;
  entry_price: number;
  strike_price?: number;
  premium_paid?: number;
  expiry?: string;
  stop_loss?: number;
  target_price?: number;
  notes?: string;
  recommendation_id?: number;
  /** The day it was bought, when recorded later (YYYY-MM-DD, New York). */
  opened_on?: string;
}

// ── Multi-bagger scanner ────────────────────────────────────────────────

export type ScannerTier = 'HOT' | 'WATCH' | 'MONITOR' | 'IGNORE';

export type ScannerSignal = SignalDetail;

export interface ScannerResult {
  id: number;
  run_date: string;
  ticker: string;
  company_name: string | null;
  theme: string | null;
  composite_score: number;
  tier: ScannerTier;
  signals_fired: number;
  price: number | null;
  market_cap: number | null;
  stock_age_months: number | null;
  return_12m: number | null;
  return_6m: number | null;
  momentum_percentile: number | null;
  rev_growth_latest: number | null;
  rev_growth_prior: number | null;
  rev_accel_pp: number | null;
  gross_margin_latest: number | null;
  gross_margin_prior: number | null;
  margin_delta_pp: number | null;
  avg_pt: number | null;
  pt_chase_ratio: number | null;
  revisions_90d: number | null;
  signals: ScannerSignal[] | null;
  rationale: string | null;
}

export interface ScannerUniverseItem {
  id: number;
  ticker: string;
  company_name: string | null;
  theme: string | null;
  source: string;
  is_active: boolean;
  added_at: string;
}

export interface ScannerDates {
  dates: string[];
}

export interface ScannerRunStatus {
  running: boolean;
  started_at: string | null;
  last_result: {
    status: string;
    run_date?: string;
    scored?: number;
    hot?: number;
    watch?: number;
    error?: string;
  } | null;
}

// ── Industry recommendations ────────────────────────────────────────────

export type IndustrySignal = SignalDetail;

export interface IndustryRepresentativeTicker {
  ticker: string;
  action: string;
  conviction: number;
}

export interface IndustryRecommendation {
  id: number;
  rec_date: string;
  industry: string;
  action: string;
  conviction_score: number;
  /** Conviction × user's saved industry_weight; equals conviction_score when weight=1. */
  weighted_conviction_score: number | null;
  industry_weight: number | null;
  signal_count: number;
  member_count: number | null;
  bullish_count: number | null;
  bearish_count: number | null;
  breadth_positive_pct: number | null;
  breadth_above_50d_pct: number | null;
  cap_weighted_conviction: number | null;
  etf_symbol: string | null;
  etf_rsi_14: number | null;
  etf_momentum_20d: number | null;
  avg_news_sentiment: number | null;
  news_article_count: number | null;
  geopolitical_points: number | null;
  active_catalyst_count: number | null;
  representative_tickers: IndustryRepresentativeTicker[] | null;
  signals: IndustrySignal[] | null;
  rationale: string | null;
}

export interface IndustryHistoryPoint {
  rec_date: string;
  action: string;
  conviction_score: number;
  signal_count: number;
}

export interface IndustryForwardPoint {
  forecast_date: string;
  day_offset: number;
  conviction_score: number;
  action: string;
}

export interface IndustryTopComponent {
  ticker: string;
  company_name: string | null;
  action: string;
  conviction: number;
  price: number | null;
  market_cap: number | null;
  pe_ratio: number | null;
  pct_from_52w_high: number | null;
  sector_industry: string | null;
}

export interface IndustryDetail {
  industry: string;
  latest: IndustryRecommendation;
  history: IndustryHistoryPoint[];
  members: Recommendation[];
  executive_summary: string | null;
  top_components: IndustryTopComponent[];
  forward_outlook: IndustryForwardPoint[];
}

// ── Chart builder ──────────────────────────────────────────────────────

export type ChartDatasetKey = 'ticker_time_series' | 'signal_breakdown' | 'industry_comparison';

export interface ChartSeriesPoint {
  x: string | number;
  y: number | null;
  count?: number | null;
}

export interface ChartSeries {
  name: string;
  data: ChartSeriesPoint[];
  metric_key?: string;
}

export interface ChartResponse {
  dataset: ChartDatasetKey;
  x_label: string;
  y_label: string;
  chart_type: 'line' | 'bar' | 'scatter' | string;
  series: ChartSeries[];
  meta: Record<string, unknown>;
}

export interface ChartMetricOption {
  key: string;
  label: string;
  source?: string;
}

export interface ChartDatasetInfo {
  key: ChartDatasetKey;
  label: string;
  description: string;
  chart_type: string;
  metrics?: ChartMetricOption[];
  aggregations?: string[];
  actions?: string[];
  views?: string[];
}

export interface ChartDatasetsResponse {
  datasets: ChartDatasetInfo[];
}

// ── Recommendation outcomes (performance) ──────────────────────────────

export interface OutcomeBucket {
  n: number;
  avg_return_pct: number | null;
  directional_n: number;
  hit_rate: number | null;
  avg_adj_return_pct: number | null;
}

export interface OutcomeSignalHorizon {
  n: number;
  hit_rate: number | null;
  avg_adj_return_pct: number | null;
}

export interface OutcomeSignalRow {
  name: string;
  count: number;
  avg_points: number;
  t5: OutcomeSignalHorizon;
  t20: OutcomeSignalHorizon;
}

export interface OutcomesSummary {
  window_days: number;
  rows: number;
  overall: Record<string, OutcomeBucket>;
  by_action: Record<string, Record<string, OutcomeBucket>>;
  signals: OutcomeSignalRow[];
}

// ── Momentum Radar (GET /api/radar) ────────────────────────────────────
// The engine's state.json document (backend/radar/docs/github-spec.md §6 and
// §12), passed through by the API plus `stale`. Timestamps are ISO-8601 UTC
// strings ("…Z"). Percent fields are already percents (4.9 = 4.9%), `z*`
// fields are sigma units, and `intensity` is a 0-100 ranking score: never a
// probability or a confidence.

export type RadarDirection = 'up' | 'down';
export type RadarScanStatus = 'ok' | 'degraded' | 'no_data' | 'closed' | 'error';
export type RadarMemberState = 'racing' | 'cooling' | 'halted';
export type RadarExitReason =
  | 'FADE'
  | 'DRY'
  | 'STALL'
  | 'REVERSAL'
  | 'GIVEBACK'
  | 'VWAP_CROSS'
  | 'SESSION_END'
  | 'HALT_LONG'
  | 'DATA_STALE'
  | 'DISPLACED';

export interface RadarSession {
  date: string | null;
  phase: 'pre' | 'regular' | 'post' | 'closed' | string;
  open: string | null;
  close: string | null;
  half_day: boolean;
}

export interface RadarSource {
  name: string;
  /** "fmp" when FMP serves quotes, daily bars and movers (5-minute bars stay on `name`). */
  primary?: 'fmp' | 'yahoo';
  status: 'ok' | 'degraded' | 'down' | null;
  consecutive_failures: number | null;
  last_ok_at: string | null;
}

export interface RadarMarket {
  mode: 'normal' | 'market';
  dir: RadarDirection | null;
  spy_chg_day_pct: number | null;
  spy_z30: number | null;
  /** Net share of stocks moving the same way over 30 min, as a fraction (0.66 = 66%). */
  breadth30: number | null;
}

export interface RadarCounts {
  universe: number | null;
  stage_b: number | null;
  members: number | null;
  heating: number | null;
  entered_today: number | null;
  exited_today: number | null;
}

export interface RadarSpark {
  t0: string;
  step_s: number;
  /** Index in `p` of the entry close. */
  entry_i: number;
  /** 5-minute closes from up to 6 slots before entry through now (≤ 80 points). */
  p: number[];
}

export interface RadarMember {
  ticker: string;
  name: string;
  sector: string;
  direction: RadarDirection;
  state: RadarMemberState;
  /** Added during a catch-up scan, more than 10 minutes after the move was confirmed. */
  late: boolean;
  entered_at: string;
  entry_price: number | null;
  last_price: number | null;
  last_bar_at: string | null;
  minutes_on_radar: number | null;
  move_since_entry_pct: number | null;
  peak_since_entry_pct: number | null;
  chg_5m_pct: number | null;
  chg_15m_pct: number | null;
  chg_30m_pct: number | null;
  chg_day_pct: number | null;
  rvol: number | null;
  rvol_day: number | null;
  vwap_dist_pct: number | null;
  z15: number | null;
  z30: number | null;
  zday: number | null;
  intensity: number | null;
  reasons: string[];
  soft_fails: number;
  /** 1 for the first time on the radar today, 2+ when it came back. */
  episode: number;
  /** Display only: VWAP distance in daily sigmas and acceleration (signed), for the "Extended" tag. */
  dvwap_sigma?: number | null;
  accel?: number | null;
  /** Acceleration on the entry bar and on the heating bar before it (signed), for the "Extended" tag. */
  entry_accel?: number | null;
  heat_accel?: number | null;
  spark: RadarSpark | null;
  /** Share of the move (from its base) given back; the GIVEBACK exit fires at 70. Display only. */
  giveback_pct?: number | null;
  /** Minutes since the last new high (up) / low (down); feeds the STALL check. Display only. */
  mins_since_extreme?: number | null;
  /** Today's volatility vs normal used by the adaptive REVERSAL rule (1 when it is off). */
  vol_ratio?: number | null;
}

/** Passed the entry checks on the last bar; waits one more bar to confirm. Not a member. */
export interface RadarHeating {
  ticker: string;
  name: string;
  direction: RadarDirection;
  since: string | null;
  price: number | null;
  chg_day_pct: number | null;
  intensity: number | null;
  reasons: string[];
  zday?: number | null;
  vwap_dist_pct?: number | null;
  dvwap_sigma?: number | null;
  accel?: number | null;
}

export interface RadarExit {
  ticker: string;
  name: string;
  direction: RadarDirection;
  entered_at: string | null;
  exited_at: string | null;
  minutes_on_radar: number | null;
  move_since_entry_pct: number | null;
  exit_reason: RadarExitReason | string;
  /** Engine sentence that already starts with the reason (SPEC 12.5); shown alone when present. */
  exit_detail: string;
}

/** "Trending today": a stock grinding one way since the open on heavy volume (radar/trend.py). Display only. */
export interface RadarTrend {
  ticker: string;
  name: string | null;
  sector: string;
  direction: RadarDirection;
  /** Still trending (false: dropped off after 4 closes on the wrong side of VWAP). */
  active: boolean;
  flagged_at: string;
  flag_price: number;
  price: number | null;
  move_since_flag_pct: number | null;
  chg_day_pct: number | null;
  rvol_day: number | null;
  zday: number | null;
  vwap_dist_pct: number | null;
  exited_at: string | null;
  exit_reason: string | null;
}

/**
 * A plain mover (radar/movers.py): the stock's percentage change since the prior close, with no market
 * adjustment and no volatility scaling. Display only: not a radar signal.
 */
export interface RadarMover {
  ticker: string;
  name: string | null;
  sector: string;
  direction: RadarDirection;
  price: number;
  prev_close: number;
  change_pct: number;
  day_volume: number | null;
  /** Price x shares traded so far today. */
  dollar_volume: number | null;
  /** Today's volume against the stock's normal volume by this time of day. */
  rvol: number | null;
  /** Typical daily dollar volume (20-day median). */
  adv_usd: number | null;
  market_cap: number | null;
  // ── multi-day context, from daily closes (absent on older snapshots, null without enough history) ──
  /** Move over the last N sessions, today included, in %. */
  chg_3d?: number | null;
  chg_5d?: number | null;
  chg_10d?: number | null;
  chg_20d?: number | null;
  /** Distance from the 20- / 50-day average, in %. */
  vs_sma20?: number | null;
  vs_sma50?: number | null;
  /** Distance from the highest of the last 20 sessions, in % (0 at a new high). */
  off_high_20d?: number | null;
  /** Multi-day pattern (a label, not a forecast): see backend/radar/movers.py setup_of. */
  setup?: 'dip_uptrend' | 'falling' | 'stretched' | null;
  /** Extended-hours movers only: when the last pre-market / after-hours trade printed. */
  traded_at?: string | null;
}

/**
 * The latest extended-hours movers scan (radar/extended.py): the last pre-market or after-hours trade of each
 * stock against its last regular close. In these rows `day_volume` / `dollar_volume` are what traded in the
 * window (largest movers only), `rvol` is always null and there is no multi-day context. Display only.
 */
export interface RadarExtended {
  /** pre: before the open of `session`; post: after its close. */
  phase: 'pre' | 'post';
  session: string;
  /** The session whose close the moves are measured from. */
  ref_day: string;
  as_of: string;
  status: 'ok' | 'degraded' | 'error';
  message?: string;
  movers: RadarMover[];
  counts?: { scanned: number; traded: number; with_volume: number };
}

/** Names the per-sector cap kept off the radar (never members). */
export interface RadarSectorBanner {
  sector: string;
  direction: RadarDirection;
  /** How many names were held back beyond the cap. */
  count: number | null;
  tickers: string[];
}

export interface RadarHealth {
  ticks_today: number | null;
  ticks_skipped: number | null;
  last_tick_ms: number | null;
  loop_run_id: string | null;
  loop_started_at: string | null;
  /** Earlier scans delivered late (always 0 in Vela; kept for schema parity). */
  published_late: number | null;
}

export interface RadarState {
  schema: 1;
  generated_at: string | null;
  tick_id: string;
  last_bar: string | null;
  status: RadarScanStatus;
  /** Scanner's own sentence for degraded / no_data / error scans; shown as is. */
  message: string;
  session: RadarSession;
  /** Expected start of the next scan (5-minute boundary + 50 s). */
  next_tick_at: string | null;
  params_version: string;
  source: RadarSource;
  market: RadarMarket;
  counts: RadarCounts;
  members: RadarMember[];
  heating: RadarHeating[];
  /** Current session, newest first, ≤ 30. A closed heartbeat keeps the last session's exits. */
  recent_exits: RadarExit[];
  sector_banners: RadarSectorBanner[];
  /** Trending today, active first (absent on older snapshots). */
  trending?: RadarTrend[];
  /** Largest plain percentage moves of the last scan (absent on older snapshots), as of `movers_as_of`. */
  movers?: RadarMover[];
  movers_as_of?: string | null;
  health: RadarHealth;
  disclaimer: string;
  /** The scan sensitivity these results were computed with (absent on older snapshots). */
  sensitivity?: RadarSensitivity;
}

/** At-the-money call of the chosen expiry (radar/options.py). MarketData (real-time) or Yahoo (delayed) quotes. */
export interface RadarOptionAtm {
  strike: number;
  bid: number | null;
  ask: number | null;
  mid: number | null;
  /** Bid-ask spread in % of mid. */
  spread_pct: number | null;
  volume: number;
  oi: number;
  iv_pct: number | null;
  /** Stock move needed by expiry to break even when buying at the ask, in %. */
  breakeven_pct: number | null;
  contract: string | null;
}

export type RadarOptionLiquidity = 'good' | 'fair' | 'thin' | 'none';

/** Option-chain and liquidity metrics of one radar name, refreshed after each scan. */
/** One at-the-money contract of the swing expiry: `cost_usd` is mid x 100 (the ask when there is no bid). */
export interface RadarSwingQuote {
  strike: number;
  bid: number | null;
  ask: number | null;
  mid: number | null;
  cost_usd: number;
}

export interface RadarOptionMetrics {
  as_of: string;
  /** The first expiry 2 weeks to a month out and what one at-the-money contract costs (absent on older rows). */
  swing?: { expiry: string; dte: number; call: RadarSwingQuote | null; put: RadarSwingQuote | null } | null;
  price: number | null;
  /** Typical daily dollar volume of the stock (20-day median). */
  adv_usd: number | null;
  /** Realised volatility, annualised %, from daily closes. */
  hv_pct: number | null;
  has_options: boolean;
  weeklies: boolean;
  earnings_date: string | null;
  earnings_estimate: boolean | null;
  days_to_earnings: number | null;
  /** First expiry at least 7 days out. */
  expiry: string | null;
  dte: number | null;
  earnings_before_expiry: boolean | null;
  atm: RadarOptionAtm | null;
  /** Calls with strikes within ±10% of the price: open interest and volume today. */
  ntm_call_oi: number | null;
  ntm_call_volume: number | null;
  call_volume: number | null;
  put_volume: number | null;
  put_call_volume: number | null;
  iv_pct: number | null;
  iv_hv: number | null;
  /** One-standard-deviation move by expiry implied by the ATM IV, in %. */
  expected_move_pct: number | null;
  liquidity: RadarOptionLiquidity;
  // ── IV visibility ──
  /** ATM IV of the first expiry ~30 days out, and front / 30-day ratio (> 1.2: an event priced this week). */
  iv_30d_pct?: number | null;
  iv_30d_expiry?: string | null;
  term_ratio?: number | null;
  /** Dollar change of one ATM contract for a 1-point IV move. */
  vega_per_pt_usd?: number | null;
  /** The day's first IV reading (same front expiry) and the change since. */
  iv_first?: { day: string; expiry: string | null; pct: number; at: string } | null;
  iv_change_pts?: number | null;
  iv_change_pct?: number | null;
  iv_risk?: RadarIvRisk;
  /** Clean IV (call/put average, two-sided quotes) behind the IV cost score. */
  iv_clean?: { iv30_pct: number | null; front_pct: number; front_dte: number } | null;
  iv_score?: IvScore | null;
  // ── market context (FMP) ──
  catalysts?: RadarCatalyst[];
  earnings_time?: string | null;
  last_earnings_date?: string | null;
  last_earnings_time?: string | null;
  float?: { shares: number | null; free_pct: number | null; low: boolean } | null;
  context_source?: string;
  /** Both sides of the expiry, same shape: up moves trade calls, down moves trade puts. */
  sides?: { call: RadarOptionSide | null; put: RadarOptionSide | null };
  // ── quote source (absent on rows written before MarketData) ──
  /** Who served the chain: MarketData (real-time) or Yahoo (about 15 minutes delayed). */
  source?: 'marketdata' | 'yahoo';
  /** Yahoo always; MarketData when its chain was more than 5 minutes old. */
  delayed?: boolean;
  /** Age of the MarketData chain: its receipt time minus its newest `updated` stamp, seconds (floored at 0). */
  quote_age_s?: number | null;
  /** How MarketData was read: cached (a stored copy, stated seconds to minutes old) or live. Absent before 2026-12-05. */
  quote_mode?: 'cached' | 'live' | null;
  /** The raw times behind quote_age_s (backend radar/marketdata.py quote_stamp; epoch seconds). */
  quote_stamp?: RadarQuoteStamp | null;
  /** Yahoo served this row although MarketData is on, and why (`fallback_reason`). */
  fallback?: boolean;
  fallback_reason?: string | null;
}

export interface RadarQuoteStamp {
  received_at: number;
  server_date: number | null;
  updated_min: number | null;
  updated_max: number | null;
  updated_distinct: number | null;
  contracts: number | null;
  age_s: number | null;
  /** Seconds the `updated` stamp was later than the receipt (clock skew or a serve-time stamp), else null. */
  ahead_s: number | null;
}

/** MarketData option feed of the radar's option refresh (`GET /api/radar` `option_feed`; null without a token). */
export interface RadarOptionFeed {
  enabled: boolean;
  mode: 'cached' | 'live';
  /** When MarketData's daily credit counter resets (09:30 ET). */
  reset_at: string | null;
  daily_cap: number;
  /** X-Api-Ratelimit-Remaining / -Limit of the account (null until a paid answer reports them). */
  remaining: number | null;
  limit: number | null;
  /** Credits the radar may still use today (the lower of the cap and the account's remaining). */
  left: number;
  disabled: string | null;
  exhausted: boolean;
  blocked_until: string | null;
  day: {
    credits_used: number;
    requests: number;
    by_source: Record<string, number>;
    fallbacks: Record<string, number>;
    /** Readings whose `updated` was later than our receipt time (absent on older documents). */
    stamp_ahead?: number;
  };
  last: {
    at: string;
    tickers: number;
    by_source: Record<string, number>;
    credits_used: number;
    requests: number;
    cache_hits: number;
    cache_misses: number;
    live: number;
    delayed: number;
    fallbacks: Record<string, number>;
  } | null;
  /** The fast refreshes between scans (radar names only, MarketData cache only); absent on older documents. */
  fast?: RadarFastRefresh | null;
  /** Today's (ET) quote-age histogram of the MarketData rows (backend radar/quote_ages.py). */
  quote_ages?: RadarQuoteAges | null;
  /** The MarketData-vs-Yahoo source study (backend radar/shadow.py; findings from `python -m radar.source_compare`). */
  source_study?: RadarSourceStudy | null;
}

/** Bucket summary of quote ages: percentiles are bucket upper bounds in seconds (null: past the last bucket). */
export interface RadarQuoteAgeSummary {
  n: number;
  unknown: number;
  median_le_s: number | null;
  p90_le_s: number | null;
  over_last_edge: boolean;
  max_s: number | null;
  /** Readings whose `updated` stamp was later than the receipt (their age floored at 0). */
  ahead?: number;
  /** Readings whose chain carried one `updated` value for every contract / several. */
  one_stamp?: number;
  many_stamps?: number;
  /** Every age of the day is 2 s or less (10+ readings): the stamp follows the read, not the quote. */
  within_2s?: boolean;
}

export interface RadarQuoteAges {
  /** ET date the counts belong to (starts over each day). */
  day: string;
  /** "receipt": age = receipt time minus `updated`. Absent: the old measurement (refresh start, clamped: always 0). */
  basis?: 'receipt';
  edges: number[];
  full: { n: number; summary: RadarQuoteAgeSummary };
  fast: { n: number; summary: RadarQuoteAgeSummary };
  /** Rows the full refreshes stored today, by source (marketdata / yahoo). */
  rows: Record<string, number>;
}

export interface RadarSourceStudy {
  enabled: boolean;
  state: 'running' | 'ended' | 'off';
  started: string | null;
  /** Last day of the study (ET date). */
  ends: string | null;
  pairs: number;
  sessions: number;
  last_session: string | null;
  per_refresh: number;
  day?: { date: string; refreshes: number; tried: number; recorded: number; failed: number; no_quotes: number;
    not_started: number; cut_short: number; yahoo_requests: number };
}

/** One ticker of the fast price overlay: the latest FMP quote and the moves computed from it. */
export interface RadarLiveRow {
  price: number;
  at: string;
  chg_day_pct: number | null;
  /** Members only: raw price change since the entry price (not direction-adjusted). */
  since_entry_pct: number | null;
  /** Move against the stored price ~2 / ~4 minutes earlier; null (a dash) without a reference in the window. */
  chg_2m_pct: number | null;
  chg_4m_pct: number | null;
}

/** `GET /api/radar` `fast_quotes`: refreshed ~every 2 minutes between scans; rows age out after `max_age_s`. */
export interface RadarFastQuotes {
  at: string | null;
  age_s: number | null;
  source: string | null;
  max_age_s: number;
  rows: Record<string, RadarLiveRow>;
}

/** `option_feed.fast`: the switch and cadence, today's totals and the last fast refresh. */
export interface RadarFastRefresh {
  enabled: boolean;
  interval_s: number | null;
  maxage_min: number;
  /** Fast refreshes stop when the radar's credits left fall to this. */
  floor: number;
  day?: { runs: number; credits_used: number; updated: number; kept: number };
  last?: {
    at: string;
    tickers: number;
    updated: number;
    kept: number;
    /** Why rows were kept: cache_miss, not_newer, yahoo_row, no_row_today, ... */
    kept_reasons: Record<string, number>;
    credits_used: number;
    requests: number;
    cache_hits: number;
    cache_misses: number;
    duration_ms: number | null;
  };
}

/** One side (calls or puts) of the chosen expiry: the at-the-money contract and near-the-money liquidity. */
export interface RadarOptionSide {
  atm: RadarOptionAtm & {
    delta: number | null;
    /** Time decay of one contract, $ per calendar day (negative). */
    theta_day_usd: number | null;
    /** Time decay per day as % of the contract's mid price. */
    theta_pct: number | null;
    /** Stock move (%) needed just to pay the bid-ask spread. */
    spread_move_pct: number | null;
  };
  ntm_oi: number;
  ntm_volume: number;
  liquidity: RadarOptionLiquidity;
}

export type RadarIvRiskLevel = 'crushing' | 'high' | 'elevated' | 'normal';

export interface RadarIvRisk {
  level: RadarIvRiskLevel;
  label: string;
  /** Plain-language reasons, most serious first. */
  reasons: string[];
}

/** One item that can explain the move (newest company-issued and analyst items first). */
export interface RadarCatalyst {
  kind: '8-K' | 'press' | 'analyst' | 'news';
  title: string;
  at: string;
  source: string;
  url: string | null;
}

/** Scan sensitivity in effect (`state.sensitivity`) or saved (GET /api/radar/settings `saved`). */
export interface RadarSensitivity {
  levels: Record<string, number>;
  default: number;
  calibrated: boolean;
  entry: {
    z15: number;
    z30: number;
    move30_pct: number;
    rvol15: number;
    day_rvol: number;
    day_z: number;
    cutoff_et: string;
    cutoff_min_before_close: number;
  };
  exit: {
    reversal_z15: number;
    giveback_pct: number;
    soft_fails: number;
    fade_z30: number;
    fade_z15: number;
    dry_rvol: number;
    stall_min: number;
    stall_z30: number;
    min_dwell_min: number;
  };
}

export interface RadarDial {
  key: string;
  label: string;
  left: string;
  right: string;
  hint: string;
  notches: { level: number; text: string }[];
}

/** `GET /api/radar/settings`. */
export interface RadarSettings {
  saved: RadarSensitivity;
  dials: RadarDial[];
  updated_at: string | null;
  updated_by: string | null;
}

/** The latest "Scan now" request (POST /api/radar/scan), as the worker left it. */
export interface RadarScanRequest {
  id: string;
  /** "rebuild": recompute of the session after a sensitivity change. */
  kind?: 'rebuild' | null;
  status: 'pending' | 'running' | 'done' | 'refused' | 'error';
  requested_at: string;
  requested_by?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  tick_id?: string | null;
  message?: string | null;
  result?: {
    status?: string | null;
    members?: number | null;
    entered?: string[] | null;
    exited?: string[] | null;
    duration_ms?: number | null;
  } | null;
}

/** `GET /api/radar` once the radar has written a snapshot. */
/** The backend's own MarketData usage for the on-demand menus (`GET /api/radar` `ondemand_feed`; null without a token). */
export interface OnDemandFeed {
  enabled: boolean;
  reset_at: string | null;
  daily_allowance: number;
  left: number;
  remaining: number | null;
  limit: number | null;
  disabled: string | null;
  exhausted: boolean;
  blocked_until: string | null;
  day: {
    credits_used: number;
    requests: number;
    /** Credits by menu: options_lab, strikes, watchlist_strikes, research, positions, pnl_snapshot,
     *  exit_watch, engine_contracts. */
    by_consumer: Record<string, number>;
    served: Record<string, { marketdata?: number; yahoo?: number }>;
    fallbacks: Record<string, number>;
  };
  last: { at: string; consumer: string; ticker: string; source: string; credits: number; reason: string | null } | null;
  last_error: { at: string; consumer: string; ticker: string; reason: string } | null;
}

export interface RadarSnapshot extends RadarState {
  /** Server-side check: session open and no scan for more than RUNTIME.stale_warning_min. */
  stale: boolean;
  /** Option metrics of the members and warming-up names, by ticker (missing until fetched). */
  options?: Record<string, RadarOptionMetrics>;
  scan_request?: RadarScanRequest | null;
  /** Pre-market / after-hours movers (null until the first extended-hours scan; absent on older backends). */
  extended?: RadarExtended | null;
  /** MarketData option feed: sources, credits and fallbacks of the option refresh (null: Yahoo only). */
  option_feed?: RadarOptionFeed | null;
  /** Fast price overlay between scans (backend radar/live.py; display only, never in verdicts or filters). */
  fast_quotes?: RadarFastQuotes | null;
  /** The backend's on-demand MarketData usage (Options Lab, strikes, Research, positions). */
  ondemand_feed?: OnDemandFeed | null;
}

/** One stay on the radar that has ended (`GET /api/radar/history`). */
export interface RadarTrip {
  ticker: string;
  direction: RadarDirection;
  session: string;
  episode: number | null;
  entered_at: string | null;
  entry_price: number | null;
  entry_detail: string | null;
  entry_intensity: number | null;
  late: boolean;
  exited_at: string;
  exit_price: number | null;
  held_min: number | null;
  move_since_entry_pct: number | null;
  exit_reason: RadarExitReason | string;
  exit_detail: string | null;
}

export interface RadarHistory {
  days: number;
  ticker: string | null;
  trips: RadarTrip[];
}

/** One member / heating row of `GET /api/radar/ticker/{ticker}`. */
export interface RadarTickRow {
  tick: string;
  role: 'member' | 'heating';
  state: string;
  price: number | null;
  move_since_entry_pct: number | null;
}

/** `GET /api/radar` before the radar has written anything (still a 200). */
export interface RadarNoData {
  status: 'no_data';
  schema?: undefined;
  tick_id?: undefined;
  stale?: boolean;
  message?: string;
  scan_request?: RadarScanRequest | null;
}

export type RadarResponse = RadarSnapshot | RadarNoData;

// ── Quant layer (/api/quant, backend/api/quant_routes.py). Volatilities are annualised fractions (0.28 = 28%).

export type QuantReading = 'rich' | 'fair' | 'cheap' | 'insufficient history' | 'not comparable' | 'no implied vol';
export type QuantReadingBasis = 'own_history' | 'cross_section' | 'earnings_in_horizon' | 'pinned_price' | 'none';
export type QuantIvSource = 'chain_cm30' | 'radar_iv30' | 'options_snapshot_atm';
export type QuantJob = 'bars' | 'chains' | 'forecast';

export interface QuantVolFields {
  price: number | null;
  forecast_vol: number | null;
  realized_vol_21d: number | null;
  implied_vol_30d: number | null;
  iv_source: QuantIvSource | string | null;
  /** implied_vol_30d / forecast_vol. */
  iv_to_forecast: number | null;
  /** Percentile (0..1) of the ratio in its reference; null unless rich / fair / cheap. */
  ratio_pctl: number | null;
  reading: QuantReading | string;
  reading_basis: QuantReadingBasis | string | null;
  earnings_in_horizon: boolean;
  earnings_date: string | null;
  flags: string[] | null;
}

export interface QuantVolRow extends QuantVolFields {
  ticker: string;
  sector: string | null;
}

export interface QuantVolResponse {
  as_of: string | null;
  model_version: string | null;
  disclaimer: string;
  rows: QuantVolRow[];
}

export interface QuantVolHistoryRow extends QuantVolFields {
  as_of: string;
}

export interface QuantVolHistory {
  ticker: string;
  sector: string | null;
  model_version: string | null;
  disclaimer: string;
  rows: QuantVolHistoryRow[];
}

export interface QuantJobRun {
  status: string | null;
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number | null;
  error_message: string | null;
  result: Record<string, unknown> | null;
}

export interface QuantModelScore {
  qlike: number;
  rmse_vol: number;
  qlike_vs_trailing?: number;
  nw_t_vs_trailing?: number;
  ticker_win_share?: number | null;
}

export interface QuantEvaluation {
  created_at: string | null;
  model: string | null;
  version: string | null;
  window_start: string | null;
  window_end: string | null;
  n_obs: number | null;
  n_tickers: number | null;
  days: number | null;
  data_source: string | null;
  models: Record<string, QuantModelScore> | null;
  best_har: string | null;
  /** Best HAR variant vs trailing_21d. better_significant: lower QLIKE and Newey-West t < -2;
   *  lower_not_significant: lower QLIKE, t not below -2; not_better: QLIKE not lower. Absent from older backends. */
  har_verdict?: QuantVerdict | null;
  /** True only for better_significant (before 2026-11-27 it meant "lower QLIKE", significant or not). */
  har_beats_trailing: boolean | null;
  har_lower_qlike?: boolean | null;
  har_t_vs_trailing?: number | null;
  /** The long-run mean (a naive baseline) has a lower QLIKE than the best HAR variant. */
  long_run_beats_har?: boolean | null;
  /** Data-cleaning rules of the estimator and what they removed (null for scorecards recorded before them). */
  cleaning?: QuantCleaning | null;
  estimator_to_close_close: number | null;
}

export type QuantVerdict = 'better_significant' | 'lower_not_significant' | 'not_better';

export interface QuantCleaning {
  rules: string[];
  /** No-trade bars made missing (the har-gk-2 rule) and the tickers they were in. */
  bars_removed: number;
  tickers_affected: number;
  adj_missing_rows: number;
  /** Out-of-sample ticker-days dropped by all rules together (every model alike). */
  oos_ticker_days_removed?: number;
  /** Per rule since har-gk-3 (backend/quant/evaluate.py cleaning_report). */
  by_rule?: {
    no_trade_missing?: { bars_removed: number; tickers: number; oos_ticker_days_removed?: number };
    gaps?: { sessions_inserted: number; bars_removed: number; tickers: number; oos_ticker_days_removed?: number };
    splits?: {
      repaired: number;
      adj_only: number;
      adj_confirmed: number;
      ambiguous_missing: number;
      left: number;
      special_dividends: number;
      tickers: number;
      events: Record<string, { date: string; kind: string; ratio: number | null }[]>;
      oos_ticker_days_removed?: number;
    };
    shell?: {
      bars_removed: number;
      tickers: number;
      first_usable: Record<string, { shell_last: string; first_usable: string | null }>;
      oos_ticker_days_removed?: number;
    };
  };
}

export interface QuantStatus {
  model: { name: string; version: string; horizon: number; pooled: boolean };
  bars: { tickers: number; first_date: string | null; last_date: string | null; rows: number };
  chains: {
    tickers: number;
    days_collected: number;
    first_date: string | null;
    last_date: string | null;
    rows: number;
    tickers_last_day: number;
  };
  forecasts: { tickers: number; days: number; first_date: string | null; last_date: string | null };
  jobs: Record<QuantJob, QuantJobRun | null>;
  running: Record<QuantJob, boolean>;
  evaluation: QuantEvaluation | null;
  model_runs: Record<string, number>;
  disclaimer: string;
}
