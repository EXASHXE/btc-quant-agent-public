export type ThemeMode = 'dark' | 'light';
export type DomainTab = 'account' | 'market' | 'opportunities' | 'ops';
export type LedgerTab = 'positions' | 'open_orders' | 'order_history' | 'fills';
export type PeriodKey = '1D' | '7D' | '30D' | '90D' | 'ALL';
export type CurveMetric = 'equity' | 'cum_pnl' | 'drawdown' | 'fee_funding';
export type DisplayCurrency = 'USDT' | 'USD' | 'BTC';
export type RoiBasis = 'margin' | 'notional';
export type FrameKey = '1d' | '4h' | '1h' | '15m' | '5m';
export type FreshnessStatus = 'AVAILABLE' | 'STALE' | 'UNAVAILABLE' | 'REVOKED';

export const UNIVERSE_SYMBOLS = [
  'BTCUSDT',
  'ETHUSDT',
  'SOLUSDT',
  'HYPEUSDT',
  'LINKUSDT',
] as const;
export type UniverseSymbol = (typeof UNIVERSE_SYMBOLS)[number];

export type ProtectionStatus =
  | 'EXCHANGE_PROTECTED'
  | 'PARTIAL_PROTECTED'
  | 'UNPROTECTED'
  | 'UNKNOWN';

export type OrderCategory = 'NORMAL' | 'ALGO';
export type OrderStatus =
  | 'NEW'
  | 'PARTIALLY_FILLED'
  | 'FILLED'
  | 'CANCELED'
  | 'EXPIRED'
  | 'REJECTED';

export type TradeOrderState =
  | 'DRAFT'
  | 'PREVIEWED'
  | 'CONFIRMED'
  | 'SUBMITTING'
  | 'ACKNOWLEDGED'
  | 'PARTIALLY_FILLED'
  | 'FILLED'
  | 'CANCELED'
  | 'EXPIRED'
  | 'UNKNOWN'
  | 'REJECTED';

export type ManagementActionType =
  | 'CLOSE_POSITION'
  | 'SET_TP_SL'
  | 'AMEND_ORDER'
  | 'CANCEL_ORDER';

export interface TimeSeriesPoint {
  time: number; // UTC seconds for Lightweight Charts
  value: number;
  label?: string;
}

export interface SingleTradePnlPoint {
  time: number;
  realized: number;
  unrealized: number;
  total: number;
}

