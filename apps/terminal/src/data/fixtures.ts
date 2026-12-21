import type {
  AccountSummary,
  CurveMetric,
  FillRecord,
  FrameKey,
  MarketSymbolData,
  OpportunityRecord,
  OpsSnapshot,
  OrderRecord,
  PeriodKey,
  PositionRecord,
  PriceBar,
  SingleTradePnlPoint,
  TimeSeriesPoint,
  UniverseSymbol,
} from '../types/terminal';

export const FIXTURE_NOW_MS = 1797073200000; // 2026-12-12 11:00:00 UTC
const NOW_SEC = Math.floor(FIXTURE_NOW_MS / 1000);

function generateDeterministicBars(
  basePrice: number,
  count: number,
  stepSec: number,
  driftPerBar: number,
  ampPct: number,
  phase: number
): PriceBar[] {
  const rawBars: PriceBar[] = [];
  const startSec = NOW_SEC - count * stepSec;
  let prevClose = basePrice * (1 - driftPerBar * count * 0.6);
  for (let i = 0; i < count; i++) {
    const wave =
      Math.sin(i * 0.42 + phase) * ampPct +
      Math.cos(i * 0.19 + phase * 1.7) * (ampPct * 0.55);
    const open = prevClose;
    const close = Math.max(0.01, open * (1 + driftPerBar + wave * 0.25));
    const wickUp = Math.abs(Math.sin(i * 1.13 + phase)) * ampPct * 0.45;
    const wickDn = Math.abs(Math.cos(i * 0.87 + phase)) * ampPct * 0.45;
    const high = Math.max(open, close) * (1 + wickUp);
    const low = Math.min(open, close) * (1 - wickDn);
    const volume = Number((180 + Math.abs(Math.sin(i * 0.7 + phase)) * 420 + i * 2.1).toFixed(2));
    rawBars.push({
      time: startSec + i * stepSec,
      open,
      high,
      low,
      close,
      volume,
    });
    prevClose = close;
  }
  const lastClose = rawBars[rawBars.length - 1]?.close ?? basePrice;
  const scale = lastClose > 0 ? basePrice / lastClose : 1;
  const dp = basePrice >= 1000 ? 2 : basePrice >= 10 ? 2 : 4;
  return rawBars.map((b) => ({
    time: b.time,
    open: Number((b.open * scale).toFixed(dp)),
    high: Number((b.high * scale).toFixed(dp)),
    low: Number((b.low * scale).toFixed(dp)),
    close: Number((b.close * scale).toFixed(dp)),
    volume: b.volume,
  }));
}

function buildPortfolioCurve(
  period: PeriodKey
): Record<CurveMetric, TimeSeriesPoint[]> {
  const specs: Record<
    PeriodKey,
    { points: number; stepSec: number; startEq: number; endEq: number; startPnl: number; endPnl: number; depositAt?: number; depositAmt?: number }
  > = {
    '1D': { points: 24, stepSec: 3600, startEq: 24310, endEq: 24860.45, startPnl: 0, endPnl: 550.45 },
    '7D': { points: 28, stepSec: 6 * 3600, startEq: 23680, endEq: 24860.45, startPnl: 0, endPnl: 1180.45 },
    '30D': { points: 30, stepSec: 86400, startEq: 20517.8, endEq: 24860.45, startPnl: 0, endPnl: 2342.65, depositAt: 11, depositAmt: 2000 },
    '90D': { points: 45, stepSec: 2 * 86400, startEq: 18420, endEq: 24860.45, startPnl: 0, endPnl: 4440.45, depositAt: 16, depositAmt: 2000 },
    ALL: { points: 60, stepSec: 3 * 86400, startEq: 15200, endEq: 24860.45, startPnl: 0, endPnl: 7660.45, depositAt: 22, depositAmt: 2000 },
  };

  const s = specs[period];
  const equity: TimeSeriesPoint[] = [];
  const cum_pnl: TimeSeriesPoint[] = [];
  const drawdown: TimeSeriesPoint[] = [];
  const fee_funding: TimeSeriesPoint[] = [];

  let peakPnl = -Infinity;
  const startSec = NOW_SEC - (s.points - 1) * s.stepSec;

  for (let i = 0; i < s.points; i++) {
    const t = startSec + i * s.stepSec;
    const progress = s.points === 1 ? 1 : i / (s.points - 1);
    const wave =
      Math.sin(i * 0.58 + s.points) * (s.endPnl * 0.085) +
      Math.cos(i * 0.27) * (s.endPnl * 0.04);
    const rawPnl = i === s.points - 1 ? s.endPnl : s.startPnl + (s.endPnl - s.startPnl) * progress + wave * (1 - progress * 0.35);
    const dep = s.depositAt !== undefined && i >= s.depositAt ? (s.depositAmt ?? 0) : 0;
    const eqVal = i === s.points - 1 ? s.endEq : s.startEq + dep + rawPnl;
    const eqRounded = Number(eqVal.toFixed(2));
    const pnlRounded = Number(rawPnl.toFixed(2));

    if (eqRounded > peakPnl) peakPnl = eqRounded;
    const ddPct = peakPnl > 0 ? Number((((eqRounded - peakPnl) / peakPnl) * 100).toFixed(2)) : 0;

    const ff = Number((Math.sin(i * 0.91) * 11.4 - 4.2).toFixed(2));

    equity.push({ time: t, value: eqRounded });
    cum_pnl.push({ time: t, value: pnlRounded });
    drawdown.push({ time: t, value: Math.min(0, ddPct) });
    fee_funding.push({ time: t, value: ff });
  }

  return { equity, cum_pnl, drawdown, fee_funding };
}

export const PORTFOLIO_CURVES: Record<PeriodKey, Record<CurveMetric, TimeSeriesPoint[]>> = {
  '1D': buildPortfolioCurve('1D'),
  '7D': buildPortfolioCurve('7D'),
  '30D': buildPortfolioCurve('30D'),
  '90D': buildPortfolioCurve('90D'),
  ALL: buildPortfolioCurve('ALL'),
};

