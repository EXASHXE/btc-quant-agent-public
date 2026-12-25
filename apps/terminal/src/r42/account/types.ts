import type { CurveMetric, FillRecord, LedgerTab, PeriodKey } from '../../types/terminal';

export type R42DetailSelection =
  | { kind: 'position'; positionId: string }
  | { kind: 'order'; orderId: string }
  | { kind: 'fill'; fill: FillRecord };

export type R42ActionTarget =
  | { action: 'CLOSE_POSITION'; positionId: string }
  | { action: 'SET_TP_SL'; positionId: string }
  | { action: 'AMEND_ORDER'; orderId: string }
  | { action: 'CANCEL_ORDER'; orderId: string };

export type AccountCurveMetric = CurveMetric | 'daily_realized';
export type SideFilter = 'ALL' | 'LONG' | 'SHORT' | 'OFF_UNIVERSE';
export type OrderCatFilter = 'ALL' | 'NORMAL' | 'ALGO';
export type AccountSortBy = 'pnl_desc' | 'notional_desc' | 'updated_desc';

export const LEDGER_TABS: readonly LedgerTab[] = ['positions', 'open_orders', 'order_history', 'fills'];

export const PERIODS: { id: PeriodKey; label: string }[] = [
  { id: '1D', label: '1D' },
  { id: '7D', label: '7D' },
  { id: '30D', label: '30D' },
  { id: '90D', label: '90D' },
  { id: 'ALL', label: '全部' },
];

export const CURVES: { id: AccountCurveMetric; label: string }[] = [
  { id: 'equity', label: '资产净值' },
  { id: 'cum_pnl', label: '累计交易收益' },
  { id: 'daily_realized', label: '每日已实现' },
  { id: 'drawdown', label: '净值回撤' },
  { id: 'fee_funding', label: '费用与资金费' },
];

export function getCurveNote(curveMetric: AccountCurveMetric, period: PeriodKey): string {
  if (curveMetric === 'equity') {
    return period === '30D' || period === '90D' || period === 'ALL'
      ? '含周期内示例入金 +2,000 USDT（与累计交易收益分列核算）'
      : '反映账户总权益变动（含持仓浮盈亏）';
  }
  if (curveMetric === 'cum_pnl') {
    return '已剔除出入金划转，按零基线独立反映累计交易收益';
  }
  if (curveMetric === 'daily_realized') {
    return '按 UTC 日期展示近 14 日已实现盈亏快照；无数据不等于零收益';
  }
  if (curveMetric === 'drawdown') {
    return '水下回撤曲线 · 相对所选周期内净值峰值的回落幅度（0% 为峰值）';
  }
  return '累计净成本阶梯曲线 · 汇总逐期手续费与资金费净流向（正值代表资金费净收入）';
}