export interface PriceBar {
  time: number; // UTC seconds
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface FillMarker {
  time: number;
  price: number;
  side: 'BUY' | 'SELL';
  label: string;
  qty: string;
}

export interface TimelineEvent {
  id: string;
  timestamp_ms: number;
  kind: 'FILL' | 'ORDER' | 'PROTECTION' | 'WARNING' | 'SIMULATION';
  title: string;
  detail: string;
  status: string;
}

export interface PositionRecord {
  position_id: string;
  symbol: string;
  side: 'LONG' | 'SHORT';
  off_universe: boolean;
  margin_mode: 'ISOLATED' | 'CROSS';
  leverage: string;
  qty: string;
  notional_usdt: string;
  margin_usdt: string;
  entry_price: string;
  mark_price: string;
  liquidation_price: string | null;
  unrealized_pnl_usdt: string;
  realized_pnl_usdt: string;
  roi_margin_pct: string;
  roi_notional_pct: string;
  sl_price: string | null;
  tp_price: string | null;
  protection_status: ProtectionStatus;
  protection_detail: string;
  fees_usdt: string;
  funding_usdt: string;
  net_pnl_usdt: string;
  mfe_usdt: string | null;
  mae_usdt: string | null;
  opened_at_ms: number;
  updated_at_ms: number;
  duration_label: string;
  history_available: boolean;
  history_unavailable_reason?: string;
  pnl_series: SingleTradePnlPoint[];
  price_bars: PriceBar[];
  fill_markers: FillMarker[];
  timeline: TimelineEvent[];
}

export interface OrderRecord {
  order_id: string;
  client_order_id: string;
  position_id: string | null;
  symbol: string;
  side: 'BUY' | 'SELL';
  category: OrderCategory;
  order_type: 'LIMIT' | 'MARKET' | 'STOP_MARKET' | 'TAKE_PROFIT_MARKET';
  reduce_only: boolean;
  qty: string;
  filled_qty: string;
  price: string | null;
  stop_price: string | null;
  avg_fill_price: string | null;
  status: OrderStatus;
  fee_usdt: string | null;
  realized_pnl_usdt: string | null;
  created_at_ms: number;
  updated_at_ms: number;
  note: string;
  is_round_trip?: boolean;
  round_trip_duration?: string;
  round_trip_mfe_usdt?: string | null;
  round_trip_mae_usdt?: string | null;
  round_trip_funding_usdt?: string | null;
  pnl_series?: SingleTradePnlPoint[];
  price_bars?: PriceBar[];
  fill_markers?: FillMarker[];
  timeline: TimelineEvent[];
}

export interface FillRecord {
  fill_id: string;
  order_id: string;
  position_id: string | null;
  symbol: string;
  side: 'BUY' | 'SELL';
  role: 'MAKER' | 'TAKER';
  qty: string;
  price: string;
  notional_usdt: string;
  fee_usdt: string;
  realized_pnl_usdt: string | null;
  timestamp_ms: number;
}

export interface AccountSummary {
  schema_version: 'INFRA20_V1';
  as_of_ms: number;
  freshness_status: FreshnessStatus;
  source_label: string;
  total_equity_usdt: string;
  available_margin_usdt: string;
  used_margin_usdt: string;
  margin_ratio_pct: string;
  gross_exposure_usdt: string;
  effective_leverage: string;
  today_realized_pnl_usdt: string;
  period_realized_pnl_usdt: Record<PeriodKey, string>;
  period_net_pnl_usdt: Record<PeriodKey, string>;
  period_fees_usdt: Record<PeriodKey, string>;
  period_funding_usdt: Record<PeriodKey, string>;
  period_max_drawdown_pct: Record<PeriodKey, string>;
  fixed_r: {
    per_trade_pct: string;
    per_trade_cap_pct: string;
    per_trade_budget_usdt: string;
    portfolio_pct: string;
    portfolio_cap_pct: string;
    portfolio_budget_usdt: string;
    used_budget_usdt: string;
    remaining_budget_usdt: string;
    utilization_pct: number;
  };
  protection_sources: {
    normal: 'OK' | 'DEGRADED' | 'UNAVAILABLE';
    algo: 'OK' | 'DEGRADED' | 'UNAVAILABLE';
    open_incidents: number;
  };
}

export interface MarketSymbolData {
  symbol: UniverseSymbol;
  opt_in: boolean;
  mark_price: string;
  change_24h_pct: string;
  funding_rate: string;
  open_interest: string;
  spread_bps: string;
  freshness_status: FreshnessStatus;
  as_of_ms: number;
  regimes: Record<FrameKey, 'TREND_UP' | 'TREND_DOWN' | 'RANGE'>;
}

export interface OpportunityRecord {
  episode_id: string;
  revision: number;
  symbol: UniverseSymbol;
  direction: 'LONG' | 'SHORT';
  market_status: 'ELIGIBLE' | 'WATCH' | 'NO_SETUP';
  family: string;
  strategy_id: string;
  freshness_status: FreshnessStatus;
  expiry_ms: number;
  advisory_status: 'UNAVAILABLE' | 'DETERMINISTIC_FALLBACK';
  entry_low: string;
  entry_high: string;
  hard_stop: string;
  targets: { label: string; price: string; fraction: string; net_r: string }[];
  net_rr: string;
  invalidation_note: string;
  fixed_r_default_pct: string;
  precomputed_drafts: Record<
    string,
    {
      qty: string;
      notional_usdt: string;
      est_fee_usdt: string;
      risk_usdt: string;
      plan_sha256: string;
    }
  >;
}

export interface OpsSnapshot {
  as_of_ms: number;
  gates: { key: string; value: string; severity: 'locked' | 'info' }[];
  radar: { status: FreshnessStatus; tick_state: string; cycles: number; last_ms: number };
  guardian: { status: FreshnessStatus; tick_state: string; cycles: number; last_ms: number };
  transport: { wire_failure_rate: string; runs: number; failures: number; window_label: string };
  databases: { name: string; mode: string; size_kb: number; status: FreshnessStatus }[];
  incidents: {
    id: string;
    alert_type: string;
    symbol: string;
    severity: 'WARN' | 'CRITICAL';
    state: 'OPEN' | 'RESOLVED';
    ack_status: 'UNKNOWN' | 'HUMAN_ACK';
    last_seen_ms: number;
    summary: string;
  }[];
  ai_option_c: {
    status: 'UNAVAILABLE';
    reason: string;
    tools_registered: string[];
  };
}

export type DetailSelection =
  | { kind: 'position'; position: PositionRecord }
  | { kind: 'order'; order: OrderRecord }
  | { kind: 'fill'; fill: FillRecord; relatedOrder?: OrderRecord; relatedPosition?: PositionRecord };

export type ManagementTarget =
  | { action: 'CLOSE_POSITION'; position: PositionRecord }
  | { action: 'SET_TP_SL'; position: PositionRecord }
  | { action: 'AMEND_ORDER'; order: OrderRecord; position?: PositionRecord }
  | { action: 'CANCEL_ORDER'; order: OrderRecord; position?: PositionRecord };

export interface SimulationLogEntry {
  id: string;
  intent_id: string;
  revision: number;
  timestamp_ms: number;
  symbol: string;
  action: ManagementActionType;
  summary: string;
  state: TradeOrderState;
  plan_sha256: string;
}