export const DAILY_REALIZED_PNL: TimeSeriesPoint[] = [
  { time: NOW_SEC - 13 * 86400, value: 148.2 },
  { time: NOW_SEC - 12 * 86400, value: -92.5 },
  { time: NOW_SEC - 11 * 86400, value: 215.8 },
  { time: NOW_SEC - 10 * 86400, value: 84.1 },
  { time: NOW_SEC - 9 * 86400, value: -164.4 },
  { time: NOW_SEC - 8 * 86400, value: 312.9 },
  { time: NOW_SEC - 7 * 86400, value: 62.3 },
  { time: NOW_SEC - 6 * 86400, value: -48.6 },
  { time: NOW_SEC - 5 * 86400, value: 286.4 },
  { time: NOW_SEC - 4 * 86400, value: 194.5 },
  { time: NOW_SEC - 3 * 86400, value: -112.8 },
  { time: NOW_SEC - 2 * 86400, value: 241.0 },
  { time: NOW_SEC - 1 * 86400, value: 178.55 },
  { time: NOW_SEC, value: 312.4 },
];

export const ACCOUNT_SUMMARY: AccountSummary = {
  schema_version: 'INFRA20_V1',
  as_of_ms: FIXTURE_NOW_MS,
  freshness_status: 'AVAILABLE',
  source_label: '演示数据',
  total_equity_usdt: '24860.45',
  available_margin_usdt: '17412.80',
  used_margin_usdt: '7447.65',
  margin_ratio_pct: '29.96',
  gross_exposure_usdt: '29782.40',
  effective_leverage: '1.20',
  today_realized_pnl_usdt: '312.40',
  period_realized_pnl_usdt: {
    '1D': '312.40',
    '7D': '889.75',
    '30D': '1585.50',
    '90D': '3683.30',
    ALL: '6903.30',
  },
  period_net_pnl_usdt: {
    '1D': '550.45',
    '7D': '1180.45',
    '30D': '2342.65',
    '90D': '4440.45',
    ALL: '7660.45',
  },
  period_fees_usdt: {
    '1D': '-12.40',
    '7D': '-64.15',
    '30D': '-198.42',
    '90D': '-482.10',
    ALL: '-894.60',
  },
  period_funding_usdt: {
    '1D': '-6.80',
    '7D': '-18.25',
    '30D': '-46.90',
    '90D': '24.50',
    ALL: '112.85',
  },
  period_max_drawdown_pct: {
    '1D': '-0.84',
    '7D': '-2.16',
    '30D': '-4.38',
    '90D': '-6.92',
    ALL: '-8.45',
  },
  fixed_r: {
    per_trade_pct: '2.0',
    per_trade_cap_pct: '4.0',
    per_trade_budget_usdt: '497.21',
    portfolio_pct: '6.0',
    portfolio_cap_pct: '10.0',
    portfolio_budget_usdt: '1491.63',
    used_budget_usdt: '783.10',
    remaining_budget_usdt: '708.53',
    utilization_pct: 52.5,
  },
  protection_sources: {
    normal: 'OK',
    algo: 'OK',
    open_incidents: 1,
  },
};

function makePositionPnlSeries(
  points: number,
  stepSec: number,
  realizedStepIndex: number,
  realizedAfter: number,
  finalUnrealized: number,
  phase: number
): SingleTradePnlPoint[] {
  const startSec = NOW_SEC - (points - 1) * stepSec;
  const out: SingleTradePnlPoint[] = [];
  for (let i = 0; i < points; i++) {
    const p = points === 1 ? 1 : i / (points - 1);
    const realized = i >= realizedStepIndex ? realizedAfter : 0;
    const wave = Math.sin(i * 0.55 + phase) * Math.max(45, Math.abs(finalUnrealized) * 0.25);
    const unrealized =
      i === points - 1 ? finalUnrealized : Number((finalUnrealized * p + wave * (1 - p * 0.4)).toFixed(2));
    out.push({
      time: startSec + i * stepSec,
      realized,
      unrealized,
      total: Number((realized + unrealized).toFixed(2)),
    });
  }
  return out;
}

const btcBarsPos = generateDeterministicBars(98426.8, 36, 3600, 0.0012, 0.0055, 0.4);
const ethBarsPos = generateDeterministicBars(3357.1, 28, 3600, 0.0005, 0.0065, 1.3);
const solBarsPos = generateDeterministicBars(217.36, 42, 3600, 0.0011, 0.008, 2.2);

