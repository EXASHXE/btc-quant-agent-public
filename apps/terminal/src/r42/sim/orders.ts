import type { FillRecord, OrderRecord, SimulationLogEntry, TradeOrderState } from '../../types/terminal';
import { deterministicDigest, formatPrice, isValidDecimal } from '../../utils/format';
import { baseAsset } from '../helpers';
import { fmtMoney2, fmtQty, qtyDecimals, type SimOrderRecord, type SimState, type TpTargetConfig } from './types';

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
