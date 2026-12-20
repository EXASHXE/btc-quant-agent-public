import type {
  DisplayCurrency,
  FrameKey,
  OpportunityRecord,
  OrderRecord,
  PositionRecord,
  TradeOrderState,
} from '../types/terminal';
import { formatMoney, formatPrice, isValidDecimal } from '../utils/format';
import type { TpTargetConfig } from './simEngine';

export type ThemePref = 'ancient' | 'ancient-light' | 'ouroboros' | 'system';
export type ResolvedTheme = 'light' | 'dark' | 'green' | 'ancient' | 'ancient-light' | 'ouroboros';
export type R42Tab = 'account' | 'market' | 'opportunities' | 'system';
export type PositionLayoutMode = 'cards' | 'table';

export const R42_THEME_KEY = 'quant-r42-theme';
export const R42_POS_LAYOUT_KEY = 'quant-r42-pos-layout';

export function resolveTheme(pref: ThemePref): ResolvedTheme {
  if (pref !== 'system') return pref;
  return window.matchMedia?.('(prefers-color-scheme: light)').matches ? 'ancient-light' : 'ouroboros';
}

export function readInitialThemePref(): ThemePref {
  try {
    const saved = new URLSearchParams(window.location.search).get('theme') || localStorage.getItem(R42_THEME_KEY);
    if (saved === 'ancient' || saved === 'ancient-light' || saved === 'system') return saved;
  } catch { /* use default */ }
  return 'ouroboros';
}

export function readInitialTab(): R42Tab {
  try {
    const q = new URLSearchParams(window.location.search).get('tab');
    if (q === 'account' || q === 'market' || q === 'opportunities' || q === 'system') return q;
  } catch {
    // ignore
  }
  return 'account';
}

export function readInitialPosLayout(): PositionLayoutMode {
  try {
    const q = new URLSearchParams(window.location.search).get('posLayout');
    if (q === 'cards' || q === 'table') return q;
    const saved = localStorage.getItem(R42_POS_LAYOUT_KEY);
    if (saved === 'cards' || saved === 'table') return saved;
  } catch {
    // ignore
  }
  return 'cards';
}

export function baseAsset(symbol: string): string {
  return symbol === 'XRPUSDT' ? '瑞波币' : symbol.replace('USDT', '');
}

export function splitEquityParts(
  raw: string,
  hide: boolean,
  currency: DisplayCurrency
): { whole: string; frac: string } {
  if (hide) return { whole: '••••••', frac: '' };
  const formatted = formatMoney(raw, { hide: false, currency });
  const idx = formatted.lastIndexOf('.');
  if (idx === -1) return { whole: formatted, frac: '' };
  return { whole: formatted.slice(0, idx), frac: formatted.slice(idx) };
}

export function marginModeText(mode: 'ISOLATED' | 'CROSS'): string {
  return mode === 'ISOLATED' ? '逐仓' : '全仓';
}

export function sideText(side: 'LONG' | 'SHORT'): string {
  return side === 'LONG' ? '做多' : '做空';
}

export function sideShort(side: 'LONG' | 'SHORT'): string {
  return side === 'LONG' ? '多' : '空';
}

export function orderSideText(side: 'BUY' | 'SELL'): string {
  return side === 'BUY' ? '买入' : '卖出';
}

export function orderTypeText(ord: OrderRecord): string {
  switch (ord.order_type) {
    case 'STOP_MARKET':
      return '条件止损';
    case 'TAKE_PROFIT_MARKET':
      return '条件止盈';
    case 'LIMIT':
      return '限价单';
    case 'MARKET':
      return '市价单';
  }
}

export function orderStatusText(
  status: OrderRecord['status'],
  filledQty?: string,
  lifecycle?: TradeOrderState
): string {
  if (lifecycle === 'UNKNOWN') return '状态未知 · 需对账';
  switch (status) {
    case 'NEW':
      return '挂单等待';
    case 'PARTIALLY_FILLED':
      return '部分成交';
    case 'FILLED':
      return '已成交';
    case 'CANCELED':
      return filledQty && Number(filledQty) > 0 ? '部成后撤单' : '已撤销';
    case 'EXPIRED':
      return '已过期';
    case 'REJECTED':
      return '风控拒绝';
  }
}