export const INITIAL_POSITIONS: PositionRecord[] = [
  {
    position_id: 'POS-20261211-BTC-01',
    symbol: 'BTCUSDT',
    side: 'LONG',
    off_universe: false,
    margin_mode: 'ISOLATED',
    leverage: '4',
    qty: '0.150',
    notional_usdt: '14764.02',
    margin_usdt: '3691.01',
    entry_price: '94141.47',
    mark_price: '98426.80',
    liquidation_price: '72410.00',
    unrealized_pnl_usdt: '642.80',
    realized_pnl_usdt: '194.50',
    roi_margin_pct: '17.42',
    roi_notional_pct: '4.55',
    sl_price: '95800.00',
    tp_price: '101800.00',
    protection_status: 'EXCHANGE_PROTECTED',
    protection_detail: '条件止损 95,800 · 条件止盈 101,800 (100% 覆盖)',
    fees_usdt: '-8.85',
    funding_usdt: '-14.20',
    net_pnl_usdt: '814.25',
    mfe_usdt: '798.50',
    mae_usdt: '-142.10',
    opened_at_ms: FIXTURE_NOW_MS - 35 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS,
    duration_label: '1天 11小时 00分',
    history_available: true,
    pnl_series: makePositionPnlSeries(36, 3600, 21, 194.5, 642.8, 0.4),
    price_bars: btcBarsPos,
    fill_markers: [
      {
        time: btcBarsPos[2].time,
        price: 94141.47,
        side: 'BUY',
        label: '开仓 +0.200',
        qty: '0.200',
      },
      {
        time: btcBarsPos[21].time,
        price: 98031.47,
        side: 'SELL',
        label: '部分止盈 -0.050 (+194.50)',
        qty: '0.050',
      },
    ],
    timeline: [
      {
        id: 'ev-btc-1',
        timestamp_ms: FIXTURE_NOW_MS - 35 * 3600 * 1000,
        kind: 'FILL',
        title: '开仓成交 买入 0.200 BTC @ 94,141.47',
        detail: '挂单费用 -3.77 USDT',
        status: 'FILLED',
      },
      {
        id: 'ev-btc-2',
        timestamp_ms: FIXTURE_NOW_MS - 35 * 3600 * 1000 + 8000,
        kind: 'PROTECTION',
        title: '优先止损 保护单已挂出 (条件止损触发价 93,100.00)',
        detail: '遵循保护规则：先确认止损保护再挂出止盈腿',
        status: 'EXCHANGE_PROTECTED',
      },
      {
        id: 'ev-btc-3',
        timestamp_ms: FIXTURE_NOW_MS - 14 * 3600 * 1000,
        kind: 'FILL',
        title: '部分减仓 TP1 卖出 0.050 BTC @ 98,031.47',
        detail: '已实现盈亏 +194.50 USDT · 费用 -2.45 USDT · 剩余持仓 0.150 BTC',
        status: 'FILLED',
      },
      {
        id: 'ev-btc-4',
        timestamp_ms: FIXTURE_NOW_MS - 13 * 3600 * 1000,
        kind: 'PROTECTION',
        title: '止损上移至保本盈利位 95,800.00',
        detail: '先挂新保护单确认后再撤旧单，无裸露窗口',
        status: 'EXCHANGE_PROTECTED',
      },
    ],
  },
  {
    position_id: 'POS-20261212-ETH-02',
    symbol: 'ETHUSDT',
    side: 'SHORT',
    off_universe: false,
    margin_mode: 'ISOLATED',
    leverage: '4',
    qty: '2.800',
    notional_usdt: '9399.88',
    margin_usdt: '2349.97',
    entry_price: '3314.80',
    mark_price: '3357.10',
    liquidation_price: '4112.50',
    unrealized_pnl_usdt: '-118.45',
    realized_pnl_usdt: '0.00',
    roi_margin_pct: '-5.04',
    roi_notional_pct: '-1.28',
    sl_price: '3425.00',
    tp_price: '3210.00',
    protection_status: 'EXCHANGE_PROTECTED',
    protection_detail: '条件止损 3,425.00 · 限价减仓 3,210.00',
    fees_usdt: '-5.12',
    funding_usdt: '6.40',
    net_pnl_usdt: '-117.17',
    mfe_usdt: '168.00',
    mae_usdt: '-182.40',
    opened_at_ms: FIXTURE_NOW_MS - 18 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS,
    duration_label: '18小时 00分',
    history_available: true,
    pnl_series: makePositionPnlSeries(28, 3600, 99, 0, -118.45, 1.3),
    price_bars: ethBarsPos,
    fill_markers: [
      {
        time: ethBarsPos[9].time,
        price: 3314.8,
        side: 'SELL',
        label: '开空 -2.800',
        qty: '2.800',
      },
    ],
    timeline: [
      {
        id: 'ev-eth-1',
        timestamp_ms: FIXTURE_NOW_MS - 18 * 3600 * 1000,
        kind: 'FILL',
        title: '开仓成交 卖出 2.800 ETH @ 3,314.80',
        detail: '市价成交费用 -4.64 USDT',
        status: 'FILLED',
      },
      {
        id: 'ev-eth-2',
        timestamp_ms: FIXTURE_NOW_MS - 18 * 3600 * 1000 + 6000,
        kind: 'PROTECTION',
        title: '挂出保护止损 条件止损触发价 3,425.00',
        detail: '覆盖数量 2.800 ETH · 仅减仓',
        status: 'EXCHANGE_PROTECTED',
      },
      {
        id: 'ev-eth-3',
        timestamp_ms: FIXTURE_NOW_MS - 5 * 3600 * 1000,
        kind: 'ORDER',
        title: '部分止盈限价单已部分成交 0.400 / 1.400',
        detail: '挂单价 3,210.00 · 剩余 1.000 ETH 挂单中',
        status: 'PARTIALLY_FILLED',
      },
    ],
  },
  {
    position_id: 'POS-20261210-SOL-03',
    symbol: 'SOLUSDT',
    side: 'LONG',
    off_universe: false,
    margin_mode: 'ISOLATED',
    leverage: '4',
    qty: '22.00',
    notional_usdt: '4781.92',
    margin_usdt: '1195.48',
    entry_price: '207.62',
    mark_price: '217.36',
    liquidation_price: '159.80',
    unrealized_pnl_usdt: '214.20',
    realized_pnl_usdt: '0.00',
    roi_margin_pct: '17.92',
    roi_notional_pct: '4.69',
    sl_price: '209.50',
    tp_price: null,
    protection_status: 'PARTIAL_PROTECTED',
    protection_detail: '条件止损 209.50 · 尚未设置止盈目标',
    fees_usdt: '-2.74',
    funding_usdt: '-3.90',
    net_pnl_usdt: '207.56',
    mfe_usdt: null,
    mae_usdt: null,
    opened_at_ms: FIXTURE_NOW_MS - 41 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS,
    duration_label: '1天 17小时 00分',
    history_available: true,
    pnl_series: makePositionPnlSeries(42, 3600, 99, 0, 214.2, 2.2),
    price_bars: solBarsPos,
    fill_markers: [
      {
        time: solBarsPos[1].time,
        price: 207.62,
        side: 'BUY',
        label: '开多 +22.00',
        qty: '22.00',
      },
    ],
    timeline: [
      {
        id: 'ev-sol-1',
        timestamp_ms: FIXTURE_NOW_MS - 41 * 3600 * 1000,
        kind: 'FILL',
        title: '开仓成交 买入 22.00 SOL @ 207.62',
        detail: '费用 -2.74 USDT',
        status: 'FILLED',
      },
      {
        id: 'ev-sol-2',
        timestamp_ms: FIXTURE_NOW_MS - 40 * 3600 * 1000,
        kind: 'PROTECTION',
        title: '保护止损 条件止损触发价 209.50 已确认',
        detail: '尚未设置止盈，暂无历史盈亏极值',
        status: 'PARTIAL_PROTECTED',
      },
    ],
  },
  {
    position_id: 'POS-20261212-XRP-04',
    symbol: 'XRPUSDT',
    side: 'LONG',
    off_universe: true,
    margin_mode: 'CROSS',
    leverage: '4',
    qty: '375.0',
    notional_usdt: '836.58',
    margin_usdt: '211.19',
    entry_price: '2.1812',
    mark_price: '2.2308',
    liquidation_price: null,
    unrealized_pnl_usdt: '18.60',
    realized_pnl_usdt: '0.00',
    roi_margin_pct: '8.81',
    roi_notional_pct: '2.27',
    sl_price: null,
    tp_price: null,
    protection_status: 'UNKNOWN',
    protection_detail: '观察外持仓 · 未检出交易所止损单',
    fees_usdt: '-0.41',
    funding_usdt: '-0.12',
    net_pnl_usdt: '18.07',
    mfe_usdt: null,
    mae_usdt: null,
    opened_at_ms: FIXTURE_NOW_MS - 6 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS,
    duration_label: '6小时 00分',
    history_available: false,
    history_unavailable_reason:
      '观察外合约仅提供账户快照，尚未接入历史流水。',
    pnl_series: [],
    price_bars: [],
    fill_markers: [],
    timeline: [
      {
        id: 'ev-xrp-1',
        timestamp_ms: FIXTURE_NOW_MS - 6 * 3600 * 1000,
        kind: 'WARNING',
        title: '账户快照检出观察外持仓 XRP (+375.0)',
        detail: '纳入组合总敞口与 Fixed-R 风险计算；未检出保护性止损',
        status: 'UNKNOWN',
      },
    ],
  },
];

