import { baseAsset } from './helpers';
import {
  ACCOUNT_SUMMARY,
  FILL_HISTORY,
  FIXTURE_NOW_MS,
  INITIAL_OPEN_ORDERS,
  INITIAL_POSITIONS,
  OPS_SNAPSHOT,
  ORDER_HISTORY,
} from '../data/fixtures';
import type {
  AccountSummary,
  FillRecord,
  OpportunityRecord,
  OrderRecord,
  PeriodKey,
  PositionRecord,
  ProtectionStatus,
  SimulationLogEntry,
  TradeOrderState,
} from '../types/terminal';
import { deterministicDigest, formatPrice, isValidDecimal, sumDecimalStrings } from '../utils/format';

/** Authoritative quant_core/portfolio_risk.py default one-side cost rate: 5 bps fee + 5 bps slippage = 10 bps. */
export const CORE_FEE_BPS = 5;
export const CORE_SLIPPAGE_BPS = 5;
export const CORE_ONE_SIDE_RATE = (CORE_FEE_BPS + CORE_SLIPPAGE_BPS) / 10000; // 0.001
export const CORE_MAX_LEVERAGE_CAP = 5;
export const BASELINE_EQUITY_USDT = Number(ACCOUNT_SUMMARY.total_equity_usdt); // 24860.45