export function regimeText(regime: 'TREND_UP' | 'TREND_DOWN' | 'RANGE'): string {
  switch (regime) {
    case 'TREND_UP':
      return '多头趋势';
    case 'TREND_DOWN':
      return '空头趋势';
    case 'RANGE':
      return '区间震荡';
  }
}

export function regimeShort(regime: 'TREND_UP' | 'TREND_DOWN' | 'RANGE'): string {
  switch (regime) {
    case 'TREND_UP':
      return '偏多';
    case 'TREND_DOWN':
      return '偏空';
    case 'RANGE':
      return '震荡';
  }
}

export function frameRoleText(frame: FrameKey): string {
  switch (frame) {
    case '1d':
      return '背景';
    case '4h':
      return '状态';
    case '1h':
      return '结构';
    case '15m':
      return '触发';
    case '5m':
      return '执行';
  }
}

export function oppStatusText(status: OpportunityRecord['market_status']): string {
  switch (status) {
    case 'ELIGIBLE':
      return '可审查';
    case 'WATCH':
      return '观察中';
    case 'NO_SETUP':
      return '无机会';
  }
}

export function oppFamilyText(family: string): string {
  switch (family) {
    case 'TREND_PULLBACK':
      return '趋势回踩';
    case 'EARLY_CONTINUATION':
      return '延续观察';
    case 'REGIME_CONFLICT':
      return '周期冲突';
    default:
      return '其他策略';
  }
}

export function bindingConstraintText(
  binding: 'PER_TRADE_RISK_BUDGET' | 'PORTFOLIO_RISK_BUDGET' | 'AVAILABLE_MARGIN' | 'LEVERAGE_CAP'
): string {
  switch (binding) {
    case 'PER_TRADE_RISK_BUDGET':
      return '单笔 Fixed-R 预算上限';
    case 'PORTFOLIO_RISK_BUDGET':
      return '组合 6% 风险余量上限';
    case 'AVAILABLE_MARGIN':
      return '可用保证金上限';
    case 'LEVERAGE_CAP':
      return '组合 5 倍杠杆上限';
  }
}