export const INITIAL_OPEN_ORDERS: OrderRecord[] = [
  {
    order_id: 'ORD-20261212-901',
    client_order_id: 'qnt_sl_btc_901',
    position_id: 'POS-20261211-BTC-01',
    symbol: 'BTCUSDT',
    side: 'SELL',
    category: 'ALGO',
    order_type: 'STOP_MARKET',
    reduce_only: true,
    qty: '0.150',
    filled_qty: '0.000',
    price: null,
    stop_price: '95800.00',
    avg_fill_price: null,
    status: 'NEW',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 13 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 13 * 3600 * 1000,
    note: 'BTCUSDT 保护性止损单 (条件· 仅减仓)',
    timeline: [
      {
        id: 'ot-901-1',
        timestamp_ms: FIXTURE_NOW_MS - 13 * 3600 * 1000,
        kind: 'PROTECTION',
        title: '条件条件止损单已确认挂出',
        detail: '触发价 95,800.00 · 标记价触发 · 尚未成交',
        status: 'NEW',
      },
    ],
  },
  {
    order_id: 'ORD-20261212-902',
    client_order_id: 'qnt_tp_btc_902',
    position_id: 'POS-20261211-BTC-01',
    symbol: 'BTCUSDT',
    side: 'SELL',
    category: 'ALGO',
    order_type: 'TAKE_PROFIT_MARKET',
    reduce_only: true,
    qty: '0.150',
    filled_qty: '0.000',
    price: null,
    stop_price: '101800.00',
    avg_fill_price: null,
    status: 'NEW',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 13 * 3600 * 1000 + 2000,
    updated_at_ms: FIXTURE_NOW_MS - 13 * 3600 * 1000 + 2000,
    note: 'BTCUSDT 保护性止盈单 (条件· 仅减仓)',
    timeline: [
      {
        id: 'ot-902-1',
        timestamp_ms: FIXTURE_NOW_MS - 13 * 3600 * 1000 + 2000,
        kind: 'PROTECTION',
        title: '条件条件止盈单已确认挂出',
        detail: '触发价 101,800.00 · 尚未成交',
        status: 'NEW',
      },
    ],
  },
  {
    order_id: 'ORD-20261212-903',
    client_order_id: 'qnt_tp_eth_903',
    position_id: 'POS-20261212-ETH-02',
    symbol: 'ETHUSDT',
    side: 'BUY',
    category: 'NORMAL',
    order_type: 'LIMIT',
    reduce_only: true,
    qty: '1.400',
    filled_qty: '0.400',
    price: '3210.00',
    stop_price: null,
    avg_fill_price: '3210.00',
    status: 'PARTIALLY_FILLED',
    fee_usdt: '-0.26',
    realized_pnl_usdt: '41.92',
    created_at_ms: FIXTURE_NOW_MS - 9 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 5 * 3600 * 1000,
    note: 'ETHUSDT 分批止盈限价单 · 已成交 0.400 / 1.400 (28.6%)',
    timeline: [
      {
        id: 'ot-903-1',
        timestamp_ms: FIXTURE_NOW_MS - 9 * 3600 * 1000,
        kind: 'ORDER',
        title: '普通限价减仓单挂出 买入 1.400 ETH @ 3,210.00',
        detail: '已启用仅减仓',
        status: 'NEW',
      },
      {
        id: 'ot-903-2',
        timestamp_ms: FIXTURE_NOW_MS - 5 * 3600 * 1000,
        kind: 'FILL',
        title: '部分成交 0.400 ETH @ 3,210.00',
        detail: '挂单费用 -0.26 USDT · 已实现盈亏 +41.92 USDT · 剩余 1.000 ETH 挂单中',
        status: 'PARTIALLY_FILLED',
      },
    ],
  },
  {
    order_id: 'ORD-20261212-904',
    client_order_id: 'qnt_lmt_link_904',
    position_id: null,
    symbol: 'LINKUSDT',
    side: 'BUY',
    category: 'NORMAL',
    order_type: 'LIMIT',
    reduce_only: false,
    qty: '80.0',
    filled_qty: '0.0',
    price: '21.20',
    stop_price: null,
    avg_fill_price: null,
    status: 'NEW',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 2 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 2 * 3600 * 1000,
    note: '普通限价开仓挂单（尚未成交，未形成持仓）',
    timeline: [
      {
        id: 'ot-904-1',
        timestamp_ms: FIXTURE_NOW_MS - 2 * 3600 * 1000,
        kind: 'ORDER',
        title: '挂单等待成交 买入 80.0 LINK @ 21.20',
        detail: '当前标记价 21.80 · 距离触发 -2.75% · 无任何成交记录',
        status: 'NEW',
      },
    ],
  },
];

