import { MARKET_SYMBOLS } from '../../data/fixtures';
import type { DisplayCurrency, FrameKey, UniverseSymbol } from '../../types/terminal';
import { formatMoney, formatPct, formatPrice, signedTone } from '../../utils/format';
import type { R42ActionTarget, R42DetailSelection } from '../AccountView';
import { baseAsset, sideText } from '../helpers';
import { IconArrowDownRight, IconArrowUpRight, IconMinus } from '../Icons';
import type { DerivedPosition } from '../simEngine';

export const FRAMES: FrameKey[] = ['5m', '15m', '1h', '4h', '1d'];
export const MATRIX_FRAMES: FrameKey[] = ['1d', '4h', '1h', '15m', '5m'];
export const MARKET_SYMBOL_IDS: readonly UniverseSymbol[] = MARKET_SYMBOLS.map((m) => m.symbol);

export function summarizeAlignment(regimes: Record<FrameKey, 'TREND_UP' | 'TREND_DOWN' | 'RANGE'>): {
  headline: string;
  tone: 'long' | 'short' | 'muted';
} {
  const macro = [regimes['1d'], regimes['4h'], regimes['1h']];
  if (macro.every((r) => r === 'TREND_UP')) {
    return regimes['15m'] === 'TREND_UP'
      ? { headline: '大中小周期多头共振（1D / 4H / 1H / 15m 同向偏多）', tone: 'long' }
      : { headline: '大周期多头对齐（1D / 4H / 1H），短周期 15m 震荡回踩等待触发', tone: 'long' };
  }
  if (macro.every((r) => r === 'TREND_DOWN')) {
    return { headline: '大周期空头共振（1D / 4H / 1H 同步偏空）', tone: 'short' };
  }
  if (regimes['1d'] === 'RANGE' && regimes['4h'] === 'TREND_DOWN') {
    return { headline: '周期分歧：1D 区间震荡与 4H 偏空冲突，不符合顺势准入', tone: 'muted' };
  }
  return { headline: '多周期处于震荡整理阶段，暂无明确顺势共振方向', tone: 'muted' };
}

export function RegimeArrow({ regime, size = 14 }: { regime: 'TREND_UP' | 'TREND_DOWN' | 'RANGE'; size?: number }) {
  if (regime === 'TREND_UP') return <IconArrowUpRight size={size} className="positive" />;
  if (regime === 'TREND_DOWN') return <IconArrowDownRight size={size} className="negative" />;
  return <IconMinus size={size} className="r42-muted-icon" />;
}

export function MarketPosition({
  pos,
  hide,
  currency,
  onSelectDetail,
  onManage,
  mobile = false,
}: {
  pos: DerivedPosition;
  hide: boolean;
  currency: DisplayCurrency;
  mobile?: boolean;
  onSelectDetail: (sel: R42DetailSelection) => void;
  onManage: (target: R42ActionTarget) => void;
}) {
  const money = (v: string | null) => (v === null ? '—' : formatMoney(v, { hide, currency }));
  return (
    <div
      className={'r42-surface r42-side-card ' + (mobile ? 'r42-market-pos-mobile' : '')}
      data-testid="market-active-position"
    >
      <div className="r42-section-head">
        <div className="r42-sym-line">
          <h3>当前持仓</h3>
          <span className={'r42-pill ' + (pos.side === 'LONG' ? 'long' : 'short')}>
            {sideText(pos.side)} {pos.leverage}x
          </span>
        </div>
        <button
          type="button"
          className="r42-link-btn"
          onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
        >
          盈亏分析
        </button>
      </div>
      <div className="r42-market-pos-meta">
        {pos.margin_mode === 'ISOLATED' ? '逐仓' : '全仓'} · 持仓 {pos.duration_label}
      </div>
      <div className="r42-market-pos-hero r42-num">
        <div>
          <small>未实现盈亏 ({currency})</small>
          <strong className={hide ? '' : signedTone(pos.unrealized_pnl_usdt)}>
            {formatMoney(pos.unrealized_pnl_usdt, { hide, currency, signed: true })}
          </strong>
        </div>
        <div className="r42-market-roi">
          <small>保证金 ROI</small>
          <strong className={hide ? '' : signedTone(pos.roi_margin_pct)}>
            {formatPct(pos.roi_margin_pct, hide, true)}
          </strong>
        </div>
      </div>
      <div className="r42-market-pos-grid r42-num">
        <div>
          <span>持仓数量</span>
          <strong>
            {hide ? '••••' : pos.qty} {baseAsset(pos.symbol)}
          </strong>
        </div>
        <div>
          <span>名义敞口 ({currency})</span>
          <strong>{money(pos.notional_usdt)}</strong>
        </div>
        <div>
          <span>开仓均价</span>
          <strong>{formatPrice(pos.entry_price, hide)}</strong>
        </div>
        <div>
          <span>标记价格</span>
          <strong>{formatPrice(pos.mark_price, hide)}</strong>
        </div>
        <div>
          <span>保证金 ({currency})</span>
          <strong>{money(pos.margin_usdt)}</strong>
        </div>
        <div>
          <span>预估强平价</span>
          <strong className="r42-warn-text">
            {pos.liquidation_price ? formatPrice(pos.liquidation_price, hide) : '—'}
          </strong>
        </div>
      </div>
      <div className="r42-market-protection r42-num">
        <div>
          <span>保护止损 SL</span>
          <strong className={pos.sl_price ? '' : 'r42-warn-text'}>
            {pos.sl_price ? formatPrice(pos.sl_price, hide) : '未设置'}
          </strong>
        </div>
        {pos.tp_targets.length ? (
          pos.tp_targets.map((t, i) => (
            <div key={i}>
              <span>止盈 TP{i + 1}</span>
              <strong>{formatPrice(t.price, hide)}</strong>
            </div>
          ))
        ) : (
          <div>
            <span>止盈 TP</span>
            <strong>未设置</strong>
          </div>
        )}
        <div>
          <span>止损风险 ({currency})</span>
          <strong className={pos.stop_risk_status === 'BOUNDED' ? '' : 'r42-warn-text'}>
            {pos.stop_risk_usdt === null ? '未受保护' : money(pos.stop_risk_usdt)}
          </strong>
        </div>
      </div>
      <div className="r42-pos-card-btns cols-2" style={{ marginTop: 12 }}>
        <button
          type="button"
          className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'} sm`}
          onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
        >
          止盈止损
        </button>
        <button
          type="button"
          className="r42-btn danger-soft sm"
          onClick={() => onManage({ action: 'CLOSE_POSITION', positionId: pos.position_id })}
        >
          平仓
        </button>
      </div>
    </div>
  );
}
