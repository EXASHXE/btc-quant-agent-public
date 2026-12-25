import type { DisplayCurrency, RoiBasis } from '../../types/terminal';
import { formatMoney, formatPct, formatPrice, signedTone } from '../../utils/format';
import { baseAsset, marginModeText, sideShort, sideText, type PositionLayoutMode } from '../helpers';
import { AssetIcon, IconChevronRight } from '../Icons';
import type { DerivedPosition } from '../simEngine';
import type { R42ActionTarget, R42DetailSelection } from './types';

interface PositionsSectionProps {
  totalPositions: number;
  positions: DerivedPosition[];
  hasActiveFilters: boolean;
  isMobile: boolean;
  posLayout: PositionLayoutMode;
  roiBasis: RoiBasis;
  hide: boolean;
  currency: DisplayCurrency;
  onClearFilters: () => void;
  onSelectDetail: (sel: R42DetailSelection) => void;
  onManage: (target: R42ActionTarget) => void;
}

export function PositionsSection({
  totalPositions,
  positions,
  hasActiveFilters,
  isMobile,
  posLayout,
  roiBasis,
  hide,
  currency,
  onClearFilters,
  onSelectDetail,
  onManage,
}: PositionsSectionProps) {
  if (positions.length === 0) {
    return (
      <div className="r42-empty">
        <p>{totalPositions === 0 ? '当前暂无在途持仓' : '没有符合当前筛选条件的持仓'}</p>
        {hasActiveFilters && (
          <button type="button" className="r42-btn subtle sm" onClick={onClearFilters}>
            清除筛选
          </button>
        )}
      </div>
    );
  }

  if (!isMobile || posLayout === 'table') {
    if (posLayout === 'cards') {
      /* DESKTOP MODULAR POSITION GRID (2-Col Purpose-Built Desk Modules) */
      return (
        <div className="r42-pos-grid" data-testid="positions-cards-grid">
          {positions.map((pos) => {
            const roi = roiBasis === 'margin' ? pos.roi_margin_pct : pos.roi_notional_pct;
            return (
              <article
                key={pos.position_id}
                className={`r42-pos-module ${pos.stop_risk_status !== 'BOUNDED' ? 'is-unprotected' : ''}`}
                onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
                data-testid={`pos-row-${pos.symbol}`}
              >
                {/* Row 1: Asset Identity + Headline Unrealized PnL & ROI */}
                <div className="r42-pm-head">
                  <div className="r42-sym-cell">
                    <AssetIcon symbol={pos.symbol} size={30} />
                    <div>
                      <div className="r42-sym-line">
                        <strong className="r42-sym-name">{baseAsset(pos.symbol)} 永续</strong>
                        <span className={`r42-pill ${pos.side === 'LONG' ? 'long' : 'short'}`}>
                          {sideText(pos.side)} {pos.leverage}x
                        </span>
                        <span className="r42-sub-tag">{marginModeText(pos.margin_mode)}</span>
                        {pos.off_universe && <span className="r42-pill warn">观察外</span>}
                        {pos.active_close_orders.length > 0 && (
                          <span className="r42-pill accent">挂单平仓 {pos.active_close_orders.length}</span>
                        )}
                      </div>
                      <div className="r42-row-sub">持仓 {pos.duration_label}</div>
                    </div>
                  </div>

                  <div className="r42-pm-pnl right r42-num">
                    <div className={`r42-pm-pnl-val ${hide ? '' : signedTone(pos.unrealized_pnl_usdt)}`}>
                      {formatMoney(pos.unrealized_pnl_usdt, { hide, currency, signed: true })}{' '}
                      <span>{currency}</span>
                    </div>
                    <div className={`r42-pm-roi ${hide ? '' : signedTone(roi)}`}>
                      {roiBasis === 'margin' ? '保证金' : '名义'} ROI {formatPct(roi, hide)}
                    </div>
                  </div>
                </div>

                {/* Row 2: 4-Column Hairline Telemetry Grid */}
                <div className="r42-pm-telemetry r42-num">
                  <div>
                    <span>持仓量 / 敞口</span>
                    <strong data-testid={`pos-qty-${pos.symbol}`}>
                      {hide ? '••••' : pos.qty} {baseAsset(pos.symbol)}
                    </strong>
                    <em>
                      {formatMoney(pos.notional_usdt, { hide, currency })} {currency}
                    </em>
                  </div>
                  <div>
                    <span>开仓 / 标记价</span>
                    <strong>{formatPrice(pos.entry_price, hide)}</strong>
                    <em>标记 {formatPrice(pos.mark_price, hide)}</em>
                  </div>
                  <div>
                    <span>保证金 / 强平价</span>
                    <strong>{formatMoney(pos.margin_usdt, { hide, currency })}</strong>
                    <em className={pos.liquidation_price ? 'r42-warn-text' : ''}>
                      强平 {pos.liquidation_price ? formatPrice(pos.liquidation_price, hide) : '—'}
                    </em>
                  </div>
                  <div className="right">
                    <span>1R 止损风险</span>
                    <strong
                      className={pos.stop_risk_usdt ? '' : 'r42-warn-text'}
                      data-testid={`pos-risk-${pos.symbol}`}
                    >
                      {pos.stop_risk_usdt
                        ? `${formatMoney(pos.stop_risk_usdt, { hide, currency })}`
                        : '未受保护'}
                    </strong>
                    <em>{pos.stop_distance_pct ? `距止损 ${pos.stop_distance_pct}%` : '风险无上限'}</em>
                  </div>
                </div>

                {/* Row 3: Protection Status + Inline Actions */}
                <div className="r42-pm-foot" onClick={(e) => e.stopPropagation()}>
                  <div className="r42-pm-prot r42-num" data-testid={`pos-prot-${pos.symbol}`}>
                    <span className={`r42-pm-dot ${pos.sl_price ? 'ok' : 'warn'}`} />
                    <span className={pos.sl_price ? '' : 'r42-warn-text'}>
                      {pos.sl_price ? `SL ${formatPrice(pos.sl_price, hide)}` : '未设止损'}
                    </span>
                    <span className="r42-perf-dot" />
                    <span className="r42-muted-xs">
                      {pos.tp_targets.length > 1
                        ? `${pos.tp_targets.length} 档止盈 (${formatPrice(pos.tp_targets[0].price, hide)}…)`
                        : pos.tp_targets.length === 1
                        ? `TP ${formatPrice(pos.tp_targets[0].price, hide)}`
                        : '未设止盈'}
                    </span>
                  </div>

                  <div className="r42-row-actions">
                    <button
                      type="button"
                      className="r42-btn ghost sm"
                      onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
                    >
                      分析
                    </button>
                    <button
                      type="button"
                      className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'} sm`}
                      onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
                      data-testid={`btn-tpsl-${pos.symbol}`}
                    >
                      止盈止损
                    </button>
                    <button
                      type="button"
                      className="r42-btn danger-soft sm"
                      onClick={() => onManage({ action: 'CLOSE_POSITION', positionId: pos.position_id })}
                      data-testid={`btn-close-${pos.symbol}`}
                    >
                      平仓
                    </button>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      );
    }

    /* DESKTOP COMPACT TABLE VIEW (Switchable Alternative) */
    return (
      <div className="r42-table-wrap">
        <table className="r42-table" data-testid="positions-table">
          <thead>
            <tr>
              <th>合约与方向</th>
              <th className="right">持仓量 / 名义敞口</th>
              <th className="right">开仓均价 / 标记价</th>
              <th className="right">保证金 / 强平价</th>
              <th className="right">未实现盈亏 ({roiBasis === 'margin' ? '保证金 ROI' : '名义 ROI'})</th>
              <th className="right">止损保护 / 1R 风险</th>
              <th className="right">管理</th>
            </tr>
          </thead>
          <tbody>
            {positions.map((pos) => {
              const roi = roiBasis === 'margin' ? pos.roi_margin_pct : pos.roi_notional_pct;
              return (
                <tr
                  key={pos.position_id}
                  onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
                  data-testid={`pos-row-${pos.symbol}`}
                >
                  <td>
                    <div className="r42-sym-cell">
                      <AssetIcon symbol={pos.symbol} size={28} />
                      <div>
                        <div className="r42-sym-line">
                          <strong className="r42-sym-name">{baseAsset(pos.symbol)}</strong>
                          <span className={`r42-pill ${pos.side === 'LONG' ? 'long' : 'short'}`}>
                            {sideText(pos.side)} {pos.leverage}x
                          </span>
                          <span className="r42-sub-tag">{marginModeText(pos.margin_mode)}</span>
                          {pos.off_universe && <span className="r42-pill warn">观察外</span>}
                        </div>
                        <div className="r42-row-sub">
                          持仓 {pos.duration_label}
                          {pos.active_close_orders.length > 0 && (
                            <span className="r42-pending-tag">
                              · 挂单平仓 {pos.active_close_orders.length} 笔
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                  </td>
                  <td className="right r42-num">
                    <div className="r42-cell-strong" data-testid={`pos-qty-${pos.symbol}`}>
                      {hide ? '••••' : pos.qty} {baseAsset(pos.symbol)}
                    </div>
                    <div className="r42-row-sub">
                      {formatMoney(pos.notional_usdt, { hide, currency })} {currency}
                    </div>
                  </td>
                  <td className="right r42-num">
                    <div className="r42-cell-strong">{formatPrice(pos.entry_price, hide)}</div>
                    <div className="r42-row-sub">标记 {formatPrice(pos.mark_price, hide)}</div>
                  </td>
                  <td className="right r42-num">
                    <div className="r42-cell-strong">{formatMoney(pos.margin_usdt, { hide, currency })}</div>
                    <div className="r42-row-sub">
                      强平{' '}
                      <span className={pos.liquidation_price ? 'r42-warn-text' : ''}>
                        {pos.liquidation_price ? formatPrice(pos.liquidation_price, hide) : '—'}
                      </span>
                    </div>
                  </td>
                  <td className="right r42-num">
                    <div className={`r42-pnl-strong ${hide ? '' : signedTone(pos.unrealized_pnl_usdt)}`}>
                      {formatMoney(pos.unrealized_pnl_usdt, { hide, currency, signed: true })} {currency}
                    </div>
                    <div className={`r42-row-sub ${hide ? '' : signedTone(roi)}`}>{formatPct(roi, hide)}</div>
                  </td>
                  <td className="right r42-num" data-testid={`pos-prot-${pos.symbol}`}>
                    <div className={pos.sl_price ? 'r42-cell-strong' : 'r42-warn-text r42-cell-strong'}>
                      {pos.sl_price ? `SL ${formatPrice(pos.sl_price, hide)}` : '未设止损'}
                    </div>
                    <div className="r42-row-sub" data-testid={`pos-risk-${pos.symbol}`}>
                      {pos.stop_risk_usdt
                        ? `风险 ${formatMoney(pos.stop_risk_usdt, { hide, currency })}`
                        : '未受保护'}
                      {pos.tp_targets.length > 1
                        ? ` · ${pos.tp_targets.length} 档止盈`
                        : pos.tp_targets.length === 1
                        ? ` · TP ${formatPrice(pos.tp_targets[0].price, hide)}`
                        : ''}
                    </div>
                  </td>
                  <td className="right" onClick={(e) => e.stopPropagation()}>
                    <div className="r42-row-actions">
                      <button
                        type="button"
                        className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'} sm`}
                        onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
                        data-testid={`btn-tpsl-${pos.symbol}`}
                      >
                        止盈止损
                      </button>
                      <button
                        type="button"
                        className="r42-btn danger-soft sm"
                        onClick={() => onManage({ action: 'CLOSE_POSITION', positionId: pos.position_id })}
                        data-testid={`btn-close-${pos.symbol}`}
                      >
                        平仓
                      </button>
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    );
  }

  /* Native Mobile Position Cards */
  return (
    <div className="r42-m-cards">
      {positions.map((pos) => {
        const roi = roiBasis === 'margin' ? pos.roi_margin_pct : pos.roi_notional_pct;
        return (
          <article
            key={pos.position_id}
            className={`r42-pos-card ${pos.stop_risk_status !== 'BOUNDED' ? 'is-unprotected' : ''}`}
            onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
            data-testid={`m-pos-card-${pos.symbol}`}
          >
            <div className="r42-pos-card-top">
              <div className="r42-sym-line">
                <AssetIcon symbol={pos.symbol} size={24} />
                <strong className="r42-sym-name">{baseAsset(pos.symbol)} 永续</strong>
                <span className={`r42-pill ${pos.side === 'LONG' ? 'long' : 'short'}`}>
                  {sideShort(pos.side)} · {marginModeText(pos.margin_mode)} {pos.leverage}x
                </span>
                {pos.off_universe && <span className="r42-pill warn">观察外</span>}
              </div>
              <span className="r42-card-more">
                分析 <IconChevronRight size={13} />
              </span>
            </div>

            <div className="r42-pos-card-pnl r42-num">
              <div>
                <span>未实现盈亏 ({currency})</span>
                <strong className={hide ? '' : signedTone(pos.unrealized_pnl_usdt)}>
                  {formatMoney(pos.unrealized_pnl_usdt, { hide, currency, signed: true })}
                </strong>
              </div>
              <div className="right">
                <span>收益率 ({roiBasis === 'margin' ? '保证金' : '名义'})</span>
                <strong className={hide ? '' : signedTone(roi)}>{formatPct(roi, hide)}</strong>
              </div>
            </div>

            <div className="r42-pos-card-metrics r42-num">
              <div>
                <span>持仓量</span>
                <strong data-testid={`pos-qty-${pos.symbol}`}>
                  {hide ? '••••' : pos.qty} {baseAsset(pos.symbol)}
                </strong>
              </div>
              <div>
                <span>开仓均价</span>
                <strong>{formatPrice(pos.entry_price, hide)}</strong>
              </div>
              <div className="right">
                <span>标记价格</span>
                <strong>{formatPrice(pos.mark_price, hide)}</strong>
              </div>
            </div>

            <div className="r42-pos-card-prot r42-num">
              <span className={pos.stop_risk_status === 'BOUNDED' ? '' : 'r42-warn-text'}>
                {pos.sl_price === null
                  ? '未设止损'
                  : pos.stop_risk_status !== 'BOUNDED'
                  ? '止损保护不完整'
                  : `SL ${formatPrice(pos.sl_price, hide)}`}
                {pos.tp_targets.length > 1
                  ? ` · ${pos.tp_targets.length}档TP`
                  : pos.tp_targets.length === 1
                  ? ` · TP ${formatPrice(pos.tp_targets[0].price, hide)}`
                  : ''}
              </span>
              <span>
                1R{' '}
                <strong className={pos.stop_risk_usdt ? '' : 'r42-warn-text'}>
                  {pos.stop_risk_usdt ? formatMoney(pos.stop_risk_usdt, { hide, currency }) : '无保护'}
                </strong>
              </span>
            </div>

            <div className="r42-pos-card-btns" onClick={(e) => e.stopPropagation()}>
              <button
                type="button"
                className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'} sm`}
                onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
              >
                止盈止损
              </button>
              <button
                type="button"
                className="r42-btn subtle sm"
                onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
              >
                收益详情
              </button>
              <button
                type="button"
                className="r42-btn danger-soft sm"
                onClick={() => onManage({ action: 'CLOSE_POSITION', positionId: pos.position_id })}
              >
                平仓
              </button>
            </div>
          </article>
        );
      })}
    </div>
  );
}