const closedSolBars = generateDeterministicBars(211.4, 24, 3600, 0.0018, 0.007, 3.1);

export const ORDER_HISTORY: OrderRecord[] = [
  {
    order_id: 'ORD-20261212-882',
    client_order_id: 'qnt_cls_sol_882',
    position_id: 'POS-20261209-SOL-00',
    symbol: 'SOLUSDT',
    side: 'SELL',
    category: 'NORMAL',
    order_type: 'LIMIT',
    reduce_only: true,
    qty: '30.00',
    filled_qty: '30.00',
    price: '211.40',
    stop_price: null,
    avg_fill_price: '211.40',
    status: 'FILLED',
    fee_usdt: '-1.27',
    realized_pnl_usdt: '312.40',
    created_at_ms: FIXTURE_NOW_MS - 8 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 7 * 3600 * 1000,
    note: '完整闭环平仓成交 (全部平仓已结算)',
    is_round_trip: true,
    round_trip_duration: '22小时 15分',
    round_trip_mfe_usdt: '354.00',
    round_trip_mae_usdt: '-78.60',
    round_trip_funding_usdt: '-4.15',
    pnl_series: makePositionPnlSeries(24, 3600, 23, 312.4, 0, 3.1).map((pt, i, arr) =>
      i === arr.length - 1 ? { ...pt, realized: 312.4, unrealized: 0, total: 312.4 } : pt
    ),
    price_bars: closedSolBars,
    fill_markers: [
      { time: closedSolBars[2].time, price: 200.99, side: 'BUY', label: '开多 +30.00', qty: '30.00' },
      { time: closedSolBars[23].time, price: 211.4, side: 'SELL', label: '全平 -30.00 (+312.40)', qty: '30.00' },
    ],
    timeline: [
      {
        id: 'oh-882-1',
        timestamp_ms: FIXTURE_NOW_MS - 29 * 3600 * 1000,
        kind: 'FILL',
        title: '开多成交 买入 30.00 SOL @ 200.99',
        detail: '挂单费用 -1.21 USDT',
        status: 'FILLED',
      },
      {
        id: 'oh-882-2',
        timestamp_ms: FIXTURE_NOW_MS - 7 * 3600 * 1000,
        kind: 'FILL',
        title: '全平结算 卖出 30.00 SOL @ 211.40',
        detail: '毛实现盈亏 +312.40 USDT · 费用 -1.27 USDT · 资金费 -4.15 USDT',
        status: 'FILLED',
      },
    ],
  },
  {
    order_id: 'ORD-20261211-860',
    client_order_id: 'qnt_tp1_btc_860',
    position_id: 'POS-20261211-BTC-01',
    symbol: 'BTCUSDT',
    side: 'SELL',
    category: 'NORMAL',
    order_type: 'LIMIT',
    reduce_only: true,
    qty: '0.050',
    filled_qty: '0.050',
    price: '98031.47',
    stop_price: null,
    avg_fill_price: '98031.47',
    status: 'FILLED',
    fee_usdt: '-2.45',
    realized_pnl_usdt: '194.50',
    created_at_ms: FIXTURE_NOW_MS - 20 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 14 * 3600 * 1000,
    note: 'BTCUSDT TP1 部分止盈（关联在途持仓）',
    timeline: [
      {
        id: 'oh-860-1',
        timestamp_ms: FIXTURE_NOW_MS - 14 * 3600 * 1000,
        kind: 'FILL',
        title: '限价止盈成交 卖出 0.050 BTC @ 98,031.47',
        detail: '已实现盈亏 +194.50 USDT · 费用 -2.45 USDT',
        status: 'FILLED',
      },
    ],
  },
  {
    order_id: 'ORD-20261211-841',
    client_order_id: 'qnt_part_eth_841',
    position_id: 'POS-20261212-ETH-02',
    symbol: 'ETHUSDT',
    side: 'SELL',
    category: 'NORMAL',
    order_type: 'LIMIT',
    reduce_only: false,
    qty: '3.500',
    filled_qty: '2.800',
    price: '3314.80',
    stop_price: null,
    avg_fill_price: '3314.80',
    status: 'CANCELED',
    fee_usdt: '-4.64',
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 19 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 18 * 3600 * 1000,
    note: '部分成交后撤单 (2.800 / 3.500) · 按 保护规则按已成交 2.800 挂保护止损',
    timeline: [
      {
        id: 'oh-841-1',
        timestamp_ms: FIXTURE_NOW_MS - 18.5 * 3600 * 1000,
        kind: 'FILL',
        title: '部分成交 2.800 / 3.500 ETH @ 3,314.80',
        detail: '残余 0.700 ETH 超出挂单窗口后人工撤销',
        status: 'PARTIALLY_FILLED',
      },
      {
        id: 'oh-841-2',
        timestamp_ms: FIXTURE_NOW_MS - 18 * 3600 * 1000,
        kind: 'PROTECTION',
        title: '撤单后触发 保护残余敞口保护核验',
        detail: '依据 已成交数量 = 2.800 补齐止损覆盖',
        status: 'CANCELED',
      },
    ],
  },
  {
    order_id: 'ORD-20261211-819',
    client_order_id: 'qnt_cxl_hype_819',
    position_id: null,
    symbol: 'HYPEUSDT',
    side: 'BUY',
    category: 'NORMAL',
    order_type: 'LIMIT',
    reduce_only: false,
    qty: '40.0',
    filled_qty: '0.0',
    price: '33.10',
    stop_price: null,
    avg_fill_price: null,
    status: 'CANCELED',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 26 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 24 * 3600 * 1000,
    note: '未成交撤单 · 零成交记录，不生成盈亏曲线',
    timeline: [
      {
        id: 'oh-819-1',
        timestamp_ms: FIXTURE_NOW_MS - 24 * 3600 * 1000,
        kind: 'ORDER',
        title: '挂单人工撤销 (0 / 40.0 成交)',
        detail: '价格远离回踩区间，取消限价挂单',
        status: 'CANCELED',
      },
    ],
  },
  {
    order_id: 'ORD-20261210-790',
    client_order_id: 'qnt_exp_btc_790',
    position_id: null,
    symbol: 'BTCUSDT',
    side: 'BUY',
    category: 'NORMAL',
    order_type: 'LIMIT',
    reduce_only: false,
    qty: '0.100',
    filled_qty: '0.000',
    price: '93400.00',
    stop_price: null,
    avg_fill_price: null,
    status: 'EXPIRED',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 48 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 47.98 * 3600 * 1000,
    note: '保护限价单 60s 限时 到期未成交 (到期未成交 · 禁止市价追单)',
    timeline: [
      {
        id: 'oh-790-1',
        timestamp_ms: FIXTURE_NOW_MS - 47.98 * 3600 * 1000,
        kind: 'ORDER',
        title: '60s 保护限价到期自动失效',
        detail: '成交量 0.000 · 未追单',
        status: 'EXPIRED',
      },
    ],
  },
  {
    order_id: 'ORD-20261210-774',
    client_order_id: 'qnt_rej_link_774',
    position_id: null,
    symbol: 'LINKUSDT',
    side: 'SELL',
    category: 'ALGO',
    order_type: 'STOP_MARKET',
    reduce_only: true,
    qty: '100.0',
    filled_qty: '0.0',
    price: null,
    stop_price: '22.40',
    avg_fill_price: null,
    status: 'REJECTED',
    fee_usdt: null,
    realized_pnl_usdt: null,
    created_at_ms: FIXTURE_NOW_MS - 52 * 3600 * 1000,
    updated_at_ms: FIXTURE_NOW_MS - 52 * 3600 * 1000,
    note: '仅减仓委托被拒绝（当前无对应 LINK 多仓可平）',
    timeline: [
      {
        id: 'oh-774-1',
        timestamp_ms: FIXTURE_NOW_MS - 52 * 3600 * 1000,
        kind: 'WARNING',
        title: '交易所风控拒单（仅减仓限制）',
        detail: '无可用净仓位供减仓，系统未自动重试',
        status: 'REJECTED',
      },
    ],
  },
];

