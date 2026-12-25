import { ACCOUNT_SUMMARY, OPS_SNAPSHOT } from '../../data/fixtures';
import type { OpportunityRecord, PeriodKey, ProtectionStatus } from '../../types/terminal';
import { deterministicDigest, formatPrice, sumDecimalStrings } from '../../utils/format';
import { baseAsset } from '../helpers';
import {
  BASE_WALLET_CASH,
  BASELINE_EQUITY_USDT,
  CORE_FEE_BPS,
  CORE_MAX_LEVERAGE_CAP,
  CORE_ONE_SIDE_RATE,
  INITIAL_UNREALIZED,
  SYMBOL_STEP_SIZE,
  floorToStep,
  fmtMoney2,
  fmtQty,
  qtyDecimals,
  stepDecimals,
  type DerivedAccount,
  type DerivedPosition,
  type DynamicOpportunitySizing,
  type FixedRBudgetStatus,
  type OpsIncident,
  type SimState,
  type StopRiskStatus,
  type TpTargetConfig,
} from './types';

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
