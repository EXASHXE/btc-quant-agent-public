import { ACCOUNT_SUMMARY, INITIAL_POSITIONS } from '../../data/fixtures';
import type {
  AccountSummary,
  FillRecord,
  OrderRecord,
  PositionRecord,
  SimulationLogEntry,
  TradeOrderState,
} from '../../types/terminal';
import { sumDecimalStrings } from '../../utils/format';

/** Authoritative quant_core/portfolio_risk.py default one-side cost rate: 5 bps fee + 5 bps slippage = 10 bps. */
export const CORE_FEE_BPS = 5;
export const CORE_SLIPPAGE_BPS = 5;
export const CORE_ONE_SIDE_RATE = (CORE_FEE_BPS + CORE_SLIPPAGE_BPS) / 10000; // 0.001
export const CORE_MAX_LEVERAGE_CAP = 5;
export const BASELINE_EQUITY_USDT = Number(ACCOUNT_SUMMARY.total_equity_usdt); // 24860.45

export const SYMBOL_STEP_SIZE: Record<string, number> = {
  BTCUSDT: 0.001,
  ETHUSDT: 0.001,
  SOLUSDT: 0.01,
  HYPEUSDT: 0.1,
  LINKUSDT: 0.1,
  XRPUSDT: 0.1,
};

export interface TpTargetConfig {
  id: string;
  orderId?: string;
  price: string;
  allocPct: string;
  qty?: string;
}

export interface SimOrderRecord extends OrderRecord {
  protection_role?: 'SL' | 'TP';
  target_index?: number;
  alloc_pct?: string;
  lifecycle_state?: TradeOrderState;
}

export type StopRiskStatus = 'BOUNDED' | 'UNPROTECTED' | 'PARTIAL_COVERAGE' | 'STOP_BREACHED';

export interface DerivedPosition extends PositionRecord {
  sl_order_id: string | null;
  sl_covered_qty: string;
  tp_targets: TpTargetConfig[];
  gross_pnl_usdt: string; // realized + unrealized (pre-fee/funding)
  active_close_orders: SimOrderRecord[];
  /** Authoritative Core stop-distance risk: abs(qty) * (abs(mark - worst_sl) + worst_sl * one_side_rate). Null if unprotected/breached/partial. */
  stop_risk_usdt: string | null;
  stop_risk_status: StopRiskStatus;
  stop_distance_pct: string | null;
}

export type FixedRBudgetStatus = 'COMPLETE' | 'PENDING_ORDER_UNPROTECTED' | 'UNPROTECTED_BLOCKED';

export interface DerivedFixedR {
  per_trade_pct: string;
  per_trade_cap_pct: string;
  per_trade_budget_usdt: string;
  portfolio_pct: string;
  portfolio_cap_pct: string;
  portfolio_budget_usdt: string;
  /** Exact stop-distance risk across fully stop-protected positions (with 10 bps cost buffer). */
  known_stop_risk_usdt: string;
  /** Alias preserved for backwards compatibility with AccountSummary shape; equals known_stop_risk_usdt. */
  used_budget_usdt: string;
  /** Remaining portfolio risk headroom: ONLY non-null when ALL open positions have valid bounded stops! */
  remaining_budget_usdt: string | null;
  /** Known stop-risk utilization against portfolio 6% ceiling (for bounded portion). */
  utilization_pct: number;
  budget_status: FixedRBudgetStatus;
  unprotected_risk_symbols: string[];
  pending_unprotected_orders: SimOrderRecord[];
  methodology_label: string;
}

export interface OpsIncident {
  id: string;
  alert_type: string;
  symbol: string;
  severity: 'WARN' | 'CRITICAL';
  state: 'OPEN' | 'RESOLVED';
  ack_status: 'UNKNOWN' | 'HUMAN_ACK';
  last_seen_ms: number;
  summary: string;
}

export interface DerivedAccount extends Omit<AccountSummary, 'fixed_r'> {
  wallet_balance_usdt: string;
  total_unrealized_pnl_usdt: string;
  sim_realized_delta_usdt: string;
  sim_fees_delta_usdt: string;
  has_sim_mutations: boolean;
  protected_count: number;
  unprotected_positions: DerivedPosition[];
  active_incidents: OpsIncident[];
  fixed_r: DerivedFixedR;
}

export interface DynamicOpportunitySizing {
  status: 'OK' | 'WATCH_PREVIEW_ONLY' | 'BLOCKED_NO_SETUP' | 'BUDGET_EXHAUSTED';
  entry_ref_price: string;
  stop_price: string;
  stop_distance_pct: string;
  risk_tier_pct: string;
  tier_budget_usdt: string;
  qty: string;
  notional_usdt: string;
  actual_risk_usdt: string;
  est_fee_usdt: string;
  est_margin_usdt: string;
  post_trade_leverage: string;
  binding_constraint: 'PER_TRADE_RISK_BUDGET' | 'PORTFOLIO_RISK_BUDGET' | 'AVAILABLE_MARGIN' | 'LEVERAGE_CAP';
  plan_sha256: string;
  equity_basis_usdt: string;
  is_live_recomputed: boolean;
  portfolio_gate_status: FixedRBudgetStatus;
  portfolio_gate_note: string;
}

export interface SimState {
  rawPositions: PositionRecord[];
  openOrders: SimOrderRecord[];
  orderHistory: SimOrderRecord[];
  fills: FillRecord[];
  simLogs: SimulationLogEntry[];
  simRealizedDelta: number;
  simFeesDelta: number;
  seenIdempotencyKeys: Record<string, { orderId: string; state: TradeOrderState }>;
  nextSeq: number;
}

export const INITIAL_UNREALIZED = Number(
  sumDecimalStrings(INITIAL_POSITIONS.map((p) => p.unrealized_pnl_usdt)) ?? '757.15'
);
export const BASE_WALLET_CASH = Number((BASELINE_EQUITY_USDT - INITIAL_UNREALIZED).toFixed(2)); // 24103.30

export function qtyDecimals(qtyStr: string): number {
  return Math.max(1, (qtyStr.split('.')[1] || '').length);
}

export function stepDecimals(step: number): number {
  const s = String(step);
  return s.includes('.') ? s.split('.')[1].length : 0;
}

export function floorToStep(value: number, step: number): number {
  if (!Number.isFinite(value) || value <= 0) return 0;
  const steps = Math.floor((value + 1e-12) / step);
  return Number((steps * step).toFixed(stepDecimals(step)));
}

export function fmtQty(val: number, dp: number): string {
  return Number(Math.max(0, val).toFixed(dp)).toFixed(dp);
}

export function fmtMoney2(val: number): string {
  const clean = Math.abs(val) < 0.005 ? 0 : val;
  return clean.toFixed(2);
}