export function formatShortStamp(ms: number): string {
  const d = new Date(ms);
  const mm = String(d.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(d.getUTCDate()).padStart(2, '0');
  const hh = String(d.getUTCHours()).padStart(2, '0');
  const min = String(d.getUTCMinutes()).padStart(2, '0');
  return `${mm}-${dd} ${hh}:${min}`;
}

export function tradeStateLabel(state: TradeOrderState): string {
  const map: Record<TradeOrderState, string> = {
    DRAFT: '参数草案',
    PREVIEWED: '核对预览',
    CONFIRMED: '已确认',
    SUBMITTING: '提交中',
    ACKNOWLEDGED: '已受理（挂单未成交）',
    PARTIALLY_FILLED: '部分成交',
    FILLED: '全部成交',
    CANCELED: '已撤销',
    EXPIRED: '已过期',
    UNKNOWN: '状态未知（已锁重发）',
    REJECTED: '风控拒绝',
  };
  return map[state];
}

export function validateMultiTpSl(
  position: PositionRecord,
  slInput: string,
  tpLegs: TpTargetConfig[]
): { errors: string[]; warnings: string[] } {
  const errors: string[] = [];
  const warnings: string[] = [];
  const mark = Number(position.mark_price);
  const hasSl = slInput.trim().length > 0;
  const activeTps = tpLegs.filter((l) => l.price.trim().length > 0);

  if (!hasSl && activeTps.length === 0) {
    errors.push('请至少设置止损价或一个止盈目标。');
    return { errors, warnings };
  }

  let slNum: number | null = null;
  if (hasSl) {
    if (!isValidDecimal(slInput) || Number(slInput) <= 0) {
      errors.push('止损触发价需为大于 0 的有效数字。');
    } else {
      slNum = Number(slInput);
      if (position.side === 'LONG' && slNum >= mark) {
        errors.push(`多仓止损价（${slInput}）必须低于当前标记价（${position.mark_price}）。`);
      }
      if (position.side === 'SHORT' && slNum <= mark) {
        errors.push(`空仓止损价（${slInput}）必须高于当前标记价（${position.mark_price}）。`);
      }
    }
  } else {
    warnings.push('未设置止损价：该持仓将失去止损保护并阻断组合 Fixed-R 净余量核算，建议优先配置止损（SL-First）。');
  }

  let allocSum = 0;
  activeTps.forEach((leg, idx) => {
    const label = `止盈目标 TP${idx + 1}`;
    if (!isValidDecimal(leg.price) || Number(leg.price) <= 0) {
      errors.push(`${label} 的价格需为大于 0 的有效数字。`);
    } else {
      const tpNum = Number(leg.price);
      if (position.side === 'LONG' && tpNum <= mark) {
        errors.push(`多仓 ${label}（${leg.price}）必须高于当前标记价（${position.mark_price}）。`);
      }
      if (position.side === 'SHORT' && tpNum >= mark) {
        errors.push(`空仓 ${label}（${leg.price}）必须低于当前标记价（${position.mark_price}）。`);
      }
      if (slNum !== null) {
        if (position.side === 'LONG' && slNum >= tpNum) {
          errors.push(`止损价不得高于或等于 ${label}。`);
        }
        if (position.side === 'SHORT' && slNum <= tpNum) {
          errors.push(`止损价不得低于或等于 ${label}。`);
        }
      }
    }

    if (!isValidDecimal(leg.allocPct) || Number(leg.allocPct) <= 0 || Number(leg.allocPct) > 100) {
      errors.push(`${label} 的平仓比例需在 1% 至 100% 之间。`);
    } else {
      allocSum += Number(leg.allocPct);
    }
  });

  if (allocSum > 100.0001) {
    errors.push(`分批止盈比例合计 ${allocSum.toFixed(0)}% 超出 100% 持仓上限（仅减仓约束）。`);
  }

  if (position.sl_price && hasSl && slInput.trim() !== position.sl_price) {
    warnings.push('更新止损时，系统将先确认新止损单生效再撤销旧单；若交易所不支持原子替换会显式提示空窗风险。');
  }

  return { errors, warnings };
}

export function estimatePricePnl(
  position: PositionRecord,
  targetPriceStr: string,
  fraction = 1
): string | null {
  if (!isValidDecimal(targetPriceStr)) return null;
  const target = Number(targetPriceStr);
  const entry = Number(position.entry_price);
  const qty = Number(position.qty) * fraction;
  if (!Number.isFinite(target) || !Number.isFinite(entry) || !Number.isFinite(qty) || target <= 0) {
    return null;
  }
  const diff = position.side === 'LONG' ? target - entry : entry - target;
  return (diff * qty).toFixed(2);
}

export function humanizeTimelineTitle(title: string): string {
  return title
    .replace(/\s*\(ORD-[A-Z0-9-]+\)/g, '')
    .replace(/ALGO STOP_MARKET @/g, '条件止损触发价')
    .replace(/SL-First 保护单已挂出/g, '已附加保护性止损')
    .replace(/Layer 2 快照检出观察外持仓/g, '账户快照检出观察外持仓');
}

export function formatPctDistance(current: string, target: string): string {
  const c = Number(current);
  const t = Number(target);
  if (!Number.isFinite(c) || !Number.isFinite(t) || c <= 0) return '—';
  const pct = ((t - c) / c) * 100;
  return `${pct >= 0 ? '+' : ''}${pct.toFixed(2)}%`;
}

export function formatEntryPositionText(markStr: string, lowStr: string, highStr: string): {
  label: string;
  shortLabel: string;
  tone: 'in' | 'near' | 'away';
} {
  const m = Number(markStr);
  const lo = Number(lowStr);
  const hi = Number(highStr);
  if (!Number.isFinite(m) || !Number.isFinite(lo) || !Number.isFinite(hi)) {
    return { label: '参考价位待更新', shortLabel: '待更新', tone: 'away' };
  }
  if (m >= lo && m <= hi) {
    return { label: `现价 ${formatPrice(markStr)} 已位于入场带内`, shortLabel: '已在入场带内', tone: 'in' };
  }
  if (m > hi) {
    const dist = (((m - hi) / hi) * 100).toFixed(2);
    return {
      label: `现价高于入场带上限 +${dist}%`,
      shortLabel: `高于入场带 +${dist}%`,
      tone: Number(dist) <= 1.2 ? 'near' : 'away',
    };
  }
  const dist = (((lo - m) / lo) * 100).toFixed(2);
  return {
    label: `现价低于入场带下限 -${dist}%`,
    shortLabel: `低于入场带 -${dist}%`,
    tone: Number(dist) <= 1.2 ? 'near' : 'away',
  };
}
