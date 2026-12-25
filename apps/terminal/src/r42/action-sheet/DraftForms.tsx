import type { DisplayCurrency } from '../../types/terminal';
import { formatMoney, formatPrice, isValidDecimal, signedTone } from '../../utils/format';
import { baseAsset, estimatePricePnl, orderTypeText } from '../helpers';
import { IconMinus, IconPlus, IconTrash } from '../Icons';
import type { DerivedPosition, SimOrderRecord, TpTargetConfig } from '../simEngine';
import { priceDecimalsFor, qtyDecimalsFor } from './helpers';

export function ClosePositionDraftForm({
  position,
  orderType,
  closeQty,
  closePrice,
  closeRemQty,
  closeEstPnl,
  closeEstFee,
  hide,
  currency,
  onChangeOrderType,
  onChangeCloseQty,
  onChangeClosePrice,
  onAdjustPrice,
  onApplyClosePct,
}: {
  position: DerivedPosition;
  orderType: 'LIMIT' | 'MARKET';
  closeQty: string;
  closePrice: string;
  closeRemQty: number;
  closeEstPnl: string | null;
  closeEstFee: string | null;
  hide: boolean;
  currency: DisplayCurrency;
  onChangeOrderType: (t: 'LIMIT' | 'MARKET') => void;
  onChangeCloseQty: (v: string) => void;
  onChangeClosePrice: (v: string) => void;
  onAdjustPrice: (current: string, deltaSign: 1 | -1, refPrice: string, setter: (v: string) => void) => void;
  onApplyClosePct: (pct: number) => void;
}) {
  return (
    <div className="r42-form-stack">
      <div className="r42-segmented" role="group" aria-label="平仓委托方式">
        <button
          type="button"
          className={orderType === 'LIMIT' ? 'active' : ''}
          onClick={() => onChangeOrderType('LIMIT')}
          data-testid="close-type-limit"
        >
          限价平仓 (挂单)
        </button>
        <button
          type="button"
          className={orderType === 'MARKET' ? 'active' : ''}
          onClick={() => onChangeOrderType('MARKET')}
          data-testid="close-type-market"
        >
          市价平仓 (即时成交)
        </button>
      </div>

      <div className="r42-note-strip">
        {orderType === 'LIMIT'
          ? '限价平仓提交后进入「挂单等待」，不会立即扣减持仓数量；成交后仓位、止损风险与账户余额同步结算。'
          : '市价平仓将按当前标记价立即模拟撮合成交，并同步更新仓位、保证金、止损风险与账户已实现盈亏。'}
      </div>

      {orderType === 'LIMIT' && (
        <div className="r42-field">
          <div className="r42-field-head">
            <label htmlFor="r42-close-price">平仓委托价 (USDT)</label>
            <div className="r42-inline-presets">
              <button type="button" onClick={() => onChangeClosePrice(position.mark_price)}>
                标记价
              </button>
              <button
                type="button"
                onClick={() => {
                  const dir = position.side === 'LONG' ? 1 : -1;
                  const dp = priceDecimalsFor(position.mark_price);
                  onChangeClosePrice((Number(position.mark_price) * (1 + dir * 0.004)).toFixed(dp));
                }}
              >
                有利 +0.4%
              </button>
            </div>
          </div>
          <div className="r42-stepper">
            <button
              type="button"
              className="r42-step-btn"
              aria-label="降低价格"
              onClick={() => onAdjustPrice(closePrice, -1, position.mark_price, onChangeClosePrice)}
            >
              <IconMinus size={14} />
            </button>
            <input
              id="r42-close-price"
              type="text"
              inputMode="decimal"
              className="r42-num"
              value={closePrice}
              onChange={(e) => onChangeClosePrice(e.target.value)}
              data-testid="close-price-input"
            />
            <button
              type="button"
              className="r42-step-btn"
              aria-label="提高价格"
              onClick={() => onAdjustPrice(closePrice, 1, position.mark_price, onChangeClosePrice)}
            >
              <IconPlus size={14} />
            </button>
          </div>
        </div>
      )}

      <div className="r42-field">
        <div className="r42-field-head">
          <label htmlFor="r42-close-qty">平仓数量 ({baseAsset(position.symbol)})</label>
          <span className="r42-muted-xs r42-num">上限 {position.qty} · 仅减仓</span>
        </div>
        <input
          id="r42-close-qty"
          type="text"
          inputMode="decimal"
          className="r42-input r42-num"
          value={closeQty}
          onChange={(e) => onChangeCloseQty(e.target.value)}
          data-testid="close-qty-input"
        />
        <div className="r42-preset-row">
          {[25, 50, 75, 100].map((pct) => (
            <button
              key={pct}
              type="button"
              className="r42-preset-btn"
              onClick={() => onApplyClosePct(pct)}
              data-testid={`close-pct-${pct}`}
            >
              {pct === 100 ? '全部 100%' : `${pct}%`}
            </button>
          ))}
        </div>
      </div>

      <div className="r42-preview-box r42-num">
        <div>
          <span>成交后预计剩余持仓</span>
          <strong>
            {closeRemQty.toFixed(qtyDecimalsFor(position.qty))} {baseAsset(position.symbol)}
          </strong>
        </div>
        <div>
          <span>预估实现毛盈亏</span>
          <strong className={closeEstPnl && !hide ? signedTone(closeEstPnl) : ''}>
            {closeEstPnl ? `${formatMoney(closeEstPnl, { hide, currency, signed: true })} ${currency}` : '—'}
          </strong>
        </div>
        <div>
          <span>预估手续费 ({orderType === 'LIMIT' ? '挂单 0.02%' : '市价 0.05%'})</span>
          <strong className="negative">
            {closeEstFee ? `${formatMoney(closeEstFee, { hide, currency, signed: true })} ${currency}` : '—'}
          </strong>
        </div>
      </div>
    </div>
  );
}