const SYMBOL_STEP_SIZE: Record<string, number> = {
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

const INITIAL_UNREALIZED = Number(
  sumDecimalStrings(INITIAL_POSITIONS.map((p) => p.unrealized_pnl_usdt)) ?? '757.15'
);
const BASE_WALLET_CASH = Number((BASELINE_EQUITY_USDT - INITIAL_UNREALIZED).toFixed(2)); // 24103.30

function qtyDecimals(qtyStr: string): number {
  return Math.max(1, (qtyStr.split('.')[1] || '').length);
}

function stepDecimals(step: number): number {
  const s = String(step);
  return s.includes('.') ? s.split('.')[1].length : 0;
}

function floorToStep(value: number, step: number): number {
  if (!Number.isFinite(value) || value <= 0) return 0;
  const steps = Math.floor((value + 1e-12) / step);
  return Number((steps * step).toFixed(stepDecimals(step)));
}

function fmtQty(val: number, dp: number): string {
  return Number(Math.max(0, val).toFixed(dp)).toFixed(dp);
}

function fmtMoney2(val: number): string {
  const clean = Math.abs(val) < 0.005 ? 0 : val;
  return clean.toFixed(2);
}

/** Seed open orders with complete protection-order symmetry for BTC, ETH, SOL (+ ordinary LINK entry order). */
function buildInitialOpenOrders(): SimOrderRecord[] {
  const base: SimOrderRecord[] = INITIAL_OPEN_ORDERS.map((ord) => {
    if (ord.order_id === 'ORD-20261212-901') {
      return { ...ord, protection_role: 'SL', alloc_pct: '100', lifecycle_state: 'ACKNOWLEDGED' };
    }
    if (ord.order_id === 'ORD-20261212-902') {
      return { ...ord, protection_role: 'TP', target_index: 1, alloc_pct: '100', lifecycle_state: 'ACKNOWLEDGED' };
    }
    if (ord.order_id === 'ORD-20261212-903') {
      return { ...ord, protection_role: 'TP', target_index: 1, alloc_pct: '50', lifecycle_state: 'PARTIALLY_FILLED' };
    }
    return { ...ord, lifecycle_state: 'ACKNOWLEDGED' };
  });

  const ethSl: SimOrderRecord = {
    order_id: 'ORD-20261211-805',
    client_order_id: 'qnt_sl_eth_805',
    position_id: 'POS-20261212-ETH-02',
    symbol: 'ETHUSDT',
    side: 'BUY',
    category: 'ALGO',
    order_type: 'STOP_MARKET',
    reduce_only: true,
    qty: '2.800',
    filled_qty: '0.000',
    price: null,
    stop_price: '3425.00',
    avg_fill_price: null,
    status: 'NEW',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 18 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 18 * 3600 * 1000,
    note: 'ETHUSDT 空仓保护性止损单（条件触发 · 仅减仓）',
    protection_role: 'SL',
    alloc_pct: '100',
    lifecycle_state: 'ACKNOWLEDGED',
    timeline: [
      {
        id: 'ot-805-1',
        timestamp_ms: FIXTURE_NOW_MS - 18 * 3600 * 1000,
        kind: 'PROTECTION',
        title: '条件止损保护已生效',
        detail: '触发价 3,425.00 · 全仓覆盖 2.800 ETH',
        status: 'NEW',
      },
    ],
  };

  const solSl: SimOrderRecord = {
    order_id: 'ORD-20261210-656',
    client_order_id: 'qnt_sl_sol_656',
    position_id: 'POS-20261210-SOL-03',
    symbol: 'SOLUSDT',
    side: 'SELL',
    category: 'ALGO',
    order_type: 'STOP_MARKET',
    reduce_only: true,
    qty: '22.00',
    filled_qty: '0.00',
    price: null,
    stop_price: '209.50',
    avg_fill_price: null,
    status: 'NEW',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 40 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 40 * 3600 * 1000,
    note: 'SOLUSDT 多仓保护性止损单（条件触发 · 仅减仓）',
    protection_role: 'SL',
    alloc_pct: '100',
    lifecycle_state: 'ACKNOWLEDGED',
    timeline: [
      {
        id: 'ot-656-1',
        timestamp_ms: FIXTURE_NOW_MS - 40 * 3600 * 1000,
        kind: 'PROTECTION',
        title: '条件止损保护已生效',
        detail: '触发价 209.50 · 全仓覆盖 22.00 SOL',
        status: 'NEW',
      },
    ],
  };

  return [...base.slice(0, 3), ethSl, solSl, base[3]];
}

export function createInitialSimState(): SimState {
  return {
    rawPositions: INITIAL_POSITIONS.map((p) => ({ ...p, timeline: [...p.timeline] })),
    openOrders: buildInitialOpenOrders(),
    orderHistory: ORDER_HISTORY.map((o) => ({
      ...o,
      lifecycle_state: (o.status === 'NEW' ? 'ACKNOWLEDGED' : o.status) as TradeOrderState,
    })),
    fills: [...FILL_HISTORY],
    simLogs: [],
    simRealizedDelta: 0,
    simFeesDelta: 0,
    seenIdempotencyKeys: {},
    nextSeq: 910,
  };
}

/** Single derived projection: protection & exact Core stop-distance risk ALWAYS derive from openOrders. */
export function derivePositions(state: SimState): DerivedPosition[] {
  return state.rawPositions.map((pos) => {
    const linkedOrders = state.openOrders.filter((o) => o.position_id === pos.position_id);
    const slOrders = linkedOrders.filter(
      (o) =>
        (o.protection_role === 'SL' || (o.category === 'ALGO' && o.order_type === 'STOP_MARKET')) &&
        (o.stop_price ?? o.price) !== null
    );
    const tpOrders = linkedOrders
      .filter(
        (o) =>
          o.protection_role === 'TP' ||
          (o.category === 'ALGO' && o.order_type === 'TAKE_PROFIT_MARKET')
      )
      .sort((a, b) => (a.target_index ?? 99) - (b.target_index ?? 99));

    const activeCloseOrders = linkedOrders.filter(
      (o) => o.reduce_only && !o.protection_role && o.order_type === 'LIMIT'
    );

    const posQty = Math.abs(Number(pos.qty));
    const mark = Number(pos.mark_price);
    const slCoveredNum = slOrders.reduce(
      (acc, o) => acc + Math.max(0, Number(o.qty) - Number(o.filled_qty)),
      0
    );
    const slLevels = slOrders
      .map((o) => Number(o.stop_price ?? o.price))
      .filter((v) => Number.isFinite(v) && v > 0);

    // Core portfolio_risk.py line 813: worst stop = min(levels) for LONG, max(levels) for SHORT
    const worstSlNum =
      slLevels.length > 0
        ? pos.side === 'LONG'
          ? Math.min(...slLevels)
          : Math.max(...slLevels)
        : null;
    const primarySlOrder = slOrders[0] ?? null;
    const slPrice = primarySlOrder ? primarySlOrder.stop_price ?? primarySlOrder.price : null;

    let stopRiskStatus: StopRiskStatus = 'UNPROTECTED';
    let stopRiskUsdt: string | null = null;
    let stopDistancePct: string | null = null;

    if (worstSlNum !== null) {
      const breached = pos.side === 'LONG' ? worstSlNum >= mark : worstSlNum <= mark;
      const fullCoverage = slCoveredNum >= posQty - 1e-6;
      stopDistancePct = (((worstSlNum - mark) / mark) * 100).toFixed(2);
      if (breached) {
        stopRiskStatus = 'STOP_BREACHED';
      } else if (!fullCoverage) {
        stopRiskStatus = 'PARTIAL_COVERAGE';
      } else {
        stopRiskStatus = 'BOUNDED';
        // Exact quant_core/portfolio_risk.py line 814 formula:
        // pos_risk = abs(qty) * (abs(mark - worst_stop) + worst_stop * one_side_rate)
        const riskVal = posQty * (Math.abs(mark - worstSlNum) + worstSlNum * CORE_ONE_SIDE_RATE);
        stopRiskUsdt = fmtMoney2(riskVal);
      }
    }

    const tpTargets: TpTargetConfig[] = tpOrders.map((o) => ({
      id: o.order_id,
      orderId: o.order_id,
      price: o.stop_price ?? o.price ?? '',
      allocPct:
        o.alloc_pct ??
        String(Math.min(100, Math.round((Number(o.qty) / Math.max(1e-9, posQty)) * 100))),
      qty: o.qty,
    }));
    const firstTp = tpTargets[0]?.price || null;

    let protection_status: ProtectionStatus = 'UNPROTECTED';
    let protection_detail = '当前未检出有效止损保护单，风险敞口无边界上限';
    if (stopRiskStatus === 'STOP_BREACHED') {
      protection_status = 'UNPROTECTED';
      protection_detail = `止损价 ${formatPrice(slPrice)} 已越过当前标记价，需立即核查`;
    } else if (stopRiskStatus === 'PARTIAL_COVERAGE') {
      protection_status = 'PARTIAL_PROTECTED';
      protection_detail = `止损仅覆盖 ${fmtQty(slCoveredNum, qtyDecimals(pos.qty))} / ${pos.qty}，剩余仓位无保护`;
    } else if (slPrice && tpTargets.length > 0) {
      protection_status = 'EXCHANGE_PROTECTED';
      protection_detail =
        tpTargets.length > 1
          ? `止损 ${formatPrice(slPrice)}（全仓）· ${tpTargets.length} 档分批止盈已生效`
          : `止损 ${formatPrice(slPrice)} · 止盈 ${formatPrice(firstTp)}（已同步关联委托）`;
    } else if (slPrice) {
      protection_status = 'PARTIAL_PROTECTED';
      protection_detail = `止损 ${formatPrice(slPrice)} 已生效 · 暂未设置止盈目标`;
    } else if (pos.off_universe) {
      protection_status = 'UNKNOWN';
      protection_detail = '观察外持仓 · 未检出止损保护单（阻断净风险余量核算）';
    }

    const grossNum = Number(pos.realized_pnl_usdt) + Number(pos.unrealized_pnl_usdt);
    const netNum = grossNum + Number(pos.fees_usdt) + Number(pos.funding_usdt);

    return {
      ...pos,
      sl_price: slPrice,
      tp_price: firstTp,
      sl_order_id: primarySlOrder?.order_id ?? null,
      sl_covered_qty: fmtQty(slCoveredNum, qtyDecimals(pos.qty)),
      tp_targets: tpTargets,
      protection_status,
      protection_detail,
      gross_pnl_usdt: fmtMoney2(grossNum),
      net_pnl_usdt: fmtMoney2(netNum),
      active_close_orders: activeCloseOrders,
      stop_risk_usdt: stopRiskUsdt,
      stop_risk_status: stopRiskStatus,
      stop_distance_pct: stopDistancePct,
    };
  });
}

/** Single coherent accounting + stop-distance Fixed-R risk projection (aligned with quant_core/portfolio_risk.py). */
export function deriveAccount(state: SimState, positions: DerivedPosition[]): DerivedAccount {
  const totalUnrealizedStr = sumDecimalStrings(positions.map((p) => p.unrealized_pnl_usdt)) ?? '0.00';
  const usedMarginStr = sumDecimalStrings(positions.map((p) => p.margin_usdt)) ?? '0.00';
  const grossExposureStr = sumDecimalStrings(positions.map((p) => p.notional_usdt)) ?? '0.00';

  const totalUnrealizedNum = Number(totalUnrealizedStr);
  const usedMarginNum = Number(usedMarginStr);
  const grossExposureNum = Number(grossExposureStr);

  const walletBalanceNum = BASE_WALLET_CASH + state.simRealizedDelta + state.simFeesDelta;
  const totalEquityNum = walletBalanceNum + totalUnrealizedNum;
  const availableMarginNum = Math.max(0, totalEquityNum - usedMarginNum);
  const marginRatioNum = totalEquityNum > 0 ? (usedMarginNum / totalEquityNum) * 100 : 0;
  const effectiveLevNum = totalEquityNum > 0 ? grossExposureNum / totalEquityNum : 0;

  const todayRealizedNum = Number(ACCOUNT_SUMMARY.today_realized_pnl_usdt) + state.simRealizedDelta;
  const unrealizedChange = totalUnrealizedNum - INITIAL_UNREALIZED;
  const netDelta = state.simRealizedDelta + state.simFeesDelta + unrealizedChange;

  const periods: PeriodKey[] = ['1D', '7D', '30D', '90D', 'ALL'];
  const periodRealized = { ...ACCOUNT_SUMMARY.period_realized_pnl_usdt };
  const periodNet = { ...ACCOUNT_SUMMARY.period_net_pnl_usdt };
  const periodFees = { ...ACCOUNT_SUMMARY.period_fees_usdt };

  for (const p of periods) {
    periodRealized[p] = fmtMoney2(Number(ACCOUNT_SUMMARY.period_realized_pnl_usdt[p]) + state.simRealizedDelta);
    periodNet[p] = fmtMoney2(Number(ACCOUNT_SUMMARY.period_net_pnl_usdt[p]) + netDelta);
    periodFees[p] = fmtMoney2(Number(ACCOUNT_SUMMARY.period_fees_usdt[p]) + state.simFeesDelta);
  }

  // Exact Stop-Distance Fixed-R Risk Budget (Section 4.1 — ZERO notional-proportional estimation!)
  const perTradeBudget = totalEquityNum * 0.02;
  const portfolioBudget = totalEquityNum * 0.06;

  const boundedPositions = positions.filter((p) => p.stop_risk_status === 'BOUNDED' && p.stop_risk_usdt !== null);
  const unprotectedPositions = positions.filter((p) => p.stop_risk_status !== 'BOUNDED');
  const knownStopRiskStr =
    boundedPositions.length > 0
      ? sumDecimalStrings(boundedPositions.map((p) => p.stop_risk_usdt as string)) ?? '0.00'
      : '0.00';
  const knownStopRiskNum = Number(knownStopRiskStr);

  // Detect risk-increasing pending open orders without linked protective stops (Core _assess_pending_exposure_orders)
  const pendingUnprotectedOrders = state.openOrders.filter((o) => {
    if (o.reduce_only || o.protection_role) return false;
    const rem = Number(o.qty) - Number(o.filled_qty);
    if (rem <= 1e-9) return false;
    const hasStopForSym = state.openOrders.some(
      (s) =>
        s.symbol === o.symbol &&
        (s.protection_role === 'SL' || s.order_type === 'STOP_MARKET') &&
        Number(s.qty) - Number(s.filled_qty) >= rem
    );
    return !hasStopForSym;
  });

  let budgetStatus: FixedRBudgetStatus = 'COMPLETE';
  let remainingBudgetStr: string | null = fmtMoney2(Math.max(0, portfolioBudget - knownStopRiskNum));
  if (unprotectedPositions.length > 0) {
    budgetStatus = 'UNPROTECTED_BLOCKED';
    remainingBudgetStr = null; // Fail closed: missing stop protection NEVER silently invents headroom!
  } else if (pendingUnprotectedOrders.length > 0) {
    budgetStatus = 'PENDING_ORDER_UNPROTECTED';
    remainingBudgetStr = fmtMoney2(Math.max(0, portfolioBudget - knownStopRiskNum));
  }

  const utilizationPct =
    portfolioBudget > 0 ? Math.min(100, Number(((knownStopRiskNum / portfolioBudget) * 100).toFixed(1))) : 0;

  const protectedCount = boundedPositions.length;

  const resolvedBase = OPS_SNAPSHOT.incidents.filter((i) => i.state === 'RESOLVED');
  const liveOpenIncidents: OpsIncident[] = unprotectedPositions.map((pos) => ({
    id: pos.symbol === 'XRPUSDT' ? 'INC-20261212-XRP' : `INC-SIM-${pos.symbol}`,
    alert_type: pos.stop_risk_status === 'PARTIAL_COVERAGE' ? 'STOP_COVERAGE_PARTIAL' : 'STOP_COVERAGE_MISSING',
    symbol: pos.symbol,
    severity: 'WARN',
    state: 'OPEN',
    ack_status: 'UNKNOWN',
    last_seen_ms: pos.updated_at_ms,
    summary: pos.off_universe
      ? `观察外持仓 ${baseAsset(pos.symbol)} (${pos.qty}) 未检出止损保护单；已阻断组合 Fixed-R 净余量核算。`
      : `持仓 ${baseAsset(pos.symbol)} (${pos.qty}) 当前缺少完整有效止损单，请尽快补设。`,
  }));

  const hasSimMutations =
    state.simLogs.length > 0 ||
    Math.abs(state.simRealizedDelta) > 0.001 ||
    Math.abs(state.simFeesDelta) > 0.001;

  return {
    ...ACCOUNT_SUMMARY,
    total_equity_usdt: fmtMoney2(totalEquityNum),
    wallet_balance_usdt: fmtMoney2(walletBalanceNum),
    total_unrealized_pnl_usdt: totalUnrealizedStr,
    available_margin_usdt: fmtMoney2(availableMarginNum),
    used_margin_usdt: usedMarginStr,
    margin_ratio_pct: marginRatioNum.toFixed(2),
    gross_exposure_usdt: grossExposureStr,
    effective_leverage: effectiveLevNum.toFixed(2),
    today_realized_pnl_usdt: fmtMoney2(todayRealizedNum),
    period_realized_pnl_usdt: periodRealized,
    period_net_pnl_usdt: periodNet,
    period_fees_usdt: periodFees,
    sim_realized_delta_usdt: fmtMoney2(state.simRealizedDelta),
    sim_fees_delta_usdt: fmtMoney2(state.simFeesDelta),
    has_sim_mutations: hasSimMutations,
    protected_count: protectedCount,
    unprotected_positions: unprotectedPositions,
    active_incidents: [...liveOpenIncidents, ...resolvedBase],
    fixed_r: {
      per_trade_pct: ACCOUNT_SUMMARY.fixed_r.per_trade_pct,
      per_trade_cap_pct: ACCOUNT_SUMMARY.fixed_r.per_trade_cap_pct,
      per_trade_budget_usdt: fmtMoney2(perTradeBudget),
      portfolio_pct: ACCOUNT_SUMMARY.fixed_r.portfolio_pct,
      portfolio_cap_pct: ACCOUNT_SUMMARY.fixed_r.portfolio_cap_pct,
      portfolio_budget_usdt: fmtMoney2(portfolioBudget),
      known_stop_risk_usdt: knownStopRiskStr,
      used_budget_usdt: knownStopRiskStr,
      remaining_budget_usdt: remainingBudgetStr,
      utilization_pct: utilizationPct,
      budget_status: budgetStatus,
      unprotected_risk_symbols: unprotectedPositions.map((p) => p.symbol),
      pending_unprotected_orders: pendingUnprotectedOrders,
      methodology_label: '止损距离风险 = Σ|数量|×(|标记价-止损价| + 止损价×10bps 费滑点)',
    },
    protection_sources: {
      ...ACCOUNT_SUMMARY.protection_sources,
      open_incidents: liveOpenIncidents.length,
    },
  };
}

/**
 * Dynamic Fixed-R opportunity sizing synchronized with live simulated equity & risk budget (Section 4.2).
 * Implements quant_core/portfolio_risk.py lines 908-975 deterministically as an explicit UI Lab simulation adapter.
 */
export function computeOpportunitySizing(
  opp: OpportunityRecord,
  account: DerivedAccount,
  riskTierPctStr: '2.0' | '3.0' | '4.0'
): DynamicOpportunitySizing | null {
  if (opp.market_status === 'NO_SETUP') return null;

  const equity = Number(account.total_equity_usdt);
  const availMargin = Number(account.available_margin_usdt);
  const grossExp = Number(account.gross_exposure_usdt);
  const entryLow = Number(opp.entry_low);
  const entryHigh = Number(opp.entry_high);
  const entryRef = (entryLow + entryHigh) / 2;
  const stop = Number(opp.hard_stop);
  const stopDist = Math.abs(entryRef - stop);
  const stopDistPct = entryRef > 0 ? (((stop - entryRef) / entryRef) * 100).toFixed(2) : '0.00';

  const tierPct = Number(riskTierPctStr) / 100;
  const tierBudget = equity * tierPct;
  const unitRisk = stopDist + (entryRef + stop) * CORE_ONE_SIDE_RATE;
  const step = SYMBOL_STEP_SIZE[opp.symbol] ?? 0.001;
  const dp = stepDecimals(step);
  const leverage = 4; // B2 standard 4x isolated reference

  // Apply portfolio headroom constraint when complete (and surface fail-closed warning when unprotected)
  let effectiveBudget = tierBudget;
  let riskBinding: DynamicOpportunitySizing['binding_constraint'] = 'PER_TRADE_RISK_BUDGET';
  if (account.fixed_r.budget_status === 'COMPLETE' && account.fixed_r.remaining_budget_usdt !== null) {
    const remPort = Number(account.fixed_r.remaining_budget_usdt);
    if (remPort < effectiveBudget) {
      effectiveBudget = remPort;
      riskBinding = 'PORTFOLIO_RISK_BUDGET';
    }
  }

  const qtyByRisk = unitRisk > 0 ? effectiveBudget / unitRisk : 0;
  const maxNotionalByLev = Math.max(0, equity * CORE_MAX_LEVERAGE_CAP - grossExp);
  const qtyByLev = entryRef > 0 ? maxNotionalByLev / entryRef : 0;
  const marginFactor = 1 / leverage + CORE_ONE_SIDE_RATE;
  const maxNotionalByMargin = availMargin / marginFactor;
  const qtyByMargin = entryRef > 0 ? maxNotionalByMargin / entryRef : 0;

  const candidates: [number, DynamicOpportunitySizing['binding_constraint']][] = [
    [qtyByRisk, riskBinding],
    [qtyByLev, 'LEVERAGE_CAP'],
    [qtyByMargin, 'AVAILABLE_MARGIN'],
  ];
  candidates.sort((a, b) => a[0] - b[0]);
  const [rawQty, binding] = candidates[0];
  const flooredQty = floorToStep(rawQty, step);

  const notional = flooredQty * entryRef;
  const actualRisk = flooredQty * unitRisk;
  const estFee = -(notional * (CORE_FEE_BPS / 10000));
  const estMargin = notional / leverage;
  const postLev = equity > 0 ? (grossExp + notional) / equity : 0;

  const planHash = deterministicDigest(
    `${opp.episode_id}:${opp.revision}:${riskTierPctStr}:${fmtMoney2(equity)}:${fmtQty(flooredQty, dp)}:${opp.hard_stop}`
  ).slice(0, 18);

  let gateNote = `已基于当前模拟权益 ${fmtMoney2(equity)} USDT 与实时组合风控余量动态重算`;
  if (account.fixed_r.budget_status === 'UNPROTECTED_BLOCKED') {
    gateNote = `存在未设止损持仓（${account.fixed_r.unprotected_risk_symbols
      .map((s) => baseAsset(s))
      .join('、')}），权威风控在补设前会阻断新开仓净额核算；下方为按当前模拟权益 ${fmtMoney2(equity)} USDT 的单笔参考试算`;
  } else if (account.fixed_r.budget_status === 'PENDING_ORDER_UNPROTECTED') {
    gateNote = `全部持仓均已保护（含 1 笔未附止损的挂单 ${account.fixed_r.pending_unprotected_orders
      .map((o) => baseAsset(o.symbol))
      .join('、')}）；下方已按当前模拟权益 ${fmtMoney2(equity)} USDT 实时重算`;
  }

  const status: DynamicOpportunitySizing['status'] =
    opp.market_status === 'WATCH'
      ? 'WATCH_PREVIEW_ONLY'
      : flooredQty <= 0
      ? 'BUDGET_EXHAUSTED'
      : 'OK';

  return {
    status,
    entry_ref_price: entryRef.toFixed(opp.entry_low.includes('.') ? opp.entry_low.split('.')[1].length : 2),
    stop_price: opp.hard_stop,
    stop_distance_pct: stopDistPct,
    risk_tier_pct: riskTierPctStr,
    tier_budget_usdt: fmtMoney2(tierBudget),
    qty: fmtQty(flooredQty, dp),
    notional_usdt: fmtMoney2(notional),
    actual_risk_usdt: fmtMoney2(actualRisk),
    est_fee_usdt: fmtMoney2(estFee),
    est_margin_usdt: fmtMoney2(estMargin),
    post_trade_leverage: postLev.toFixed(2),
    binding_constraint: binding,
    plan_sha256: planHash,
    equity_basis_usdt: fmtMoney2(equity),
    is_live_recomputed: Math.abs(equity - BASELINE_EQUITY_USDT) > 0.005 || account.has_sim_mutations,
    portfolio_gate_status: account.fixed_r.budget_status,
    portfolio_gate_note: gateNote,
  };
}

/** Apply an actual simulated fill to an open order and settle position + protection + accounting atomically. */
export function applyOrderFill(
  state: SimState,
  orderId: string,
  fillFractionOfRemaining: number,
  overrideFillPrice?: number
): { next: SimState; fill: FillRecord | null; finalState: TradeOrderState } {
  const ord = state.openOrders.find((o) => o.order_id === orderId);
  if (!ord) return { next: state, fill: null, finalState: 'REJECTED' };
  if (ord.lifecycle_state === 'UNKNOWN') {
    return { next: state, fill: null, finalState: 'UNKNOWN' };
  }

  const dp = qtyDecimals(ord.qty);
  const totalQty = Number(ord.qty);
  const alreadyFilled = Number(ord.filled_qty);
  const remainingOrdQty = Math.max(0, totalQty - alreadyFilled);
  if (remainingOrdQty <= 1e-9) {
    return { next: state, fill: null, finalState: 'FILLED' };
  }

  const targetPos = ord.position_id
    ? state.rawPositions.find((p) => p.position_id === ord.position_id)
    : undefined;

  let fillQty =
    fillFractionOfRemaining >= 0.999
      ? remainingOrdQty
      : Number((remainingOrdQty * fillFractionOfRemaining).toFixed(dp));

  if (ord.reduce_only && targetPos) {
    fillQty = Math.min(fillQty, Number(targetPos.qty));
  }
  if (fillQty <= 1e-9) {
    return { next: state, fill: null, finalState: 'REJECTED' };
  }

  const fillPrice =
    overrideFillPrice ?? Number(ord.price ?? ord.stop_price ?? targetPos?.mark_price ?? '0');
  const now = Date.now();
  const notional = fillQty * fillPrice;
  const isMaker = ord.order_type === 'LIMIT';
  const feeRate = isMaker ? 0.0002 : 0.0005;
  const feeNum = -(notional * feeRate);

  let realizedNum: number | null = null;
  if (targetPos && ord.reduce_only) {
    const entry = Number(targetPos.entry_price);
    const diff = targetPos.side === 'LONG' ? fillPrice - entry : entry - fillPrice;
    realizedNum = diff * fillQty;
  }

  const seq = state.nextSeq + 1;
  const fillId = `FILL-SIM-${seq}`;
  const fill: FillRecord = {
    fill_id: fillId,
    order_id: ord.order_id,
    position_id: ord.position_id,
    symbol: ord.symbol,
    side: ord.side,
    role: isMaker ? 'MAKER' : 'TAKER',
    qty: fmtQty(fillQty, dp),
    price: fillPrice.toFixed(targetPos ? (targetPos.mark_price.split('.')[1] || '').length : 2),
    notional_usdt: fmtMoney2(notional),
    fee_usdt: fmtMoney2(feeNum),
    realized_pnl_usdt: realizedNum !== null ? fmtMoney2(realizedNum) : null,
    timestamp_ms: now,
  };

  const newFilledQty = alreadyFilled + fillQty;
  const isComplete =
    newFilledQty >= totalQty - 1e-9 ||
    (ord.reduce_only && targetPos && fillQty >= Number(targetPos.qty) - 1e-9);
  const newStatus: OrderRecord['status'] = isComplete ? 'FILLED' : 'PARTIALLY_FILLED';
  const finalState: TradeOrderState = isComplete ? 'FILLED' : 'PARTIALLY_FILLED';

  const prevFee = Number(ord.fee_usdt ?? '0');
  const prevRealized = Number(ord.realized_pnl_usdt ?? '0');
  const updatedOrder: SimOrderRecord = {
    ...ord,
    filled_qty: fmtQty(Math.min(totalQty, newFilledQty), dp),
    avg_fill_price: fill.price,
    status: newStatus,
    lifecycle_state: finalState,
    fee_usdt: fmtMoney2(prevFee + feeNum),
    realized_pnl_usdt: realizedNum !== null ? fmtMoney2(prevRealized + realizedNum) : ord.realized_pnl_usdt,
    updated_at_ms: now,
    note: isComplete
      ? `模拟全部成交 (${fmtQty(Math.min(totalQty, newFilledQty), dp)} / ${ord.qty})`
      : `模拟部分成交 (${fmtQty(newFilledQty, dp)} / ${ord.qty})，余量继续挂单`,
    timeline: [
      ...ord.timeline,
      {
        id: `ev-fill-${seq}`,
        timestamp_ms: now,
        kind: 'FILL',
        title: `${isComplete ? '全部成交' : '部分成交'} ${fmtQty(fillQty, dp)} @ ${fill.price}`,
        detail: `手续费 ${fill.fee_usdt} USDT${
          fill.realized_pnl_usdt
            ? ` · 实现盈亏 ${Number(fill.realized_pnl_usdt) >= 0 ? '+' : ''}${fill.realized_pnl_usdt} USDT`
            : ''
        }`,
        status: newStatus,
      },
    ],
  };

  let nextOpenOrders = isComplete
    ? state.openOrders.filter((o) => o.order_id !== ord.order_id)
    : state.openOrders.map((o) => (o.order_id === ord.order_id ? updatedOrder : o));
  let nextHistory = isComplete ? [updatedOrder, ...state.orderHistory] : [...state.orderHistory];

  let nextPositions = [...state.rawPositions];
  if (targetPos && ord.reduce_only) {
    const posDp = qtyDecimals(targetPos.qty);
    const oldPosQty = Number(targetPos.qty);
    const remPosQty = Math.max(0, oldPosQty - fillQty);

    if (remPosQty <= 1e-9) {
      nextPositions = nextPositions.filter((p) => p.position_id !== targetPos.position_id);
      const linkedToCancel = nextOpenOrders.filter((o) => o.position_id === targetPos.position_id);
      nextOpenOrders = nextOpenOrders.filter((o) => o.position_id !== targetPos.position_id);
      const canceledDocs: SimOrderRecord[] = linkedToCancel.map((o) => ({
        ...o,
        status: 'CANCELED',
        lifecycle_state: 'CANCELED',
        updated_at_ms: now,
        note: `${o.note}（持仓已全平，自动撤回关联保护单）`,
        timeline: [
          ...o.timeline,
          {
            id: `ev-autocxl-${seq}-${o.order_id}`,
            timestamp_ms: now,
            kind: 'PROTECTION',
            title: '持仓已全平，关联保护单自动撤销',
            detail: `已成保留 ${o.filled_qty} / ${o.qty}`,
            status: 'CANCELED',
          },
        ],
      }));
      nextHistory = [...canceledDocs, ...nextHistory];
    } else {
      const ratio = remPosQty / oldPosQty;
      const mark = Number(targetPos.mark_price);
      const entry = Number(targetPos.entry_price);
      const newNotional = remPosQty * mark;
      const newMargin = Number(targetPos.margin_usdt) * ratio;
      const newUnrealized = (targetPos.side === 'LONG' ? mark - entry : entry - mark) * remPosQty;
      const newRealized = Number(targetPos.realized_pnl_usdt) + (realizedNum ?? 0);
      const newFees = Number(targetPos.fees_usdt) + feeNum;
      const newNet = newRealized + newUnrealized + newFees + Number(targetPos.funding_usdt);
      const newRoiMargin = newMargin > 0 ? (newUnrealized / newMargin) * 100 : 0;
      const newRoiNotional = newNotional > 0 ? (newUnrealized / newNotional) * 100 : 0;

      nextPositions = nextPositions.map((p) =>
        p.position_id !== targetPos.position_id
          ? p
          : {
              ...p,
              qty: fmtQty(remPosQty, posDp),
              notional_usdt: fmtMoney2(newNotional),
              margin_usdt: fmtMoney2(newMargin),
              unrealized_pnl_usdt: fmtMoney2(newUnrealized),
              realized_pnl_usdt: fmtMoney2(newRealized),
              fees_usdt: fmtMoney2(newFees),
              net_pnl_usdt: fmtMoney2(newNet),
              roi_margin_pct: newRoiMargin.toFixed(2),
              roi_notional_pct: newRoiNotional.toFixed(2),
              updated_at_ms: now,
              timeline: [
                ...p.timeline,
                {
                  id: `ev-posfill-${seq}`,
                  timestamp_ms: now,
                  kind: 'FILL',
                  title: `模拟减仓成交 ${fmtQty(fillQty, posDp)} @ ${fill.price}`,
                  detail: `实现盈亏 ${realizedNum !== null && realizedNum >= 0 ? '+' : ''}${fmtMoney2(
                    realizedNum ?? 0
                  )} USDT · 手续费 ${fill.fee_usdt} · 剩余 ${fmtQty(remPosQty, posDp)}`,
                  status: 'FILLED',
                },
              ],
            }
      );

      nextOpenOrders = nextOpenOrders.map((o) => {
        if (o.position_id !== targetPos.position_id) return o;
        if (o.protection_role === 'SL') {
          return { ...o, qty: fmtQty(remPosQty, posDp), updated_at_ms: now };
        }
        if (o.protection_role === 'TP') {
          const pct = Math.min(100, Number(o.alloc_pct ?? '100')) / 100;
          return { ...o, qty: fmtQty(remPosQty * pct, posDp), updated_at_ms: now };
        }
        return o;
      });
    }
  }

  const logEntry: SimulationLogEntry = {
    id: `log-fill-${seq}`,
    intent_id: ord.client_order_id,
    revision: 1,
    timestamp_ms: now,
    symbol: ord.symbol,
    action: 'CLOSE_POSITION',
    summary: `${baseAsset(ord.symbol)} 模拟${isComplete ? '全部' : '部分'}成交 ${fill.qty} @ ${fill.price}`,
    state: finalState,
    plan_sha256: deterministicDigest(`${ord.order_id}-${fillId}`),
  };

  return {
    next: {
      ...state,
      rawPositions: nextPositions,
      openOrders: nextOpenOrders,
      orderHistory: nextHistory,
      fills: [fill, ...state.fills],
      simLogs: [logEntry, ...state.simLogs],
      simRealizedDelta: state.simRealizedDelta + (realizedNum ?? 0),
      simFeesDelta: state.simFeesDelta + feeNum,
      nextSeq: seq,
    },
    fill,
    finalState,
  };
}

/** Submit Close / Reduce order: LIMIT enters ACKNOWLEDGED (no premature fill); MARKET executes immediate fill. */
export function submitCloseOrder(
  state: SimState,
  params: {
    positionId: string;
    orderType: 'LIMIT' | 'MARKET';
    qty: string;
    limitPrice: string;
    idempotencyKey: string;
  }
): { next: SimState; orderId: string; state: TradeOrderState; duplicate: boolean } {
  const existing = state.seenIdempotencyKeys[params.idempotencyKey];
  if (existing) {
    return { next: state, orderId: existing.orderId, state: existing.state, duplicate: true };
  }

  const pos = state.rawPositions.find((p) => p.position_id === params.positionId);
  if (!pos) {
    return { next: state, orderId: '', state: 'REJECTED', duplicate: false };
  }

  const now = Date.now();
  const seq = state.nextSeq + 1;
  const orderId = `ORD-SIM-${seq}`;
  const dp = qtyDecimals(pos.qty);
  const clampedQty = Math.min(Number(pos.qty), Number(params.qty));
  const qtyFormatted = fmtQty(clampedQty, dp);
  const closeSide: 'BUY' | 'SELL' = pos.side === 'LONG' ? 'SELL' : 'BUY';

  const newOrder: SimOrderRecord = {
    order_id: orderId,
    client_order_id: `qnt_cls_${seq}`,
    position_id: pos.position_id,
    symbol: pos.symbol,
    side: closeSide,
    category: 'NORMAL',
    order_type: params.orderType,
    reduce_only: true,
    qty: qtyFormatted,
    filled_qty: fmtQty(0, dp),
    price: params.orderType === 'LIMIT' ? params.limitPrice : null,
    stop_price: null,
    avg_fill_price: null,
    status: 'NEW',
    lifecycle_state: 'ACKNOWLEDGED',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: now,
    updated_at_ms: now,
    note:
      params.orderType === 'LIMIT'
        ? '模拟限价减仓挂单（已受理，尚未成交 · 仅减仓）'
        : '模拟市价平仓单（即时按标记价成交 · 仅减仓）',
    timeline: [
      {
        id: `ot-${seq}-1`,
        timestamp_ms: now,
        kind: 'ORDER',
        title: `委托已受理 ${closeSide === 'SELL' ? '卖出平多' : '买入平空'} ${qtyFormatted} ${baseAsset(pos.symbol)}`,
        detail:
          params.orderType === 'LIMIT'
            ? `限价 ${params.limitPrice} · 仅减仓 · 等待成交（持仓暂未扣减）`
            : `市价单 · 按当前标记价 ${pos.mark_price} 立即模拟撮合`,
        status: 'NEW',
      },
    ],
  };

  const withOrder: SimState = {
    ...state,
    openOrders: [newOrder, ...state.openOrders],
    nextSeq: seq,
  };

  if (params.orderType === 'MARKET') {
    const filled = applyOrderFill(withOrder, orderId, 1, Number(pos.mark_price));
    return {
      next: {
        ...filled.next,
        seenIdempotencyKeys: {
          ...filled.next.seenIdempotencyKeys,
          [params.idempotencyKey]: { orderId, state: filled.finalState },
        },
      },
      orderId,
      state: filled.finalState,
      duplicate: false,
    };
  }

  const logEntry: SimulationLogEntry = {
    id: `log-ord-${seq}`,
    intent_id: newOrder.client_order_id,
    revision: 1,
    timestamp_ms: now,
    symbol: pos.symbol,
    action: 'CLOSE_POSITION',
    summary: `${baseAsset(pos.symbol)} 挂出限价减仓单 ${qtyFormatted} @ ${params.limitPrice}（等待成交）`,
    state: 'ACKNOWLEDGED',
    plan_sha256: deterministicDigest(params.idempotencyKey),
  };

  return {
    next: {
      ...withOrder,
      simLogs: [logEntry, ...withOrder.simLogs],
      seenIdempotencyKeys: {
        ...withOrder.seenIdempotencyKeys,
        [params.idempotencyKey]: { orderId, state: 'ACKNOWLEDGED' },
      },
    },
    orderId,
    state: 'ACKNOWLEDGED',
    duplicate: false,
  };
}

/** Save 1 SL + N structured TP targets into openOrders as unified protective orders. */
export function savePositionProtection(
  state: SimState,
  params: {
    positionId: string;
    slPrice: string | null;
    tpTargets: TpTargetConfig[];
    idempotencyKey: string;
  }
): { next: SimState; duplicate: boolean } {
  if (state.seenIdempotencyKeys[params.idempotencyKey]) {
    return { next: state, duplicate: true };
  }
  const pos = state.rawPositions.find((p) => p.position_id === params.positionId);
  if (!pos) return { next: state, duplicate: false };

  const now = Date.now();
  const dp = qtyDecimals(pos.qty);
  const posQty = Number(pos.qty);
  const closeSide: 'BUY' | 'SELL' = pos.side === 'LONG' ? 'SELL' : 'BUY';

  const oldProt = state.openOrders.filter(
    (o) => o.position_id === pos.position_id && (o.protection_role === 'SL' || o.protection_role === 'TP')
  );
  const untouchedOrders = state.openOrders.filter(
    (o) => !(o.position_id === pos.position_id && (o.protection_role === 'SL' || o.protection_role === 'TP'))
  );

  let seq = state.nextSeq;
  const newProtOrders: SimOrderRecord[] = [];

  if (params.slPrice && isValidDecimal(params.slPrice)) {
    seq += 1;
    newProtOrders.push({
      order_id: `ORD-SL-${seq}`,
      client_order_id: `qnt_sl_${seq}`,
      position_id: pos.position_id,
      symbol: pos.symbol,
      side: closeSide,
      category: 'ALGO',
      order_type: 'STOP_MARKET',
      reduce_only: true,
      qty: pos.qty,
      filled_qty: fmtQty(0, dp),
      price: null,
      stop_price: params.slPrice.trim(),
      avg_fill_price: null,
      status: 'NEW',
      lifecycle_state: 'ACKNOWLEDGED',
      fee_usdt: null,
      realized_pnl_usdt: null,
      created_at_ms: now,
      updated_at_ms: now,
      note: `${baseAsset(pos.symbol)} 保护性止损单（全仓覆盖 · 仅减仓）`,
      protection_role: 'SL',
      alloc_pct: '100',
      timeline: [
        {
          id: `ot-sl-${seq}`,
          timestamp_ms: now,
          kind: 'PROTECTION',
          title: `保护性止损已设置 @ ${params.slPrice.trim()}`,
          detail: `覆盖全部仓位 ${pos.qty} ${baseAsset(pos.symbol)}`,
          status: 'NEW',
        },
      ],
    });
  }

  const validTps = params.tpTargets.filter((t) => isValidDecimal(t.price) && Number(t.price) > 0);
  validTps.forEach((tp, idx) => {
    seq += 1;
    const allocNum = Math.min(100, Math.max(1, Number(tp.allocPct) || 0));
    const legQty = fmtQty(posQty * (allocNum / 100), dp);
    newProtOrders.push({
      order_id: `ORD-TP${idx + 1}-${seq}`,
      client_order_id: `qnt_tp${idx + 1}_${seq}`,
      position_id: pos.position_id,
      symbol: pos.symbol,
      side: closeSide,
      category: 'ALGO',
      order_type: 'TAKE_PROFIT_MARKET',
      reduce_only: true,
      qty: legQty,
      filled_qty: fmtQty(0, dp),
      price: null,
      stop_price: tp.price.trim(),
      avg_fill_price: null,
      status: 'NEW',
      lifecycle_state: 'ACKNOWLEDGED',
      fee_usdt: null,
      realized_pnl_usdt: null,
      created_at_ms: now + idx + 1,
      updated_at_ms: now + idx + 1,
      note: `${baseAsset(pos.symbol)} 分批止盈 TP${idx + 1}（比例 ${allocNum}% · 仅减仓）`,
      protection_role: 'TP',
      target_index: idx + 1,
      alloc_pct: String(allocNum),
      timeline: [
        {
          id: `ot-tp-${seq}`,
          timestamp_ms: now,
          kind: 'PROTECTION',
          title: `止盈目标 TP${idx + 1} 已设置 @ ${tp.price.trim()} (${allocNum}%)`,
          detail: `触发后减仓 ${legQty} ${baseAsset(pos.symbol)}`,
          status: 'NEW',
        },
      ],
    });
  });

  const archivedOld: SimOrderRecord[] = oldProt.map((o) => ({
    ...o,
    status: 'CANCELED',
    lifecycle_state: 'CANCELED',
    updated_at_ms: now,
    note: `${o.note}（已由新保护方案替换）`,
  }));

  const tpSummary =
    validTps.length > 1
      ? `${validTps.length} 档止盈 (${validTps.map((t) => `${t.price}`).join(' / ')})`
      : validTps.length === 1
      ? `止盈 ${validTps[0].price}`
      : '未设止盈';

  const nextPositions = state.rawPositions.map((p) =>
    p.position_id !== pos.position_id
      ? p
      : {
          ...p,
          updated_at_ms: now,
          timeline: [
            ...p.timeline,
            {
              id: `ev-prot-${seq}`,
              timestamp_ms: now,
              kind: 'PROTECTION' as const,
              title: `保护方案已更新：止损 ${params.slPrice ? formatPrice(params.slPrice) : '未设'} · ${tpSummary}`,
              detail: '关联条件保护单与止损距离风险预算已同步重算',
              status: 'EXCHANGE_PROTECTED',
            },
          ],
        }
  );

  const logEntry: SimulationLogEntry = {
    id: `log-prot-${seq}`,
    intent_id: `sim_tpsl_${seq}`,
    revision: 1,
    timestamp_ms: now,
    symbol: pos.symbol,
    action: 'SET_TP_SL',
    summary: `${baseAsset(pos.symbol)} 保护更新：止损 ${params.slPrice || '未设'} · ${tpSummary}`,
    state: 'ACKNOWLEDGED',
    plan_sha256: deterministicDigest(params.idempotencyKey),
  };

  return {
    next: {
      ...state,
      rawPositions: nextPositions,
      openOrders: [...newProtOrders, ...untouchedOrders],
      orderHistory: [...archivedOld, ...state.orderHistory],
      simLogs: [logEntry, ...state.simLogs],
      seenIdempotencyKeys: {
        ...state.seenIdempotencyKeys,
        [params.idempotencyKey]: { orderId: newProtOrders[0]?.order_id ?? '', state: 'ACKNOWLEDGED' },
      },
      nextSeq: seq,
    },
    duplicate: false,
  };
}

export function amendOpenOrder(
  state: SimState,
  params: { orderId: string; price: string; qty: string; idempotencyKey: string }
): SimState {
  if (state.seenIdempotencyKeys[params.idempotencyKey]) return state;
  const ord = state.openOrders.find((o) => o.order_id === params.orderId);
  if (!ord) return state;

  const now = Date.now();
  const seq = state.nextSeq + 1;
  const nextOpen = state.openOrders.map((o) =>
    o.order_id !== params.orderId
      ? o
      : {
          ...o,
          price: o.price !== null ? params.price : o.price,
          stop_price: o.stop_price !== null ? params.price : o.stop_price,
          qty: params.qty,
          updated_at_ms: now,
          timeline: [
            ...o.timeline,
            {
              id: `ot-amd-${seq}`,
              timestamp_ms: now,
              kind: 'ORDER' as const,
              title: `委托已修改至价 ${params.price} / 量 ${params.qty}`,
              detail: '本地模拟改单已完成并同步重算关联仓位止损风险',
              status: o.status,
            },
          ],
        }
  );

  const logEntry: SimulationLogEntry = {
    id: `log-amd-${seq}`,
    intent_id: `sim_amend_${seq}`,
    revision: 1,
    timestamp_ms: now,
    symbol: ord.symbol,
    action: 'AMEND_ORDER',
    summary: `修改 ${baseAsset(ord.symbol)} 委托至价格 ${params.price} / 数量 ${params.qty}`,
    state: 'ACKNOWLEDGED',
    plan_sha256: deterministicDigest(params.idempotencyKey),
  };

  return {
    ...state,
    openOrders: nextOpen,
    simLogs: [logEntry, ...state.simLogs],
    seenIdempotencyKeys: {
      ...state.seenIdempotencyKeys,
      [params.idempotencyKey]: { orderId: ord.order_id, state: 'ACKNOWLEDGED' },
    },
    nextSeq: seq,
  };
}

export function cancelOpenOrder(
  state: SimState,
  params: { orderId: string; idempotencyKey?: string }
): SimState {
  if (params.idempotencyKey && state.seenIdempotencyKeys[params.idempotencyKey]) return state;
  const ord = state.openOrders.find((o) => o.order_id === params.orderId);
  if (!ord) return state;

  const now = Date.now();
  const seq = state.nextSeq + 1;
  const hasPartial = Number(ord.filled_qty) > 0;
  const canceledOrder: SimOrderRecord = {
    ...ord,
    status: 'CANCELED',
    lifecycle_state: 'CANCELED',
    updated_at_ms: now,
    note: hasPartial
      ? `部分成交后撤单（已保留成交 ${ord.filled_qty} / ${ord.qty}）`
      : `${ord.note}（已撤销）`,
    timeline: [
      ...ord.timeline,
      {
        id: `ot-cxl-${seq}`,
        timestamp_ms: now,
        kind: ord.protection_role === 'SL' ? 'WARNING' : 'ORDER',
        title: hasPartial ? `撤回未成交余量（保留已成 ${ord.filled_qty}）` : '委托已撤销',
        detail:
          ord.protection_role === 'SL'
            ? '关联保护性止损已撤销，对应持仓已切换为未设止损状态并阻断净风险余量'
            : '委托已移入历史记录',
        status: 'CANCELED',
      },
    ],
  };

  const nextPositions =
    ord.position_id && ord.protection_role === 'SL'
      ? state.rawPositions.map((p) =>
          p.position_id !== ord.position_id
            ? p
            : {
                ...p,
                updated_at_ms: now,
                timeline: [
                  ...p.timeline,
                  {
                    id: `ev-slcxl-${seq}`,
                    timestamp_ms: now,
                    kind: 'WARNING' as const,
                    title: '保护性止损单已撤销',
                    detail: '当前持仓处于无止损保护状态，建议尽快补设',
                    status: 'UNPROTECTED',
                  },
                ],
              }
        )
      : state.rawPositions;

  const logEntry: SimulationLogEntry = {
    id: `log-cxl-${seq}`,
    intent_id: `sim_cxl_${seq}`,
    revision: 1,
    timestamp_ms: now,
    symbol: ord.symbol,
    action: 'CANCEL_ORDER',
    summary: `撤销 ${baseAsset(ord.symbol)} ${
      ord.protection_role === 'SL' ? '止损保护单' : ord.protection_role === 'TP' ? '止盈单' : '限价委托'
    }${hasPartial ? `（保留已成 ${ord.filled_qty}）` : ''}`,
    state: 'CANCELED',
    plan_sha256: deterministicDigest(params.idempotencyKey ?? `${ord.order_id}-${seq}`),
  };

  return {
    ...state,
    rawPositions: nextPositions,
    openOrders: state.openOrders.filter((o) => o.order_id !== params.orderId),
    orderHistory: [canceledOrder, ...state.orderHistory],
    simLogs: [logEntry, ...state.simLogs],
    seenIdempotencyKeys: params.idempotencyKey
      ? {
          ...state.seenIdempotencyKeys,
          [params.idempotencyKey]: { orderId: ord.order_id, state: 'CANCELED' },
        }
      : state.seenIdempotencyKeys,
    nextSeq: seq,
  };
}

export function setOrderLifecycleDrill(
  state: SimState,
  orderId: string,
  nextState: 'UNKNOWN' | 'ACKNOWLEDGED'
): SimState {
  return {
    ...state,
    openOrders: state.openOrders.map((o) =>
      o.order_id === orderId ? { ...o, lifecycle_state: nextState } : o
    ),
  };
}
