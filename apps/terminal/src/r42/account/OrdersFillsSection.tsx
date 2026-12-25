import type { DisplayCurrency, FillRecord } from '../../types/terminal';
import { formatMoney, formatPrice, signedTone } from '../../utils/format';
import { baseAsset, formatShortStamp, orderSideText, orderStatusText, orderTypeText } from '../helpers';
import { AssetIcon } from '../Icons';
import type { SimOrderRecord } from '../simEngine';
import type { R42ActionTarget, R42DetailSelection } from './types';

export function OpenOrdersSection({
  orders,
  hasActiveFilters,
  isMobile,
  hide,
  onClearFilters,
  onSelectDetail,
  onManage,
  onSimulateFill,
}: {
  orders: SimOrderRecord[];
  hasActiveFilters: boolean;
  isMobile: boolean;
  hide: boolean;
  onClearFilters: () => void;
  onSelectDetail: (sel: R42DetailSelection) => void;
  onManage: (target: R42ActionTarget) => void;
  onSimulateFill: (orderId: string, fraction: number) => void;
}) {
  if (orders.length === 0) {
    return (
      <div className="r42-empty">
        <p>当前暂无活跃委托</p>
        {hasActiveFilters && (
          <button type="button" className="r42-btn subtle sm" onClick={onClearFilters}>
            清除筛选
          </button>
        )}
      </div>
    );
  }

  if (!isMobile) {
    return (
      <div className="r42-table-wrap">
        <table className="r42-table" data-testid="open-orders-table">
          <thead>
            <tr>
              <th>合约与委托角色</th>
              <th>方向与限制</th>
              <th className="right">委托价 / 触发价</th>
              <th className="right">已成 / 总量</th>
              <th>状态</th>
              <th className="right">操作</th>
            </tr>
          </thead>
          <tbody>
            {orders.map((ord) => {
              const canSimFill =
                ord.category === 'NORMAL' && ord.reduce_only && ord.lifecycle_state !== 'UNKNOWN';
              return (
                <tr
                  key={ord.order_id}
                  onClick={() => onSelectDetail({ kind: 'order', orderId: ord.order_id })}
                  data-testid={`open-order-row-${ord.order_id}`}
                >
                  <td>
                    <div className="r42-sym-cell">
                      <AssetIcon symbol={ord.symbol} size={26} />
                      <div>
                        <div className="r42-sym-line">
                          <strong>{baseAsset(ord.symbol)} 永续</strong>
                          {ord.protection_role === 'SL' && <span className="r42-pill short">保护止损</span>}
                          {ord.protection_role === 'TP' && (
                            <span className="r42-pill long">
                              止盈 TP{ord.target_index ?? 1}
                              {ord.alloc_pct ? ` (${ord.alloc_pct}%)` : ''}
                            </span>
                          )}
                          {!ord.protection_role && (
                            <span className="r42-sub-tag">
                              {ord.category === 'ALGO' ? '条件单' : '普通限价'}
                            </span>
                          )}
                        </div>
                        <div className="r42-row-sub">{orderTypeText(ord)}</div>
                      </div>
                    </div>
                  </td>
                  <td>
                    <div className="r42-sym-line">
                      <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                        {orderSideText(ord.side)}
                      </span>
                      {ord.reduce_only && <span className="r42-sub-tag">仅减仓</span>}
                    </div>
                  </td>
                  <td className="right r42-num">
                    <div className="r42-cell-strong">
                      {ord.price ? formatPrice(ord.price, hide) : '市价触发'}
                    </div>
                    <div className="r42-row-sub">
                      {ord.stop_price ? `触发 ${formatPrice(ord.stop_price, hide)}` : '限价挂单'}
                    </div>
                  </td>
                  <td className="right r42-num">
                    <div className="r42-cell-strong">
                      {hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}
                    </div>
                    <div className="r42-row-sub">
                      {Number(ord.filled_qty) > 0 ? '已部分成交' : '尚未成交'}
                    </div>
                  </td>
                  <td>
                    <span
                      className={`r42-pill ${
                        ord.lifecycle_state === 'UNKNOWN'
                          ? 'warn'
                          : ord.status === 'PARTIALLY_FILLED'
                          ? 'accent'
                          : 'muted'
                      }`}
                    >
                      {orderStatusText(ord.status, ord.filled_qty, ord.lifecycle_state)}
                    </span>
                  </td>
                  <td className="right" onClick={(e) => e.stopPropagation()}>
                    <div className="r42-row-actions">
                      {canSimFill && (
                        <button
                          type="button"
                          className="r42-btn subtle sm"
                          onClick={() => onSimulateFill(ord.order_id, 1)}
                          data-testid={`btn-fill-${ord.order_id}`}
                        >
                          模拟成交
                        </button>
                      )}
                      <button
                        type="button"
                        className="r42-btn subtle sm"
                        onClick={() => onManage({ action: 'AMEND_ORDER', orderId: ord.order_id })}
                        data-testid={`btn-amend-${ord.order_id}`}
                      >
                        改单
                      </button>
                      <button
                        type="button"
                        className="r42-btn danger-soft sm"
                        onClick={() => onManage({ action: 'CANCEL_ORDER', orderId: ord.order_id })}
                        data-testid={`btn-cancel-${ord.order_id}`}
                      >
                        撤单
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

  return (
    <div className="r42-m-cards">
      {orders.map((ord) => (
        <article
          key={ord.order_id}
          className="r42-pos-card"
          onClick={() => onSelectDetail({ kind: 'order', orderId: ord.order_id })}
          data-testid={`m-open-order-${ord.order_id}`}
        >
          <div className="r42-pos-card-top">
            <div className="r42-sym-line">
              <AssetIcon symbol={ord.symbol} size={22} />
              <strong>{baseAsset(ord.symbol)}</strong>
              <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                {orderSideText(ord.side)}
              </span>
              {ord.protection_role === 'SL' && <span className="r42-pill short">止损</span>}
              {ord.protection_role === 'TP' && <span className="r42-pill long">TP{ord.target_index ?? 1}</span>}
            </div>
            <span className="r42-pill muted">
              {orderStatusText(ord.status, ord.filled_qty, ord.lifecycle_state)}
            </span>
          </div>
          <div className="r42-pos-card-metrics r42-num">
            <div>
              <span>委托/触发价</span>
              <strong>{formatPrice(ord.price ?? ord.stop_price, hide)}</strong>
            </div>
            <div>
              <span>已成 / 总量</span>
              <strong>{hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}</strong>
            </div>
            <div className="right">
              <span>类型</span>
              <strong>{orderTypeText(ord)}</strong>
            </div>
          </div>
          <div className="r42-pos-card-btns cols-2" onClick={(e) => e.stopPropagation()}>
            <button
              type="button"
              className="r42-btn subtle sm"
              onClick={() => onManage({ action: 'AMEND_ORDER', orderId: ord.order_id })}
            >
              改单
            </button>
            <button
              type="button"
              className="r42-btn danger-soft sm"
              onClick={() => onManage({ action: 'CANCEL_ORDER', orderId: ord.order_id })}
            >
              撤单
            </button>
          </div>
        </article>
      ))}
    </div>
  );
}

export function OrderHistorySection({
  orders,
  isMobile,
  hide,
  currency,
  onClearFilters,
  onSelectDetail,
}: {
  orders: SimOrderRecord[];
  isMobile: boolean;
  hide: boolean;
  currency: DisplayCurrency;
  onClearFilters: () => void;
  onSelectDetail: (sel: R42DetailSelection) => void;
}) {
  if (orders.length === 0) {
    return (
      <div className="r42-empty">
        <p>没有符合条件的历史委托</p>
        <button type="button" className="r42-btn subtle sm" onClick={onClearFilters}>
          清除筛选
        </button>
      </div>
    );
  }

  if (!isMobile) {
    return (
      <div className="r42-table-wrap">
        <table className="r42-table" data-testid="order-history-table">
          <thead>
            <tr>
              <th>合约与类型</th>
              <th>方向</th>
              <th className="right">成交均价 / 委托价</th>
              <th className="right">已成 / 总量</th>
              <th>状态</th>
              <th className="right">已实现盈亏</th>
              <th className="right">更新时间</th>
            </tr>
          </thead>
          <tbody>
            {orders.map((ord) => (
              <tr
                key={ord.order_id}
                onClick={() => onSelectDetail({ kind: 'order', orderId: ord.order_id })}
                data-testid={`history-order-row-${ord.order_id}`}
              >
                <td>
                  <div className="r42-sym-cell">
                    <AssetIcon symbol={ord.symbol} size={26} />
                    <div>
                      <div className="r42-sym-line">
                        <strong>{baseAsset(ord.symbol)} 永续</strong>
                        {ord.is_round_trip && <span className="r42-pill accent">完整闭环</span>}
                      </div>
                      <div className="r42-row-sub">{orderTypeText(ord)}</div>
                    </div>
                  </div>
                </td>
                <td>
                  <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                    {orderSideText(ord.side)}
                  </span>
                </td>
                <td className="right r42-num">
                  <div className="r42-cell-strong">
                    {ord.avg_fill_price ? formatPrice(ord.avg_fill_price, hide) : '未成交'}
                  </div>
                  <div className="r42-row-sub">
                    委托 {formatPrice(ord.price ?? ord.stop_price, hide)}
                  </div>
                </td>
                <td className="right r42-num">{hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}</td>
                <td>
                  <span
                    className={`r42-pill ${
                      ord.status === 'FILLED' ? 'long' : ord.status === 'REJECTED' ? 'short' : 'muted'
                    }`}
                  >
                    {orderStatusText(ord.status, ord.filled_qty)}
                  </span>
                </td>
                <td className="right r42-num">
                  {ord.realized_pnl_usdt ? (
                    <strong className={hide ? '' : signedTone(ord.realized_pnl_usdt)}>
                      {formatMoney(ord.realized_pnl_usdt, { hide, currency, signed: true })}
                    </strong>
                  ) : (
                    <span className="r42-muted-xs">—</span>
                  )}
                </td>
                <td className="right r42-num r42-row-sub">{formatShortStamp(ord.updated_at_ms)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }

  return (
    <div className="r42-m-cards">
      {orders.map((ord) => (
        <article
          key={ord.order_id}
          className="r42-pos-card"
          onClick={() => onSelectDetail({ kind: 'order', orderId: ord.order_id })}
        >
          <div className="r42-pos-card-top">
            <div className="r42-sym-line">
              <AssetIcon symbol={ord.symbol} size={22} />
              <strong>{baseAsset(ord.symbol)}</strong>
              <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                {orderSideText(ord.side)}
              </span>
              {ord.is_round_trip && <span className="r42-pill accent">闭环</span>}
            </div>
            <span className="r42-pill muted">{orderStatusText(ord.status, ord.filled_qty)}</span>
          </div>
          <div className="r42-pos-card-metrics r42-num">
            <div>
              <span>成交均价</span>
              <strong>{ord.avg_fill_price ? formatPrice(ord.avg_fill_price, hide) : '未成交'}</strong>
            </div>
            <div>
              <span>已成 / 总量</span>
              <strong>{hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}</strong>
            </div>
            <div className="right">
              <span>已实现盈亏</span>
              <strong className={ord.realized_pnl_usdt && !hide ? signedTone(ord.realized_pnl_usdt) : ''}>
                {ord.realized_pnl_usdt
                  ? formatMoney(ord.realized_pnl_usdt, { hide, currency, signed: true })
                  : '—'}
              </strong>
            </div>
          </div>
        </article>
      ))}
    </div>
  );
}

export function FillsSection({
  fills,
  isMobile,
  hide,
  currency,
  onClearFilters,
  onSelectDetail,
}: {
  fills: FillRecord[];
  isMobile: boolean;
  hide: boolean;
  currency: DisplayCurrency;
  onClearFilters: () => void;
  onSelectDetail: (sel: R42DetailSelection) => void;
}) {
  if (fills.length === 0) {
    return (
      <div className="r42-empty">
        <p>没有匹配的成交记录</p>
        <button type="button" className="r42-btn subtle sm" onClick={onClearFilters}>
          清除筛选
        </button>
      </div>
    );
  }

  if (!isMobile) {
    return (
      <div className="r42-table-wrap">
        <table className="r42-table" data-testid="fills-table">
          <thead>
            <tr>
              <th>合约与方向</th>
              <th>角色</th>
              <th className="right">成交价</th>
              <th className="right">数量</th>
              <th className="right">成交额</th>
              <th className="right">手续费</th>
              <th className="right">已实现盈亏</th>
              <th className="right">成交时间</th>
            </tr>
          </thead>
          <tbody>
            {fills.map((f) => (
              <tr
                key={f.fill_id}
                onClick={() => onSelectDetail({ kind: 'fill', fill: f })}
                data-testid={`fill-row-${f.fill_id}`}
              >
                <td>
                  <div className="r42-sym-cell">
                    <AssetIcon symbol={f.symbol} size={24} />
                    <div className="r42-sym-line">
                      <strong>{baseAsset(f.symbol)} 永续</strong>
                      <span className={`r42-pill ${f.side === 'BUY' ? 'long' : 'short'}`}>
                        {orderSideText(f.side)}
                      </span>
                    </div>
                  </div>
                </td>
                <td>
                  <span className="r42-sub-tag">{f.role === 'MAKER' ? '挂单' : '市价'}</span>
                </td>
                <td className="right r42-num">{formatPrice(f.price, hide)}</td>
                <td className="right r42-num">{hide ? '••••' : f.qty}</td>
                <td className="right r42-num">{formatMoney(f.notional_usdt, { hide, currency })}</td>
                <td className="right r42-num negative">
                  {formatMoney(f.fee_usdt, { hide, currency, signed: true })}
                </td>
                <td className="right r42-num">
                  {f.realized_pnl_usdt ? (
                    <strong className={hide ? '' : signedTone(f.realized_pnl_usdt)}>
                      {formatMoney(f.realized_pnl_usdt, { hide, currency, signed: true })}
                    </strong>
                  ) : (
                    <span className="r42-muted-xs">开仓</span>
                  )}
                </td>
                <td className="right r42-num r42-row-sub">{formatShortStamp(f.timestamp_ms)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }

  return (
    <div className="r42-m-cards">
      {fills.map((f) => (
        <article
          key={f.fill_id}
          className="r42-pos-card"
          onClick={() => onSelectDetail({ kind: 'fill', fill: f })}
        >
          <div className="r42-pos-card-top">
            <div className="r42-sym-line">
              <AssetIcon symbol={f.symbol} size={22} />
              <strong>{baseAsset(f.symbol)}</strong>
              <span className={`r42-pill ${f.side === 'BUY' ? 'long' : 'short'}`}>
                {orderSideText(f.side)}
              </span>
              <span className="r42-sub-tag">{f.role === 'MAKER' ? '挂单' : '市价'}</span>
            </div>
            <span className="r42-row-sub r42-num">{formatShortStamp(f.timestamp_ms)}</span>
          </div>
          <div className="r42-pos-card-metrics r42-num">
            <div>
              <span>成交价</span>
              <strong>{formatPrice(f.price, hide)}</strong>
            </div>
            <div>
              <span>数量</span>
              <strong>{hide ? '••••' : f.qty}</strong>
            </div>
            <div className="right">
              <span>已实现盈亏</span>
              <strong className={f.realized_pnl_usdt && !hide ? signedTone(f.realized_pnl_usdt) : ''}>
                {f.realized_pnl_usdt
                  ? formatMoney(f.realized_pnl_usdt, { hide, currency, signed: true })
                  : '开仓'}
              </strong>
            </div>
          </div>
        </article>
      ))}
    </div>
  );
}