export function TpSlDraftForm({
  position,
  slInput,
  tpLegs,
  allocSum,
  proposedStopRisk,
  hide,
  currency,
  onChangeSlInput,
  onAdjustPrice,
  onAddTpLeg,
  onUpdateTpLeg,
  onRemoveTpLeg,
}: {
  position: DerivedPosition;
  slInput: string;
  tpLegs: TpTargetConfig[];
  allocSum: number;
  proposedStopRisk: string | null;
  hide: boolean;
  currency: DisplayCurrency;
  onChangeSlInput: (v: string) => void;
  onAdjustPrice: (current: string, deltaSign: 1 | -1, refPrice: string, setter: (v: string) => void) => void;
  onAddTpLeg: () => void;
  onUpdateTpLeg: (id: string, patch: Partial<TpTargetConfig>) => void;
  onRemoveTpLeg: (id: string) => void;
}) {
  return (
    <div className="r42-form-stack">
      <div className="r42-field">
        <div className="r42-field-head is-stacked">
          <div className="r42-field-title-stack">
            <label htmlFor="r42-sl-input">保护止损价 SL</label>
            <span className="r42-muted-xs">全仓覆盖 · 标记价触发</span>
          </div>
          <div className="r42-inline-presets">
            <button
              type="button"
              onClick={() => onChangeSlInput(position.entry_price)}
              data-testid="btn-sl-entry-price"
            >
              设为开仓均价
            </button>
            <button
              type="button"
              onClick={() => {
                const dir = position.side === 'LONG' ? -1 : 1;
                const dp = priceDecimalsFor(position.mark_price);
                onChangeSlInput((Number(position.mark_price) * (1 + dir * 0.02)).toFixed(dp));
              }}
            >
              现价 {position.side === 'LONG' ? '-2%' : '+2%'}
            </button>
            {slInput && (
              <button type="button" onClick={() => onChangeSlInput('')}>
                清空
              </button>
            )}
          </div>
        </div>
        <div className="r42-stepper">
          <button
            type="button"
            className="r42-step-btn"
            aria-label="下调止损"
            onClick={() => onAdjustPrice(slInput, -1, position.mark_price, onChangeSlInput)}
          >
            <IconMinus size={14} />
          </button>
          <input
            id="r42-sl-input"
            type="text"
            inputMode="decimal"
            className="r42-num"
            placeholder={position.side === 'LONG' ? `低于 ${position.mark_price}` : `高于 ${position.mark_price}`}
            value={slInput}
            onChange={(e) => onChangeSlInput(e.target.value)}
            data-testid="tpsl-sl-input"
          />
          <button
            type="button"
            className="r42-step-btn"
            aria-label="上调止损"
            onClick={() => onAdjustPrice(slInput, 1, position.mark_price, onChangeSlInput)}
          >
            <IconPlus size={14} />
          </button>
        </div>
        <div className="r42-field-hint r42-num">
          <span>「设为开仓均价」仅按开仓均价对齐（不含手续费与资金费）</span>
          {proposedStopRisk && (
            <span>
              止损距离风险{' '}
              <strong>
                {formatMoney(proposedStopRisk, { hide, currency })} {currency}
              </strong>
            </span>
          )}
        </div>
      </div>

      <div className="r42-field">
        <div className="r42-field-head is-stacked">
          <label>分批止盈目标 ({tpLegs.length}/4)</label>
          <div className="r42-inline-presets">
            <span className={`r42-num ${allocSum > 100 ? 'negative' : 'r42-muted-xs'}`}>
              合计比例 {allocSum}% / 100%
            </span>
            {tpLegs.length < 4 && (
              <button type="button" onClick={onAddTpLeg} data-testid="btn-add-tp-leg">
                + 添加档位
              </button>
            )}
          </div>
        </div>

        <div className="r42-tp-list">
          {tpLegs.map((leg, idx) => {
            const est =
              isValidDecimal(leg.price) && isValidDecimal(leg.allocPct)
                ? estimatePricePnl(position, leg.price, Number(leg.allocPct) / 100)
                : null;
            return (
              <div className="r42-tp-row" key={leg.id} data-testid={`tp-leg-row-${idx + 1}`}>
                <span className="r42-tp-tag">TP{idx + 1}</span>
                <input
                  type="text"
                  inputMode="decimal"
                  className="r42-input r42-num"
                  placeholder={
                    position.side === 'LONG' ? `高于 ${position.mark_price}` : `低于 ${position.mark_price}`
                  }
                  aria-label={`止盈目标 TP${idx + 1} 价格`}
                  value={leg.price}
                  onChange={(e) => onUpdateTpLeg(leg.id, { price: e.target.value })}
                  data-testid={`tp-price-${idx + 1}`}
                />
                <div className="r42-alloc-wrap">
                  <input
                    type="text"
                    inputMode="decimal"
                    className="r42-input r42-num"
                    aria-label={`止盈目标 TP${idx + 1} 比例`}
                    value={leg.allocPct}
                    onChange={(e) => onUpdateTpLeg(leg.id, { allocPct: e.target.value })}
                    data-testid={`tp-alloc-${idx + 1}`}
                  />
                  <span>%</span>
                </div>
                <button
                  type="button"
                  className="r42-icon-btn sm"
                  onClick={() => onRemoveTpLeg(leg.id)}
                  aria-label={`移除 TP${idx + 1}`}
                  data-testid={`tp-remove-${idx + 1}`}
                >
                  <IconTrash size={14} />
                </button>
                {est && (
                  <div className="r42-tp-est r42-num">
                    触发预估{' '}
                    <strong className={signedTone(est)}>
                      {formatMoney(est, { hide, currency, signed: true })} {currency}
                    </strong>
                  </div>
                )}
              </div>
            );
          })}
          {tpLegs.length === 0 && (
            <div className="r42-note-strip">暂未配置止盈目标。点击上方「+ 添加档位」可按比例分批止盈。</div>
          )}
        </div>
      </div>
    </div>
  );
}

