import type { DisplayCurrency } from '../../types/terminal';
import { formatMoney, formatPct, formatPrice, signedTone } from '../../utils/format';
import type { R42ActionTarget } from '../AccountView';
import { TradeDetailChart } from '../Charts';
import { baseAsset, formatShortStamp, humanizeTimelineTitle, marginModeText, sideText, type ResolvedTheme } from '../helpers';
import { AssetIcon, IconAlert, IconBack, IconClose, IconShield } from '../Icons';
import type { DerivedPosition } from '../simEngine';

export function PositionDetailContent({
  positionId,
  positions,
  theme,
  hide,
  currency,
  isMobile,
  chartTab,
  onChangeChartTab,
  onClose,
  onManage,
  onSimulateFill,
}: {
  positionId: string;
  positions: DerivedPosition[];
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  chartTab: 'pnl' | 'price';
  onChangeChartTab: (tab: 'pnl' | 'price') => void;
  onClose: () => void;
  onManage: (target: R42ActionTarget) => void;
  onSimulateFill: (orderId: string, fraction: number) => void;
}) {
  const pos = positions.find((p) => p.position_id === positionId);
  if (!pos) {
    return (
      <>
        <header className="r42-drawer-head">
          <strong>持仓已结算平仓</strong>
          <button type="button" className="r42-icon-btn" onClick={onClose} aria-label="关闭">
            <IconClose size={16} />
          </button>
        </header>
        <div className="r42-drawer-body">
          <div className="r42-unavailable">
            <strong>该持仓已完成全部平仓</strong>
            <p>可在「历史委托」与「成交记录」中查阅完整平仓成交与已实现盈亏结算记录。</p>
          </div>
        </div>
      </>
    );
  }

  const tpChartLines = pos.tp_targets.map((tp, idx) => ({
    label: pos.tp_targets.length > 1 ? `TP${idx + 1}` : '止盈 TP',
    price: tp.price,
  }));

  return (
    <>
      <header className="r42-drawer-head">
        <div className="r42-head-left">
          {isMobile && (
            <button
              type="button"
              className="r42-icon-btn"
              onClick={onClose}
              aria-label="返回账户"
              data-testid="detail-back-btn"
            >
              <IconBack size={18} />
            </button>
          )}
          <AssetIcon symbol={pos.symbol} size={30} />
          <div>
            <div className="r42-sym-line">
              <strong style={{ fontSize: 16 }}>{baseAsset(pos.symbol)} 永续持仓</strong>
              <span className={`r42-pill ${pos.side === 'LONG' ? 'long' : 'short'}`}>
                {sideText(pos.side)} · {marginModeText(pos.margin_mode)} {pos.leverage}x
              </span>
              {pos.off_universe && <span className="r42-pill warn">观察外</span>}
            </div>
            <div className="r42-row-sub">已持仓 {pos.duration_label}</div>
          </div>
        </div>
        {!isMobile && (
          <button
            type="button"
            className="r42-icon-btn"
            onClick={onClose}
            aria-label="关闭持仓详情"
            data-testid="detail-close-btn"
          >
            <IconClose size={17} />
          </button>
        )}
      </header>

      <div className="r42-drawer-body">
        <div className="r42-detail-summary r42-num">
          <div className="r42-detail-summary-top">
            <div>
              <div className="r42-label">单笔净盈亏（扣除费用与资金费）</div>
              <div className={`r42-detail-big ${hide ? '' : signedTone(pos.net_pnl_usdt)}`}>
                {formatMoney(pos.net_pnl_usdt, { hide, currency, signed: true })}
                <span>{currency}</span>
              </div>
            </div>
            <div className="r42-detail-roi-pair right">
              <div>
                <span>保证金 ROI</span>
                <strong className={hide ? '' : signedTone(pos.roi_margin_pct)}>
                  {formatPct(pos.roi_margin_pct, hide)}
                </strong>
              </div>
              <div>
                <span>名义 ROI</span>
                <strong className={hide ? '' : signedTone(pos.roi_notional_pct)}>
                  {formatPct(pos.roi_notional_pct, hide)}
                </strong>
              </div>
            </div>
          </div>

          <div className="r42-waterfall" data-testid="pnl-waterfall">
            <div>
              <span>当前浮盈</span>
              <strong className={hide ? '' : signedTone(pos.unrealized_pnl_usdt)}>
                {formatMoney(pos.unrealized_pnl_usdt, { hide, currency, signed: true })}
              </strong>
            </div>
            <span className="r42-wf-op">+</span>
            <div>
              <span>已实现</span>
              <strong className={hide ? '' : signedTone(pos.realized_pnl_usdt)}>
                {formatMoney(pos.realized_pnl_usdt, { hide, currency, signed: true })}
              </strong>
            </div>
            <span className="r42-wf-op">=</span>
            <div>
              <span>交易毛盈亏</span>
              <strong className={hide ? '' : signedTone(pos.gross_pnl_usdt)}>
                {formatMoney(pos.gross_pnl_usdt, { hide, currency, signed: true })}
              </strong>
            </div>
            <span className="r42-wf-op">·</span>
            <div>
              <span>费 / 资金费</span>
              <strong>
                {formatMoney(pos.fees_usdt, { hide, currency, signed: true })} /{' '}
                {formatMoney(pos.funding_usdt, { hide, currency, signed: true })}
              </strong>
            </div>
          </div>
        </div>

        {!pos.history_available ? (
          <div className="r42-unavailable" data-testid="missing-history-state">
            <div className="r42-unavail-head">
              <IconAlert size={16} />
              <strong>单笔历史盈亏轨迹暂不可用</strong>
            </div>
            <p>
              观察外持仓当前仅接入实时账户快照，尚未拉取逐笔成交与分钟级盈亏序列。系统严禁基于单点快照插值或合成历史曲线。
            </p>
          </div>
        ) : (
          <div className="r42-detail-chart">
            <div className="r42-toolbar" style={{ marginBottom: 8 }}>
              <div className="r42-underline-tabs compact" role="tablist" aria-label="持仓分析图表">
                <button
                  type="button"
                  role="tab"
                  aria-selected={chartTab === 'pnl'}
                  className={`r42-utab ${chartTab === 'pnl' ? 'active' : ''}`}
                  onClick={() => onChangeChartTab('pnl')}
                >
                  交易毛盈亏轨迹
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={chartTab === 'price'}
                  className={`r42-utab ${chartTab === 'price' ? 'active' : ''}`}
                  onClick={() => onChangeChartTab('price')}
                >
                  成交与保护价位
                </button>
              </div>
            </div>
            <TradeDetailChart
              mode={chartTab}
              pnlSeries={pos.pnl_series}
              priceBars={pos.price_bars}
              fillMarkers={pos.fill_markers}
              entryPrice={pos.entry_price}
              slPrice={pos.sl_price}
              tpPrices={tpChartLines}
              markPrice={pos.mark_price}
              theme={theme}
              hide={hide}
              height={isMobile ? 205 : 228}
            />
            <div className="r42-muted-xs" style={{ marginTop: 6 }}>
              {chartTab === 'pnl'
                ? `曲线按真实持仓毛盈亏（未实现 + 已实现，基线终点 ${pos.pnl_series[pos.pnl_series.length - 1]?.total.toFixed(2) ?? '—'}）绘制，未凭空摊分逐小时手续费与资金费。`
                : '箭头标注开仓与减仓成交点，水平线与右侧价格轴同尺对齐。'}
            </div>
          </div>
        )}

        {/* Synchronized Protection + Stop-Distance Risk */}
        <div className="r42-detail-section">
          <div className="r42-section-head">
            <h3>保护方案与 1R 止损风险</h3>
            <button
              type="button"
              className="r42-link-btn"
              onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
            >
              调整止盈止损
            </button>
          </div>
          <div className={`r42-guard-banner ${pos.sl_price ? 'ok' : 'warn'}`}>
            <div className="r42-guard-row">
              {pos.sl_price ? <IconShield size={15} /> : <IconAlert size={15} />}
              <span>{pos.protection_detail}</span>
            </div>
          </div>
          {(pos.sl_price || pos.tp_targets.length > 0) && (
            <div className="r42-prot-list r42-num">
              {pos.sl_price && (
                <div className="r42-prot-row">
                  <span className="r42-pill short">保护止损 SL</span>
                  <strong>{formatPrice(pos.sl_price, hide)}</strong>
                  <span className="r42-muted-xs">
                    覆盖 {hide ? '••••' : pos.sl_covered_qty} · 1R 风险{' '}
                    {pos.stop_risk_usdt ? `${formatMoney(pos.stop_risk_usdt, { hide, currency })} ${currency}` : '异常'}
                  </span>
                </div>
              )}
              {pos.tp_targets.map((tp, idx) => (
                <div className="r42-prot-row" key={tp.id}>
                  <span className="r42-pill long">止盈 TP{idx + 1}</span>
                  <strong>{formatPrice(tp.price, hide)}</strong>
                  <span className="r42-muted-xs">
                    比例 {tp.allocPct}%{tp.qty ? ` · ${hide ? '••••' : tp.qty}` : ''}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>

        {pos.active_close_orders.length > 0 && (
          <div className="r42-detail-section">
            <div className="r42-section-head">
              <h3>进行中的平仓委托 ({pos.active_close_orders.length})</h3>
            </div>
            <div className="r42-prot-list r42-num">
              {pos.active_close_orders.map((ord) => (
                <div className="r42-prot-row" key={ord.order_id}>
                  <span>
                    限价 {formatPrice(ord.price, hide)} · {ord.filled_qty}/{ord.qty}
                  </span>
                  <div style={{ display: 'flex', gap: 6 }}>
                    <button
                      type="button"
                      className="r42-btn subtle sm"
                      onClick={() => onSimulateFill(ord.order_id, 1)}
                    >
                      模拟成交
                    </button>
                    <button
                      type="button"
                      className="r42-btn danger-soft sm"
                      onClick={() => onManage({ action: 'CANCEL_ORDER', orderId: ord.order_id })}
                    >
                      撤单
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="r42-detail-section">
          <div className="r42-section-head">
            <h3>持仓参数</h3>
          </div>
          <div className="r42-ledger-kv r42-num">
            <div>
              <span>持仓数量 / 名义敞口</span>
              <strong>
                {hide ? '••••' : pos.qty} {baseAsset(pos.symbol)} · {formatMoney(pos.notional_usdt, { hide, currency })} {currency}
              </strong>
            </div>
            <div>
              <span>开仓均价 / 标记价格</span>
              <strong>
                {formatPrice(pos.entry_price, hide)} / {formatPrice(pos.mark_price, hide)}
              </strong>
            </div>
            <div>
              <span>占用保证金 / 预估强平价</span>
              <strong>
                {formatMoney(pos.margin_usdt, { hide, currency })} /{' '}
                <em className={pos.liquidation_price ? 'r42-warn-text' : ''} style={{ fontStyle: 'normal' }}>
                  {pos.liquidation_price ? formatPrice(pos.liquidation_price, hide) : '暂未提供'}
                </em>
              </strong>
            </div>
            <div>
              <span>止损距离风险 (含 10bps 费滑点)</span>
              <strong className={pos.stop_risk_usdt ? '' : 'r42-warn-text'}>
                {pos.stop_risk_usdt
                  ? `${formatMoney(pos.stop_risk_usdt, { hide, currency })} ${currency} (${pos.stop_distance_pct}%)`
                  : '未设止损（无上限风险）'}
              </strong>
            </div>
            {(pos.mfe_usdt !== null || pos.mae_usdt !== null) && (
              <div>
                <span>期间极值</span>
                <strong>
                  <em className="positive" style={{ fontStyle: 'normal' }}>
                    {pos.mfe_usdt ? formatMoney(pos.mfe_usdt, { hide, currency, signed: true }) : '—'}
                  </em>{' '}
                  /{' '}
                  <em className="negative" style={{ fontStyle: 'normal' }}>
                    {pos.mae_usdt ? formatMoney(pos.mae_usdt, { hide, currency, signed: true }) : '—'}
                  </em>
                </strong>
              </div>
            )}
          </div>
        </div>

        <div className="r42-detail-section">
          <div className="r42-section-head">
            <h3>执行与保护时间线</h3>
            <span className="r42-muted-xs r42-num">开仓 {formatShortStamp(pos.opened_at_ms)}</span>
          </div>
          <div className="r42-timeline">
            {pos.timeline.map((ev) => (
              <div className="r42-tl-item" key={ev.id}>
                <span className={`r42-tl-dot ${ev.kind.toLowerCase()}`} />
                <div className="r42-tl-body">
                  <div className="r42-tl-top">
                    <strong>{humanizeTimelineTitle(ev.title)}</strong>
                    <span className="r42-num r42-muted-xs">{formatShortStamp(ev.timestamp_ms)}</span>
                  </div>
                  <p>{ev.detail}</p>
                </div>
              </div>
            ))}
          </div>
        </div>
      </div>

      <footer className="r42-drawer-foot">
        <button
          type="button"
          className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'}`}
          onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
          data-testid="detail-action-tpsl"
        >
          调整止盈止损
        </button>
        <button
          type="button"
          className="r42-btn danger-soft"
          onClick={() => onManage({ action: 'CLOSE_POSITION', positionId: pos.position_id })}
          data-testid="detail-action-close"
        >
          平仓 / 减仓
        </button>
      </footer>
    </>
  );
}
