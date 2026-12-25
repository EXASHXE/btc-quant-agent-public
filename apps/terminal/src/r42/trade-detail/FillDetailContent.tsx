import type { DisplayCurrency, FillRecord } from '../../types/terminal';
import { formatMoney, formatPrice, signedTone } from '../../utils/format';
import type { R42DetailSelection } from '../AccountView';
import { baseAsset, formatShortStamp, orderSideText } from '../helpers';
import { AssetIcon, IconBack, IconClose } from '../Icons';
import type { DerivedPosition, SimOrderRecord } from '../simEngine';

export function FillDetailContent({
  fill,
  positions,
  openOrders,
  orderHistory,
  hide,
  currency,
  isMobile,
  onClose,
  onOpenRelated,
}: {
  fill: FillRecord;
  positions: DerivedPosition[];
  openOrders: SimOrderRecord[];
  orderHistory: SimOrderRecord[];
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  onClose: () => void;
  onOpenRelated: (sel: R42DetailSelection) => void;
}) {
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
}
