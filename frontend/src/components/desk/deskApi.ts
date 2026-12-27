import api from '../../utils/api';

export interface MoneyRules {
  account_size: number | null;
  option_money: number | null;
  option_money_at: string | null;
  stop_below: number | null;
  max_loss_pct: number;
  max_open: number;
  max_gap_pct: number;
  order_fee: number;
  value_fee_pct: number;
}

export interface TradeSums {
  trades: number;
  money: number;
  fees: number;
  result: number;
  /** The same money in the S&P 500 fund on the same days; null when its prices are missing. */
  fund: number | null;
}

export interface CurvePoint {
  date: string;
  you: number;
  fund: number;
}

export interface ScoreGroup {
  closed: TradeSums;
  open: TradeSums;
  verdict: {
    state: 'too_few' | 'not_clear' | 'ahead' | 'behind';
    trades: number;
    needed: number;
    low: number | null;
    high: number | null;
    average?: number;
  };
  curve: CurvePoint[];
  wins: number;
  average_win: number | null;
  average_loss: number | null;
  without_best: number | null;
  /** Trades left out: no premium or no price saved. */
  incomplete: number;
  since: string | null;
}

export interface OptionCash {
  saved: number;
  result_since: number;
  now: number;
  in_open_trades: number;
  free: number;
  stopped: boolean;
}

export interface ScoreboardData {
  options: ScoreGroup;
  stocks: ScoreGroup;
  cash: OptionCash | null;
  rules: MoneyRules;
  open_options: number;
  fund_as_of: string | null;
}

export interface ContractRow {
  strike: number;
  bid: number;
  ask: number;
}

export interface ContractExpiry {
  expiry: string;
  days: number;
  calls: ContractRow[];
  puts: ContractRow[];
  earnings_before: boolean;
}

export interface ContractList {
  ticker: string;
  spot: number;
  expiries: ContractExpiry[];
  earnings_date: string | null;
}

export type Side = 'CALL' | 'PUT';
export type CheckLevel = 'ok' | 'warn' | 'stop';

export interface TradeCheckRequest {
  ticker: string;
  side: Side;
  strike: number;
  expiry: string;
  contracts: number;
}

export interface TradeCheckResult extends TradeCheckRequest {
  quote: { bid: number | null; ask: number | null; source: string | null; as_of: string | null; delayed: boolean };
  verdict: CheckLevel;
  checks: { key: string; level: CheckLevel; title: string; detail: string }[];
  numbers: {
    days_left: number;
    spot: number | null;
    cost?: number;
    fees?: number;
    max_loss?: number;
    round_trip?: number;
    round_trip_pct?: number;
    exit_price?: number;
    exit_loss?: number;
    exit_drop_pct?: number;
    break_even?: number;
    break_even_move_pct?: number;
    reach?: { share_pct: number; windows: number; sessions: number };
  };
}

export const getScoreboard = () => api.get<ScoreboardData>('/scoreboard').then((r) => r.data);

export const getContracts = (ticker: string) =>
  api.get<ContractList>(`/trade-check/contracts/${encodeURIComponent(ticker)}`).then((r) => r.data);

export const checkTrade = (body: TradeCheckRequest) =>
  api.post<TradeCheckResult>('/trade-check', body).then((r) => r.data);

/** Link to the trade check with a contract filled in; it runs on arrival. */
export function checkHref(c: { ticker: string; side: Side; strike: number; expiry: string }): string {
  return `/check?${new URLSearchParams({ ticker: c.ticker, side: c.side, strike: String(c.strike), expiry: c.expiry })}`;
}
