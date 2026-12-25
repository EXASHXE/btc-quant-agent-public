import type { DisplayCurrency } from '../../types/terminal';
import { formatMoney, formatPrice } from '../../utils/format';
import type { R42ActionTarget } from '../AccountView';
import { TradeDetailChart } from '../Charts';
import { baseAsset, formatShortStamp, orderSideText, orderStatusText, orderTypeText, type ResolvedTheme } from '../helpers';
import { AssetIcon, IconBack, IconClose, IconShield } from '../Icons';
import type { SimOrderRecord } from '../simEngine';

export function OrderDetailContent({
  orderId,
  openOrders,
  orderHistory,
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
  orderId: string;
  openOrders: SimOrderRecord[];
  orderHistory: SimOrderRecord[];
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
  const ord =
    openOrders.find((o) => o.order_id === orderId) ??
    orderHistory.find((o) => o.order_id === orderId);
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
                  onClick={() => onChangeChartTab('pnl')}
                >
                  闭环毛盈亏曲线
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={chartTab === 'price'}
                  className={`r42-utab ${chartTab === 'price' ? 'active' : ''}`}
                  onClick={() => onChangeChartTab('price')}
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
}