export const FILL_HISTORY: FillRecord[] = [
  {
    fill_id: 'FILL-903-A',
    order_id: 'ORD-20261212-903',
    position_id: 'POS-20261212-ETH-02',
    symbol: 'ETHUSDT',
    side: 'BUY',
    role: 'MAKER',
    qty: '0.400',
    price: '3210.00',
    notional_usdt: '1284.00',
    fee_usdt: '-0.26',
    realized_pnl_usdt: '41.92',
    timestamp_ms: FIXTURE_NOW_MS - 5 * 3600 * 1000,
  },
  {
    fill_id: 'FILL-882-B',
    order_id: 'ORD-20261212-882',
    position_id: 'POS-20261209-SOL-00',
    symbol: 'SOLUSDT',
    side: 'SELL',
    role: 'MAKER',
    qty: '18.00',
    price: '211.40',
    notional_usdt: '3805.20',
    fee_usdt: '-0.76',
    realized_pnl_usdt: '187.44',
    timestamp_ms: FIXTURE_NOW_MS - 7 * 3600 * 1000,
  },
  {
    fill_id: 'FILL-882-A',
    order_id: 'ORD-20261212-882',
    position_id: 'POS-20261209-SOL-00',
    symbol: 'SOLUSDT',
    side: 'SELL',
    role: 'MAKER',
    qty: '12.00',
    price: '211.40',
    notional_usdt: '2536.80',
    fee_usdt: '-0.51',
    realized_pnl_usdt: '124.96',
    timestamp_ms: FIXTURE_NOW_MS - 7 * 3600 * 1000 - 45000,
  },
  {
    fill_id: 'FILL-860-A',
    order_id: 'ORD-20261211-860',
    position_id: 'POS-20261211-BTC-01',
    symbol: 'BTCUSDT',
    side: 'SELL',
    role: 'TAKER',
    qty: '0.050',
    price: '98031.47',
    notional_usdt: '4901.57',
    fee_usdt: '-2.45',
    realized_pnl_usdt: '194.50',
    timestamp_ms: FIXTURE_NOW_MS - 14 * 3600 * 1000,
  },
  {
    fill_id: 'FILL-841-A',
    order_id: 'ORD-20261211-841',
    position_id: 'POS-20261212-ETH-02',
    symbol: 'ETHUSDT',
    side: 'SELL',
    role: 'TAKER',
    qty: '2.800',
    price: '3314.80',
    notional_usdt: '9281.44',
    fee_usdt: '-4.64',
    realized_pnl_usdt: null,
    timestamp_ms: FIXTURE_NOW_MS - 18.5 * 3600 * 1000,
  },
  {
    fill_id: 'FILL-711-A',
    order_id: 'ORD-20261211-711',
    position_id: 'POS-20261211-BTC-01',
    symbol: 'BTCUSDT',
    side: 'BUY',
    role: 'MAKER',
    qty: '0.200',
    price: '94141.47',
    notional_usdt: '18828.29',
    fee_usdt: '-3.77',
    realized_pnl_usdt: null,
    timestamp_ms: FIXTURE_NOW_MS - 35 * 3600 * 1000,
  },
  {
    fill_id: 'FILL-655-A',
    order_id: 'ORD-20261210-655',
    position_id: 'POS-20261210-SOL-03',
    symbol: 'SOLUSDT',
    side: 'BUY',
    role: 'TAKER',
    qty: '22.00',
    price: '207.62',
    notional_usdt: '4567.64',
    fee_usdt: '-2.74',
    realized_pnl_usdt: null,
    timestamp_ms: FIXTURE_NOW_MS - 41 * 3600 * 1000,
  },
];

