import { useEffect, useRef, useState } from 'react';
import type { DisplayCurrency } from '../types/terminal';
import { formatMoney, formatPct, formatPrice, signedTone } from '../utils/format';
import type { R42ActionTarget, R42DetailSelection } from './AccountView';
import { TradeDetailChart } from './Charts';
import { useSwipeRightBack } from './gestures';
import {
  baseAsset,
  formatShortStamp,
  humanizeTimelineTitle,
  marginModeText,
  orderSideText,
  orderStatusText,
  orderTypeText,
  sideText,
  type ResolvedTheme,
} from './helpers';
import { AssetIcon, IconAlert, IconBack, IconClose, IconShield } from './Icons';
import type { DerivedPosition, SimOrderRecord } from './simEngine';

export function TradeDetailView({
  selection,
  positions,
  openOrders,
  orderHistory,
  theme,
  hide,
  currency,
  isMobile,
  onClose,
  onManage,
  onSimulateFill,
  onOpenRelated,
}: {
  selection: R42DetailSelection;
  positions: DerivedPosition[];
  openOrders: SimOrderRecord[];
  orderHistory: SimOrderRecord[];
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  onClose: () => void;
  onManage: (target: R42ActionTarget) => void;
  onSimulateFill: (orderId: string, fraction: number) => void;
  onOpenRelated: (sel: R42DetailSelection) => void;
}) {
  const [chartTab, setChartTab] = useState<'pnl' | 'price'>('pnl');
  const overlayRef = useRef<HTMLDivElement>(null);

  useSwipeRightBack({
    enabled: isMobile,
    onBack: onClose,
    containerRef: overlayRef,
  });

  useEffect(() => {
    setChartTab('pnl');
  }, [selection]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const renderPosition = () => {
    if (selection.kind !== 'position') return null;
    const pos = positions.find((p) => p.position_id === selection.positionId);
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
                    onClick={() => setChartTab('pnl')}
                  >
                    交易毛盈亏轨迹
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={chartTab === 'price'}
                    className={`r42-utab ${chartTab === 'price' ? 'active' : ''}`}
                    onClick={() => setChartTab('price')}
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
  };

  const renderOrder = () => {
    if (selection.kind !== 'order') return null;
    const ord =
      openOrders.find((o) => o.order_id === selection.orderId) ??
      orderHistory.find((o) => o.order_id === selection.orderId);
    if (!ord) return null;

    const hasFills = Number(ord.filled_qty) > 0;
    const isActive = openOrders.some((o) => o.order_id === ord.order_id);

    return (
      <>
        <header className="r42-drawer-head">
          <div className="r42-head-left">
            {isMobile && (
              <button
                type="button"
                className="r42-icon-btn"
                onClick={onClose}
                aria-label="返回委托列表"
                data-testid="detail-back-btn"
              >
                <IconBack size={18} />
              </button>
            )}
            <AssetIcon symbol={ord.symbol} size={30} />
            <div>
              <div className="r42-sym-line">
                <strong style={{ fontSize: 16 }}>{baseAsset(ord.symbol)} 委托详情</strong>
                <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                  {orderSideText(ord.side)} · {orderTypeText(ord)}
                </span>
                {ord.reduce_only && <span className="r42-sub-tag">仅减仓</span>}
              </div>
              <div className="r42-row-sub">
                {orderStatusText(ord.status, ord.filled_qty, ord.lifecycle_state)}
              </div>
            </div>
          </div>
          {!isMobile && (
            <button type="button" className="r42-icon-btn" onClick={onClose} aria-label="关闭委托详情">
              <IconClose size={17} />
            </button>
          )}
        </header>

        <div className="r42-drawer-body">
          <div className="r42-ledger-kv r42-num">
            <div>
              <span>当前状态</span>
              <strong>{orderStatusText(ord.status, ord.filled_qty, ord.lifecycle_state)}</strong>
            </div>
            <div>
              <span>已成交 / 委托量</span>
              <strong>{hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}</strong>
            </div>
            <div>
              <span>委托价 / 触发价</span>
              <strong>
                {ord.price ? formatPrice(ord.price, hide) : '市价触发'}
                {ord.stop_price ? ` · 触发 ${formatPrice(ord.stop_price, hide)}` : ''}
              </strong>
            </div>
            <div>
              <span>成交均价</span>
              <strong>{ord.avg_fill_price ? formatPrice(ord.avg_fill_price, hide) : '尚未成交'}</strong>
            </div>
            <div>
              <span>手续费 / 已实现盈亏</span>
              <strong>
                {ord.fee_usdt ? formatMoney(ord.fee_usdt, { hide, currency, signed: true }) : '—'} /{' '}
                {ord.realized_pnl_usdt
                  ? formatMoney(ord.realized_pnl_usdt, { hide, currency, signed: true })
                  : '—'}
              </strong>
            </div>
          </div>

          <div className="r42-note-strip">{ord.note}</div>

          {!hasFills ? (
            <div className="r42-unavailable" data-testid="unfilled-order-no-chart">
              <div className="r42-unavail-head">
                <IconShield size={16} />
                <strong>尚未产生成交，无盈亏轨迹</strong>
              </div>
              <p>
                当前累计成交量为 0（状态：{orderStatusText(ord.status, ord.filled_qty, ord.lifecycle_state)}）。界面严格区分委托与持仓，不为未成交委托生成盈亏曲线。
              </p>
            </div>
          ) : ord.is_round_trip && ord.pnl_series && ord.price_bars ? (
            <div className="r42-detail-chart">
              <div className="r42-toolbar" style={{ marginBottom: 8 }}>
                <div className="r42-underline-tabs compact" role="tablist">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={chartTab === 'pnl'}
                    className={`r42-utab ${chartTab === 'pnl' ? 'active' : ''}`}
                    onClick={() => setChartTab('pnl')}
                  >
                    闭环毛盈亏曲线
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={chartTab === 'price'}
                    className={`r42-utab ${chartTab === 'price' ? 'active' : ''}`}
                    onClick={() => setChartTab('price')}
                  >
                    开平仓价位回放
                  </button>
                </div>
                <span className="r42-muted-xs r42-num">持仓 {ord.round_trip_duration}</span>
              </div>
              <TradeDetailChart
                mode={chartTab}
                pnlSeries={ord.pnl_series}
                priceBars={ord.price_bars}
                fillMarkers={ord.fill_markers ?? []}
                entryPrice={String(ord.fill_markers?.[0]?.price ?? ord.avg_fill_price ?? '')}
                slPrice={null}
                tpPrices={ord.avg_fill_price ? [{ label: '平仓', price: ord.avg_fill_price }] : []}
                theme={theme}
                hide={hide}
                height={216}
              />
            </div>
          ) : (
            <div className="r42-unavailable">
              <strong>单腿成交记录</strong>
              <p>该委托为在途持仓的单腿成交，完整单笔盈亏轨迹请在关联持仓详情中查看。</p>
            </div>
          )}

          {isActive && ord.category === 'NORMAL' && ord.reduce_only && ord.lifecycle_state !== 'UNKNOWN' && (
            <div
              className="r42-note-strip"
              style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, flexWrap: 'wrap' }}
            >
              <span>本地模拟撮合推进：</span>
              <div style={{ display: 'flex', gap: 6 }}>
                <button
                  type="button"
                  className="r42-btn subtle sm"
                  onClick={() => onSimulateFill(ord.order_id, 0.5)}
                  data-testid="detail-sim-partial-fill"
                >
                  模拟成交 50%
                </button>
                <button
                  type="button"
                  className="r42-btn primary sm"
                  onClick={() => onSimulateFill(ord.order_id, 1)}
                  data-testid="detail-sim-full-fill"
                >
                  模拟全部成交
                </button>
              </div>
            </div>
          )}

          <div className="r42-detail-section">
            <div className="r42-section-head">
              <h3>委托时间线</h3>
              <span className="r42-muted-xs r42-num">{formatShortStamp(ord.created_at_ms)}</span>
            </div>
            <div className="r42-timeline">
              {ord.timeline.map((ev) => (
                <div className="r42-tl-item" key={ev.id}>
                  <span className={`r42-tl-dot ${ev.kind.toLowerCase()}`} />
                  <div className="r42-tl-body">
                    <div className="r42-tl-top">
                      <strong>{ev.title}</strong>
                      <span className="r42-num r42-muted-xs">{formatShortStamp(ev.timestamp_ms)}</span>
                    </div>
                    <p>{ev.detail}</p>
                  </div>
                </div>
              ))}
            </div>
          </div>

          <div className="r42-id-foot r42-mono">
            {orderTypeText(ord)} · {orderStatusText(ord.status)}
          </div>
        </div>

        <footer className="r42-drawer-foot">
          {isActive ? (
            <>
              <button
                type="button"
                className="r42-btn subtle"
                onClick={() => onManage({ action: 'AMEND_ORDER', orderId: ord.order_id })}
              >
                修改委托
              </button>
              <button
                type="button"
                className="r42-btn danger-soft"
                onClick={() => onManage({ action: 'CANCEL_ORDER', orderId: ord.order_id })}
              >
                撤销委托
              </button>
            </>
          ) : (
            <button type="button" className="r42-btn subtle" style={{ width: '100%' }} onClick={onClose}>
              返回列表
            </button>
          )}
        </footer>
      </>
    );
  };

  const renderFill = () => {
    if (selection.kind !== 'fill') return null;
    const { fill } = selection;
    const hasPos = fill.position_id ? positions.some((p) => p.position_id === fill.position_id) : false;
    const hasOrd =
      openOrders.some((o) => o.order_id === fill.order_id) ||
      orderHistory.some((o) => o.order_id === fill.order_id);

    return (
      <>
        <header className="r42-drawer-head">
          <div className="r42-head-left">
            {isMobile && (
              <button type="button" className="r42-icon-btn" onClick={onClose} aria-label="返回成交列表">
                <IconBack size={18} />
              </button>
            )}
            <AssetIcon symbol={fill.symbol} size={30} />
            <div>
              <div className="r42-sym-line">
                <strong style={{ fontSize: 16 }}>{baseAsset(fill.symbol)} 成交回执</strong>
                <span className={`r42-pill ${fill.side === 'BUY' ? 'long' : 'short'}`}>
                  {orderSideText(fill.side)}
                </span>
                <span className="r42-sub-tag">{fill.role === 'MAKER' ? '挂单' : '市价'}</span>
              </div>
              <div className="r42-row-sub r42-num">{formatShortStamp(fill.timestamp_ms)}</div>
            </div>
          </div>
          {!isMobile && (
            <button type="button" className="r42-icon-btn" onClick={onClose} aria-label="关闭成交详情">
              <IconClose size={17} />
            </button>
          )}
        </header>

        <div className="r42-drawer-body">
          <div className="r42-ledger-kv r42-num">
            <div>
              <span>成交价格</span>
              <strong>{formatPrice(fill.price, hide)}</strong>
            </div>
            <div>
              <span>成交数量</span>
              <strong>
                {hide ? '••••' : fill.qty} {baseAsset(fill.symbol)}
              </strong>
            </div>
            <div>
              <span>名义成交额</span>
              <strong>
                {formatMoney(fill.notional_usdt, { hide, currency })} {currency}
              </strong>
            </div>
            <div>
              <span>手续费</span>
              <strong className="negative">
                {formatMoney(fill.fee_usdt, { hide, currency, signed: true })} {currency}
              </strong>
            </div>
            <div>
              <span>已实现盈亏</span>
              <strong className={fill.realized_pnl_usdt && !hide ? signedTone(fill.realized_pnl_usdt) : ''}>
                {fill.realized_pnl_usdt
                  ? `${formatMoney(fill.realized_pnl_usdt, { hide, currency, signed: true })} ${currency}`
                  : '开仓腿（无实现盈亏）'}
              </strong>
            </div>
          </div>

          <div className="r42-note-strip">
            <div style={{ fontWeight: 600, marginBottom: 4 }}>关联记录溯源</div>
            <div className="r42-mono r42-muted-xs" style={{ marginBottom: 10 }}>
              成交与委托关联记录

            </div>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              {hasOrd && (
                <button
                  type="button"
                  className="r42-btn subtle sm"
                  onClick={() => onOpenRelated({ kind: 'order', orderId: fill.order_id })}
                >
                  查看关联委托
                </button>
              )}
              {hasPos && fill.position_id && (
                <button
                  type="button"
                  className="r42-btn subtle sm"
                  onClick={() => onOpenRelated({ kind: 'position', positionId: fill.position_id! })}
                >
                  查看在途持仓
                </button>
              )}
            </div>
          </div>
        </div>

        <footer className="r42-drawer-foot">
          <button type="button" className="r42-btn subtle" style={{ width: '100%' }} onClick={onClose}>
            返回成交记录
          </button>
        </footer>
      </>
    );
  };

  return (
    <div
      ref={overlayRef}
      className={`r42-overlay ${isMobile ? 'is-mobile-page' : 'is-drawer'}`}
      role="dialog"
      aria-modal="true"
      aria-label="交易详情"
      onClick={(e) => {
        if (!isMobile && e.target === e.currentTarget) onClose();
      }}
    >
      <div className="r42-drawer-panel" data-testid="detail-drawer">
        {renderPosition()}
        {renderOrder()}
        {renderFill()}
      </div>
    </div>
  );
}
