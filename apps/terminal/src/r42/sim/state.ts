import {
  FILL_HISTORY,
  FIXTURE_NOW_MS,
  INITIAL_OPEN_ORDERS,
  INITIAL_POSITIONS,
  ORDER_HISTORY,
} from '../../data/fixtures';
import type { TradeOrderState } from '../../types/terminal';
import type { SimOrderRecord, SimState } from './types';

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