export const MARKET_SYMBOLS: MarketSymbolData[] = [
  {
    symbol: 'BTCUSDT',
    opt_in: false,
    mark_price: '98426.80',
    change_24h_pct: '2.48',
    funding_rate: '0.0100%',
    open_interest: '82,416 BTC',
    spread_bps: '0.18',
    freshness_status: 'AVAILABLE',
    as_of_ms: FIXTURE_NOW_MS,
    regimes: { '1d': 'TREND_UP', '4h': 'TREND_UP', '1h': 'TREND_UP', '15m': 'RANGE', '5m': 'RANGE' },
  },
  {
    symbol: 'ETHUSDT',
    opt_in: false,
    mark_price: '3357.10',
    change_24h_pct: '-0.84',
    funding_rate: '0.0080%',
    open_interest: '1.28M ETH',
    spread_bps: '0.32',
    freshness_status: 'AVAILABLE',
    as_of_ms: FIXTURE_NOW_MS,
    regimes: { '1d': 'RANGE', '4h': 'TREND_DOWN', '1h': 'RANGE', '15m': 'TREND_DOWN', '5m': 'RANGE' },
  },
  {
    symbol: 'SOLUSDT',
    opt_in: false,
    mark_price: '217.36',
    change_24h_pct: '3.92',
    funding_rate: '0.0120%',
    open_interest: '9.29M SOL',
    spread_bps: '0.64',
    freshness_status: 'AVAILABLE',
    as_of_ms: FIXTURE_NOW_MS,
    regimes: { '1d': 'TREND_UP', '4h': 'TREND_UP', '1h': 'TREND_UP', '15m': 'TREND_UP', '5m': 'RANGE' },
  },
  {
    symbol: 'HYPEUSDT',
    opt_in: true,
    mark_price: '34.52',
    change_24h_pct: '1.15',
    funding_rate: '0.0050%',
    open_interest: '14.02M HYPE',
    spread_bps: '1.10',
    freshness_status: 'AVAILABLE',
    as_of_ms: FIXTURE_NOW_MS,
    regimes: { '1d': 'TREND_UP', '4h': 'RANGE', '1h': 'RANGE', '15m': 'RANGE', '5m': 'RANGE' },
  },
  {
    symbol: 'LINKUSDT',
    opt_in: true,
    mark_price: '21.80',
    change_24h_pct: '-1.35',
    funding_rate: '0.0030%',
    open_interest: '58.46M LINK',
    spread_bps: '0.90',
    freshness_status: 'STALE',
    as_of_ms: FIXTURE_NOW_MS - 180000,
    regimes: { '1d': 'RANGE', '4h': 'RANGE', '1h': 'TREND_DOWN', '15m': 'RANGE', '5m': 'RANGE' },
  },
];

const FRAME_STEP_SEC: Record<FrameKey, number> = {
  '5m': 300,
  '15m': 900,
  '1h': 3600,
  '4h': 14400,
  '1d': 86400,
};

export function getMarketBars(symbol: UniverseSymbol, frame: FrameKey): PriceBar[] {
  const symIdx = MARKET_SYMBOLS.findIndex((m) => m.symbol === symbol);
  const base = Number(MARKET_SYMBOLS[symIdx]?.mark_price ?? 100);
  const step = FRAME_STEP_SEC[frame];
  const drift = symIdx === 1 || symIdx === 4 ? -0.00035 : 0.00055;
  return generateDeterministicBars(base, 72, step, drift, 0.006, symIdx * 0.9 + step / 10000);
}