export function AmendOrderDraftForm({
  order,
  amendPrice,
  amendQty,
  hide,
  onChangeAmendPrice,
  onChangeAmendQty,
}: {
  order: SimOrderRecord;
  amendPrice: string;
  amendQty: string;
  hide: boolean;
  onChangeAmendPrice: (v: string) => void;
  onChangeAmendQty: (v: string) => void;
}) {
  return (
    <div className="r42-form-stack">
      <div className="r42-field">
        <div className="r42-field-head">
          <label htmlFor="r42-amend-price">
            {order.price !== null ? '新限价 (USDT)' : '新触发价 (USDT)'}
          </label>
          <span className="r42-muted-xs r42-num">原价 {formatPrice(order.price ?? order.stop_price, hide)}</span>
        </div>
        <input
          id="r42-amend-price"
          type="text"
          inputMode="decimal"
          className="r42-input r42-num"
          value={amendPrice}
          onChange={(e) => onChangeAmendPrice(e.target.value)}
          data-testid="amend-price-input"
        />
      </div>

      <div className="r42-field">
        <div className="r42-field-head">
          <label htmlFor="r42-amend-qty">新委托量 ({baseAsset(order.symbol)})</label>
          <span className="r42-muted-xs r42-num">
            原量 {order.qty} · 已成 {order.filled_qty}
          </span>
        </div>
        <input
          id="r42-amend-qty"
          type="text"
          inputMode="decimal"
          className="r42-input r42-num"
          value={amendQty}
          onChange={(e) => onChangeAmendQty(e.target.value)}
          data-testid="amend-qty-input"
        />
      </div>
    </div>
  );
}

export function CancelOrderDraftForm({
  order,
  hide,
}: {
  order: SimOrderRecord;
  hide: boolean;
}) {
  return (
    <div className="r42-form-stack">
      <div className="r42-preview-box r42-num">
        <div>
          <span>委托编号</span>
          <strong className="r42-mono">{orderTypeText(order)}</strong>
        </div>
        <div>
          <span>委托价格 / 触发价</span>
          <strong>{formatPrice(order.price ?? order.stop_price, hide)}</strong>
        </div>
        <div>
          <span>已成交 / 总委托量</span>
          <strong>
            {order.filled_qty} / {order.qty} {baseAsset(order.symbol)}
          </strong>
        </div>
        <div>
          <span>撤销后未成交余量</span>
          <strong>
            {Math.max(0, Number(order.qty) - Number(order.filled_qty)).toFixed(qtyDecimalsFor(order.qty))}{' '}
            {baseAsset(order.symbol)}
          </strong>
        </div>
      </div>
    </div>
  );
}