export const OPPORTUNITIES: OpportunityRecord[] = [
  {
    episode_id: 'EP-B2-BTC-20261212-01',
    revision: 2,
    symbol: 'BTCUSDT',
    direction: 'LONG',
    market_status: 'ELIGIBLE',
    family: 'TREND_PULLBACK',
    strategy_id: 'B2_TREND_SETUP_V1',
    freshness_status: 'AVAILABLE',
    expiry_ms: FIXTURE_NOW_MS + 3600 * 1000,
    advisory_status: 'DETERMINISTIC_FALLBACK',
    entry_low: '98150.00',
    entry_high: '98450.00',
    hard_stop: '96500.00',
    targets: [
      { label: 'TP1', price: '101800.00', fraction: '0.6', net_r: '1.88' },
      { label: 'TP2', price: '104200.00', fraction: '0.4', net_r: '3.12' },
    ],
    net_rr: '2.38R',
    invalidation_note: '1H 实体跌破 96,500.00 失效；已进入可审查区间，仅允许参数草案预览',
    fixed_r_default_pct: '2.0',
    precomputed_drafts: {
      '2.0': { qty: '0.252', notional_usdt: '24784.20', est_fee_usdt: '-12.39', risk_usdt: '497.21', plan_sha256: 'b2_plan_btc_2r_88f1a2c4' },
      '3.0': { qty: '0.378', notional_usdt: '37176.30', est_fee_usdt: '-18.59', risk_usdt: '745.81', plan_sha256: 'b2_plan_btc_3r_19d4e7b0' },
      '4.0': { qty: '0.504', notional_usdt: '49568.40', est_fee_usdt: '-24.78', risk_usdt: '994.42', plan_sha256: 'b2_plan_btc_4r_47a0c3e9' },
    },
  },
  {
    episode_id: 'EP-B2-SOL-20261212-02',
    revision: 1,
    symbol: 'SOLUSDT',
    direction: 'LONG',
    market_status: 'WATCH',
    family: 'EARLY_CONTINUATION',
    strategy_id: 'B2_TREND_SETUP_V1',
    freshness_status: 'AVAILABLE',
    expiry_ms: FIXTURE_NOW_MS + 5400 * 1000,
    advisory_status: 'UNAVAILABLE',
    entry_low: '214.80',
    entry_high: '216.20',
    hard_stop: '209.00',
    targets: [{ label: 'TP1', price: '231.50', fraction: '1.0', net_r: '2.21' }],
    net_rr: '2.21R',
    invalidation_note: '当前仅供观察：尚未触发 15m 确认，模型不可将其升级为可执行',
    fixed_r_default_pct: '2.0',
    precomputed_drafts: {
      '2.0': { qty: '73.50', notional_usdt: '15846.60', est_fee_usdt: '-7.92', risk_usdt: '497.21', plan_sha256: 'b2_plan_sol_2r_2c81f5a1' },
      '3.0': { qty: '110.20', notional_usdt: '23759.12', est_fee_usdt: '-11.88', risk_usdt: '745.81', plan_sha256: 'b2_plan_sol_3r_9a3b44d2' },
      '4.0': { qty: '147.00', notional_usdt: '31693.20', est_fee_usdt: '-15.85', risk_usdt: '994.42', plan_sha256: 'b2_plan_sol_4r_5e01c8b7' },
    },
  },
  {
    episode_id: 'EP-B2-ETH-20261212-03',
    revision: 1,
    symbol: 'ETHUSDT',
    direction: 'SHORT',
    market_status: 'NO_SETUP',
    family: 'REGIME_CONFLICT',
    strategy_id: 'B2_TREND_SETUP_V1',
    freshness_status: 'AVAILABLE',
    expiry_ms: FIXTURE_NOW_MS + 1800 * 1000,
    advisory_status: 'UNAVAILABLE',
    entry_low: '3385.00',
    entry_high: '3405.00',
    hard_stop: '3460.00',
    targets: [{ label: 'TP1', price: '3240.00', fraction: '1.0', net_r: '1.92' }],
    net_rr: '1.92R',
    invalidation_note: '无机会：1D 处于震荡区间，不符合 顺势准入条件，禁止任何执行草案升级',
    fixed_r_default_pct: '2.0',
    precomputed_drafts: {},
  },
];

export const OPS_SNAPSHOT: OpsSnapshot = {
  as_of_ms: FIXTURE_NOW_MS,
  gates: [
    { key: 'TRADE_MODE', value: 'DISABLED', severity: 'locked' },
    { key: 'LIVE_TRADING', value: 'FALSE', severity: 'locked' },
    { key: 'HOLDOUT', value: 'LOCKED (2026-05-01 UTC)', severity: 'locked' },
    { key: 'S9_CANDIDATE', value: 'DEFAULT_OFF / SHADOW_ONLY', severity: 'info' },
    { key: 'F2-B_EVENT', value: 'CLOSED', severity: 'info' },
  ],
  radar: { status: 'AVAILABLE', tick_state: 'OK', cycles: 148, last_ms: FIXTURE_NOW_MS - 15000 },
  guardian: { status: 'AVAILABLE', tick_state: 'WARN_1_OPEN', cycles: 96, last_ms: FIXTURE_NOW_MS - 22000 },
  transport: { wire_failure_rate: '0.012', runs: 250, failures: 3, window_label: '60m rolling' },
  databases: [
    { name: 'operator/decision.sqlite', mode: 'RO · DELETE', size_kb: 428, status: 'AVAILABLE' },
    { name: 'operator/market_evidence.sqlite', mode: 'RO · DELETE', size_kb: 18420, status: 'AVAILABLE' },
    { name: 'radar/account_context.sqlite', mode: 'RO · DELETE', size_kb: 312, status: 'AVAILABLE' },
    { name: 'radar/guardian_ticks.sqlite', mode: 'RO · DELETE', size_kb: 640, status: 'AVAILABLE' },
    { name: 'workspace/workspace_state.sqlite', mode: 'RO · DELETE', size_kb: 196, status: 'AVAILABLE' },
    { name: 'terminal/terminal_app.sqlite', mode: 'RW · quant-api', size_kb: 128, status: 'AVAILABLE' },
  ],
  incidents: [
    {
      id: 'INC-20261212-XRP',
      alert_type: 'STOP_COVERAGE_UNKNOWN',
      symbol: 'XRPUSDT',
      severity: 'WARN',
      state: 'OPEN',
      ack_status: 'UNKNOWN',
      last_seen_ms: FIXTURE_NOW_MS - 45000,
      summary: '观察外持仓 XRP (+375.0) 未检出普通或条件保护止损；未收到人工确认。',
    },
    {
      id: 'INC-20261211-WIRE',
      alert_type: 'TLS_OR_WIRE_FAILURE_SPIKE',
      symbol: 'SYSTEM',
      severity: 'WARN',
      state: 'RESOLVED',
      ack_status: 'HUMAN_ACK',
      last_seen_ms: FIXTURE_NOW_MS - 19 * 3600 * 1000,
      summary: '上游公开行情短时抖动 (3/250)，已自动恢复；未影响只读快照。',
    },
  ],
  ai_option_c: {
    status: 'UNAVAILABLE',
    reason: '演示模式仅展示本地数据摘要。',
    tools_registered: [
      'get_market_context',
      'get_opportunities',
      'get_risk_summary',
      'get_journal_summary',
      'get_scorecard',
      'draft_trade_plan (draft-only)',
    ],
  },
};
