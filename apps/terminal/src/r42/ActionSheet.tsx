import { useEffect, useMemo, useState } from 'react';
import type { DisplayCurrency, TradeOrderState } from '../types/terminal';
import { formatMoney, formatPrice, isValidDecimal, signedTone } from '../utils/format';
import type { R42ActionTarget } from './AccountView';
import {
  baseAsset,
  estimatePricePnl,
  marginModeText,
  orderSideText,
  orderStatusText,
  orderTypeText,
  sideText,
  tradeStateLabel,
  validateMultiTpSl,
} from './helpers';
import { AssetIcon, IconAlert, IconClose, IconMinus, IconPlus, IconShield, IconTrash } from './Icons';
import { CORE_ONE_SIDE_RATE, type DerivedPosition, type SimOrderRecord, type TpTargetConfig } from './simEngine';

function priceStepFor(priceNum: number): number {
  if (priceNum >= 10000) return 50;
  if (priceNum >= 1000) return 5;
  if (priceNum >= 100) return 0.5;
  if (priceNum >= 10) return 0.1;
  return 0.01;
}

function priceDecimalsFor(raw: string): number {
  const parts = raw.split('.');
  return parts[1] ? parts[1].length : 2;
}

function qtyDecimalsFor(raw: string): number {
  const parts = raw.split('.');
  return parts[1] ? parts[1].length : 3;
}

export function ActionSheet({
  target,
  positions,
  openOrders,
  hide,
  currency,
  isMobile,
  onClose,
  onSubmitClose,
  onSimulateFill,
  onSaveProtection,
  onAmendOrder,
  onCancelOrder,
  onDrillState,
}: {
  target: R42ActionTarget;
  positions: DerivedPosition[];
  openOrders: SimOrderRecord[];
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  onClose: () => void;
  onSubmitClose: (params: {
    positionId: string;
    orderType: 'LIMIT' | 'MARKET';
    qty: string;
    limitPrice: string;
    idempotencyKey: string;
  }) => { orderId: string; state: TradeOrderState; duplicate: boolean };
  onSimulateFill: (orderId: string, fraction: number) => void;
  onSaveProtection: (params: {
    positionId: string;
    slPrice: string | null;
    tpTargets: TpTargetConfig[];
    idempotencyKey: string;
  }) => { duplicate: boolean };
  onAmendOrder: (params: { orderId: string; price: string; qty: string; idempotencyKey: string }) => void;
  onCancelOrder: (params: { orderId: string; idempotencyKey?: string }) => void;
  onDrillState: (orderId: string, nextState: 'UNKNOWN' | 'ACKNOWLEDGED') => void;
}) {
  const position =
    target.action === 'CLOSE_POSITION' || target.action === 'SET_TP_SL'
      ? positions.find((p) => p.position_id === target.positionId)
      : undefined;
  const order =
    target.action === 'AMEND_ORDER' || target.action === 'CANCEL_ORDER'
      ? openOrders.find((o) => o.order_id === target.orderId)
      : undefined;

  const [step, setStep] = useState<'draft' | 'review' | 'result'>('draft');
  const [idempotencyKey] = useState(
    () => `idem_${target.action}_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`
  );

  const [orderType, setOrderType] = useState<'LIMIT' | 'MARKET'>('LIMIT');
  const [closeQty, setCloseQty] = useState<string>(position?.qty ?? '');
  const [closePrice, setClosePrice] = useState<string>(position?.mark_price ?? '');

  const [slInput, setSlInput] = useState<string>(position?.sl_price ?? '');
  const [tpLegs, setTpLegs] = useState<TpTargetConfig[]>(() => {
    if (!position) return [];
    if (position.tp_targets.length > 0) {
      return position.tp_targets.map((tp, idx) => ({
        id: tp.id || `tp-init-${idx}`,
        orderId: tp.orderId,
        price: tp.price,
        allocPct: tp.allocPct,
        qty: tp.qty,
      }));
    }
    return [{ id: 'tp-leg-1', price: '', allocPct: '100' }];
  });

  const [amendPrice, setAmendPrice] = useState<string>(order?.price ?? order?.stop_price ?? '');
  const [amendQty, setAmendQty] = useState<string>(order?.qty ?? '');

  const [resultOrderId, setResultOrderId] = useState<string | null>(null);
  const [resultState, setResultState] = useState<TradeOrderState>('ACKNOWLEDGED');
  const [resultSummary, setResultSummary] = useState<string>('');
  const [resultDetail, setResultDetail] = useState<string>('');

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  const liveTrackedOrder = resultOrderId
    ? openOrders.find((o) => o.order_id === resultOrderId)
    : undefined;

  const validation = useMemo(() => {
    const errors: string[] = [];
    const warnings: string[] = [];

    if (target.action === 'CLOSE_POSITION' && position) {
      const maxQty = Number(position.qty);
      if (!isValidDecimal(closeQty) || Number(closeQty) <= 0) {
        errors.push('请输入大于 0 的平仓数量。');
      } else if (Number(closeQty) > maxQty + 1e-9) {
        errors.push(`平仓数量（${closeQty}）超过当前可用持仓上限（${position.qty}），仅减仓约束已拦截。`);
      }
      if (orderType === 'LIMIT') {
        if (!isValidDecimal(closePrice) || Number(closePrice) <= 0) {
          errors.push('限价平仓需输入有效的委托价格。');
        } else {
          const mark = Number(position.mark_price);
          const p = Number(closePrice);
          const dev = Math.abs(p - mark) / mark;
          if (dev > 0.1) {
            warnings.push(`委托价偏离当前标记价 ${(dev * 100).toFixed(1)}%，请确认并非误输入。`);
          }
        }
      }
      const rem = Math.max(0, maxQty - (isValidDecimal(closeQty) ? Number(closeQty) : 0));
      if (orderType === 'MARKET' && rem <= 1e-9 && (position.sl_price || position.tp_targets.length > 0)) {
        warnings.push('全部平仓成交后，该持仓关联的止损与止盈保护单将自动撤销。');
      }
    }

    if (target.action === 'SET_TP_SL' && position) {
      return validateMultiTpSl(position, slInput, tpLegs);
    }

    if (target.action === 'AMEND_ORDER' && order) {
      if (!isValidDecimal(amendPrice) || Number(amendPrice) <= 0) {
        errors.push('请输入大于 0 的新价格。');
      }
      if (!isValidDecimal(amendQty) || Number(amendQty) <= 0) {
        errors.push('请输入大于 0 的新委托数量。');
      } else if (Number(amendQty) <= Number(order.filled_qty)) {
        errors.push(`新委托量必须大于已成交数量（${order.filled_qty}）。`);
      }
    }

    if (target.action === 'CANCEL_ORDER' && order) {
      if (order.protection_role === 'SL') {
        warnings.push('该委托为持仓保护性止损单：撤销后，对应持仓将立即切换为「未设止损」并阻断组合 Fixed-R 净余量核算。');
      }
      if (Number(order.filled_qty) > 0) {
        warnings.push(`该委托已部分成交 ${order.filled_qty}，撤单仅取消未成交余量，已成交部分与仓位保持不变。`);
      }
    }

    return { errors, warnings };
  }, [target.action, position, order, closeQty, closePrice, orderType, slInput, tpLegs, amendPrice, amendQty]);

  const title =
    target.action === 'CLOSE_POSITION'
      ? `平仓 / 减仓 · ${position ? baseAsset(position.symbol) : ''}`
      : target.action === 'SET_TP_SL'
      ? `止盈止损保护 · ${position ? baseAsset(position.symbol) : ''}`
      : target.action === 'AMEND_ORDER'
      ? `修改委托 · ${order ? baseAsset(order.symbol) : ''}`
      : `撤销委托 · ${order ? baseAsset(order.symbol) : ''}`;

  const adjustPrice = (current: string, deltaSign: 1 | -1, refPrice: string, setter: (v: string) => void) => {
    const base = isValidDecimal(current) && Number(current) > 0 ? Number(current) : Number(refPrice);
    const stepVal = priceStepFor(base);
    const dp = priceDecimalsFor(refPrice);
    setter(Math.max(stepVal, base + deltaSign * stepVal).toFixed(dp));
  };

  const applyClosePct = (pct: number) => {
    if (!position) return;
    const dp = qtyDecimalsFor(position.qty);
    const val = pct === 100 ? Number(position.qty) : Number(position.qty) * (pct / 100);
    setCloseQty(val.toFixed(dp));
  };

  const addTpLeg = () => {
    if (!position || tpLegs.length >= 4) return;
    const mark = Number(position.mark_price);
    const dp = priceDecimalsFor(position.mark_price);
    const dir = position.side === 'LONG' ? 1 : -1;
    const lastPrice = tpLegs[tpLegs.length - 1]?.price;
    const baseNum = isValidDecimal(lastPrice) && Number(lastPrice) > 0 ? Number(lastPrice) : mark * (1 + dir * 0.03);
    const nextSuggested = (baseNum * (1 + dir * 0.024)).toFixed(dp);

    const usedSum = tpLegs.reduce((acc, l) => acc + (Number(l.allocPct) || 0), 0);
    if (usedSum >= 100 && tpLegs.length === 1) {
      setTpLegs([
        { ...tpLegs[0], allocPct: '50' },
        { id: `tp-leg-${Date.now()}`, price: nextSuggested, allocPct: '50' },
      ]);
    } else {
      const rem = Math.max(10, Math.min(50, Math.round(100 - usedSum)));
      setTpLegs([...tpLegs, { id: `tp-leg-${Date.now()}`, price: nextSuggested, allocPct: String(rem) }]);
    }
  };

  const updateTpLeg = (id: string, patch: Partial<TpTargetConfig>) => {
    setTpLegs((prev) => prev.map((leg) => (leg.id === id ? { ...leg, ...patch } : leg)));
  };

  const removeTpLeg = (id: string) => {
    setTpLegs((prev) => prev.filter((leg) => leg.id !== id));
  };

  const handleConfirm = () => {
    if (validation.errors.length > 0) return;

    if (target.action === 'CLOSE_POSITION' && position) {
      const res = onSubmitClose({
        positionId: position.position_id,
        orderType,
        qty: closeQty,
        limitPrice: closePrice,
        idempotencyKey,
      });
      setResultOrderId(res.orderId);
      setResultState(res.state);
      if (orderType === 'LIMIT') {
        setResultSummary(`已提交限价减仓单 ${closeQty} ${baseAsset(position.symbol)} @ ${formatPrice(closePrice)}`);
        setResultDetail(
          '当前委托处于「挂单等待」状态，持仓数量与保证金暂未扣减；您可在下方直接触发部分成交、全部成交或撤单。'
        );
      } else {
        setResultSummary(`市价平仓已模拟成交 ${closeQty} ${baseAsset(position.symbol)} @ ${formatPrice(position.mark_price)}`);
        setResultDetail('仓位数量、保证金、止损距离风险与账户已实现盈亏已同步重新核算。');
      }
      setStep('result');
      return;
    }

    if (target.action === 'SET_TP_SL' && position) {
      const validTps = tpLegs.filter((l) => isValidDecimal(l.price) && Number(l.price) > 0);
      onSaveProtection({
        positionId: position.position_id,
        slPrice: slInput.trim() || null,
        tpTargets: validTps,
        idempotencyKey,
      });
      setResultState('ACKNOWLEDGED');
      setResultSummary(
        `保护方案已更新 · 止损 ${slInput.trim() ? formatPrice(slInput.trim()) : '未设'} · ${
          validTps.length > 0 ? `${validTps.length} 档止盈` : '未设止盈'
        }`
      );
      setResultDetail('全部条件止损与分批止盈单均已同步至「当前委托」，组合 Fixed-R 风险已按新止损距离重算。');
      setStep('result');
      return;
    }

    if (target.action === 'AMEND_ORDER' && order) {
      onAmendOrder({
        orderId: order.order_id,
        price: amendPrice.trim(),
        qty: amendQty.trim(),
        idempotencyKey,
      });
      setResultState('ACKNOWLEDGED');
      setResultSummary(`委托已修改至价 ${formatPrice(amendPrice)} / 量 ${amendQty}`);
      setResultDetail('委托列表、关联仓位保护价位与止损距离风险已同步刷新。');
      setStep('result');
      return;
    }

    if (target.action === 'CANCEL_ORDER' && order) {
      onCancelOrder({ orderId: order.order_id, idempotencyKey });
      setResultState('CANCELED');
      setResultSummary(`已撤销 ${baseAsset(order.symbol)} ${orderTypeText(order)}`);
      setResultDetail(
        order.protection_role === 'SL'
          ? '该保护止损单已撤回，关联持仓已同步标记为「未设止损」并阻断组合 Fixed-R 净余量核算。'
          : Number(order.filled_qty) > 0
          ? `未成交余量已撤回，已成交 ${order.filled_qty} 完整保留于历史记录。`
          : '该委托已从活跃列表移入历史委托。'
      );
      setStep('result');
    }
  };

  const closeExecPrice =
    position && orderType === 'LIMIT' && isValidDecimal(closePrice)
      ? Number(closePrice)
      : position
      ? Number(position.mark_price)
      : 0;
  const closeQtyNum = isValidDecimal(closeQty) ? Number(closeQty) : 0;
  const closeRemQty = position ? Math.max(0, Number(position.qty) - closeQtyNum) : 0;
  const closeEstPnl =
    position && closeQtyNum > 0 && closeExecPrice > 0
      ? (
          (position.side === 'LONG'
            ? closeExecPrice - Number(position.entry_price)
            : Number(position.entry_price) - closeExecPrice) * closeQtyNum
        ).toFixed(2)
      : null;
  const closeEstFee =
    closeQtyNum > 0 && closeExecPrice > 0
      ? (-(closeQtyNum * closeExecPrice * (orderType === 'LIMIT' ? 0.0002 : 0.0005))).toFixed(2)
      : null;

  const allocSum = tpLegs
    .filter((l) => l.price.trim().length > 0)
    .reduce((sum, l) => sum + (isValidDecimal(l.allocPct) ? Number(l.allocPct) : 0), 0);

  // Live preview of stop-distance 1R risk for the proposed SL
  const proposedStopRisk =
    position && isValidDecimal(slInput) && Number(slInput) > 0
      ? (
          Math.abs(Number(position.qty)) *
          (Math.abs(Number(position.mark_price) - Number(slInput)) + Number(slInput) * CORE_ONE_SIDE_RATE)
        ).toFixed(2)
      : null;

  return (
    <div
      className={`r42-overlay ${isMobile ? 'is-sheet' : 'is-modal'}`}
      role="dialog"
      aria-modal="true"
      aria-label={title}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="r42-sheet-panel" data-testid="action-sheet">
        {isMobile && <div className="r42-sheet-handle" aria-hidden="true" />}

        <header className="r42-drawer-head">
          <div className="r42-head-left">
            {(position || order) && <AssetIcon symbol={(position ?? order)!.symbol} size={28} />}
            <div>
              <strong style={{ fontSize: 15 }}>{title}</strong>
              <div className="r42-row-sub">
                {step === 'draft' && '第 1 步 · 配置参数'}
                {step === 'review' && '第 2 步 · 核对影响与确认'}
                {step === 'result' && '第 3 步 · 本地模拟状态回执'}
              </div>
            </div>
          </div>
          <button type="button" className="r42-icon-btn" onClick={onClose} aria-label="关闭操作面板">
            <IconClose size={16} />
          </button>
        </header>

        <div className="r42-drawer-body">
          {position && (
            <div className="r42-context-strip r42-num">
              <div className="r42-sym-line">
                <span className={`r42-pill ${position.side === 'LONG' ? 'long' : 'short'}`}>
                  {sideText(position.side)} · {marginModeText(position.margin_mode)} {position.leverage}x
                </span>
                <span>
                  现持 <strong>{hide ? '••••' : position.qty}</strong> {baseAsset(position.symbol)}
                </span>
              </div>
              <div className="r42-row-sub">
                开仓均价 {formatPrice(position.entry_price, hide)} · 标记价 {formatPrice(position.mark_price, hide)}
              </div>
            </div>
          )}

          {order && (
            <div className="r42-context-strip r42-num">
              <div className="r42-sym-line">
                <span className={`r42-pill ${order.side === 'BUY' ? 'long' : 'short'}`}>
                  {orderSideText(order.side)} · {orderTypeText(order)}
                </span>
                {order.reduce_only && <span className="r42-sub-tag">仅减仓</span>}
              </div>
              <div className="r42-row-sub">
                当前价 {formatPrice(order.price ?? order.stop_price, hide)} · 已成 {order.filled_qty} / {order.qty}
              </div>
            </div>
          )}

          {step === 'draft' && target.action === 'CLOSE_POSITION' && position && (
            <div className="r42-form-stack">
              <div className="r42-segmented" role="group" aria-label="平仓委托方式">
                <button
                  type="button"
                  className={orderType === 'LIMIT' ? 'active' : ''}
                  onClick={() => setOrderType('LIMIT')}
                  data-testid="close-type-limit"
                >
                  限价平仓 (挂单)
                </button>
                <button
                  type="button"
                  className={orderType === 'MARKET' ? 'active' : ''}
                  onClick={() => setOrderType('MARKET')}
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
                      <button type="button" onClick={() => setClosePrice(position.mark_price)}>
                        标记价
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          const dir = position.side === 'LONG' ? 1 : -1;
                          const dp = priceDecimalsFor(position.mark_price);
                          setClosePrice((Number(position.mark_price) * (1 + dir * 0.004)).toFixed(dp));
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
                      onClick={() => adjustPrice(closePrice, -1, position.mark_price, setClosePrice)}
                    >
                      <IconMinus size={14} />
                    </button>
                    <input
                      id="r42-close-price"
                      type="text"
                      inputMode="decimal"
                      className="r42-num"
                      value={closePrice}
                      onChange={(e) => setClosePrice(e.target.value)}
                      data-testid="close-price-input"
                    />
                    <button
                      type="button"
                      className="r42-step-btn"
                      aria-label="提高价格"
                      onClick={() => adjustPrice(closePrice, 1, position.mark_price, setClosePrice)}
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
                  onChange={(e) => setCloseQty(e.target.value)}
                  data-testid="close-qty-input"
                />
                <div className="r42-preset-row">
                  {[25, 50, 75, 100].map((pct) => (
                    <button
                      key={pct}
                      type="button"
                      className="r42-preset-btn"
                      onClick={() => applyClosePct(pct)}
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
          )}

          {step === 'draft' && target.action === 'SET_TP_SL' && position && (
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
                      onClick={() => setSlInput(position.entry_price)}
                      data-testid="btn-sl-entry-price"
                    >
                      设为开仓均价
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        const dir = position.side === 'LONG' ? -1 : 1;
                        const dp = priceDecimalsFor(position.mark_price);
                        setSlInput((Number(position.mark_price) * (1 + dir * 0.02)).toFixed(dp));
                      }}
                    >
                      现价 {position.side === 'LONG' ? '-2%' : '+2%'}
                    </button>
                    {slInput && (
                      <button type="button" onClick={() => setSlInput('')}>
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
                    onClick={() => adjustPrice(slInput, -1, position.mark_price, setSlInput)}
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
                    onChange={(e) => setSlInput(e.target.value)}
                    data-testid="tpsl-sl-input"
                  />
                  <button
                    type="button"
                    className="r42-step-btn"
                    aria-label="上调止损"
                    onClick={() => adjustPrice(slInput, 1, position.mark_price, setSlInput)}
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
                      <button type="button" onClick={addTpLeg} data-testid="btn-add-tp-leg">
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
                          onChange={(e) => updateTpLeg(leg.id, { price: e.target.value })}
                          data-testid={`tp-price-${idx + 1}`}
                        />
                        <div className="r42-alloc-wrap">
                          <input
                            type="text"
                            inputMode="decimal"
                            className="r42-input r42-num"
                            aria-label={`止盈目标 TP${idx + 1} 比例`}
                            value={leg.allocPct}
                            onChange={(e) => updateTpLeg(leg.id, { allocPct: e.target.value })}
                            data-testid={`tp-alloc-${idx + 1}`}
                          />
                          <span>%</span>
                        </div>
                        <button
                          type="button"
                          className="r42-icon-btn sm"
                          onClick={() => removeTpLeg(leg.id)}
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
          )}

          {step === 'draft' && target.action === 'AMEND_ORDER' && order && (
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
                  onChange={(e) => setAmendPrice(e.target.value)}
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
                  onChange={(e) => setAmendQty(e.target.value)}
                  data-testid="amend-qty-input"
                />
              </div>
            </div>
          )}

          {step === 'draft' && target.action === 'CANCEL_ORDER' && order && (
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
          )}

          {step === 'review' && (
            <div className="r42-form-stack">
              <div className="r42-preview-box r42-num">
                {target.action === 'CLOSE_POSITION' && position && (
                  <>
                    <div>
                      <span>执行动作</span>
                      <strong>
                        {orderType === 'LIMIT' ? '限价减仓挂单' : '市价即时平仓'} · {closeQty} {baseAsset(position.symbol)}
                      </strong>
                    </div>
                    <div>
                      <span>执行价格</span>
                      <strong>
                        {orderType === 'LIMIT' ? formatPrice(closePrice) : `标记价 ${formatPrice(position.mark_price)}`}
                      </strong>
                    </div>
                    <div>
                      <span>提交后预期状态</span>
                      <strong>{orderType === 'LIMIT' ? '已受理（挂单等待，暂不扣减持仓）' : '模拟全部成交（同步结算账户）'}</strong>
                    </div>
                    <div>
                      <span>成交后持仓变化</span>
                      <strong>
                        {position.qty} → {closeRemQty.toFixed(qtyDecimalsFor(position.qty))} {baseAsset(position.symbol)}
                      </strong>
                    </div>
                    <div>
                      <span>预估实现毛盈亏 / 手续费</span>
                      <strong>
                        <em className={closeEstPnl ? signedTone(closeEstPnl) : ''} style={{ fontStyle: 'normal' }}>
                          {closeEstPnl ? formatMoney(closeEstPnl, { hide, currency, signed: true }) : '—'}
                        </em>{' '}
                        / {closeEstFee ?? '—'} {currency}
                      </strong>
                    </div>
                  </>
                )}

                {target.action === 'SET_TP_SL' && position && (
                  <>
                    <div>
                      <span>保护止损 SL</span>
                      <strong>
                        {position.sl_price ? formatPrice(position.sl_price) : '未设'} →{' '}
                        {slInput.trim() ? formatPrice(slInput.trim()) : '未设'}
                      </strong>
                    </div>
                    {proposedStopRisk && (
                      <div>
                        <span>新止损距离风险 (1R)</span>
                        <strong>
                          {position.stop_risk_usdt ? formatMoney(position.stop_risk_usdt, { hide, currency }) : '无上限'} →{' '}
                          {formatMoney(proposedStopRisk, { hide, currency })} {currency}
                        </strong>
                      </div>
                    )}
                    <div>
                      <span>止盈目标档位</span>
                      <strong>
                        {position.tp_targets.length} 档 →{' '}
                        {tpLegs.filter((l) => isValidDecimal(l.price) && Number(l.price) > 0).length} 档
                      </strong>
                    </div>
                    {tpLegs
                      .filter((l) => isValidDecimal(l.price) && Number(l.price) > 0)
                      .map((l, idx) => (
                        <div key={l.id}>
                          <span>止盈 TP{idx + 1}</span>
                          <strong>
                            {formatPrice(l.price)}（平仓 {l.allocPct}%）
                          </strong>
                        </div>
                      ))}
                  </>
                )}

                {target.action === 'AMEND_ORDER' && order && (
                  <>
                    <div>
                      <span>价格变更</span>
                      <strong>
                        {formatPrice(order.price ?? order.stop_price)} → {formatPrice(amendPrice)}
                      </strong>
                    </div>
                    <div>
                      <span>数量变更</span>
                      <strong>
                        {order.qty} → {amendQty} {baseAsset(order.symbol)}
                      </strong>
                    </div>
                  </>
                )}

                {target.action === 'CANCEL_ORDER' && order && (
                  <>
                    <div>
                      <span>撤销目标</span>
                      <strong>
                        {baseAsset(order.symbol)} {orderTypeText(order)}
                      </strong>
                    </div>
                    <div>
                      <span>保留已成交量</span>
                      <strong>{order.filled_qty}</strong>
                    </div>
                  </>
                )}
              </div>

              <div className="r42-note-strip">
                离线模拟环境：确认后仅在本地终端同步演示委托与账务状态，真实实盘交易通道已关闭。
              </div>
            </div>
          )}

          {step === 'result' && (
            <div className="r42-form-stack" data-testid="action-result-view">
              <div
                className={`r42-guard-banner ${
                  (liveTrackedOrder?.lifecycle_state ?? resultState) === 'UNKNOWN' ? 'warn' : 'ok'
                }`}
              >
                <div className="r42-guard-row">
                  {(liveTrackedOrder?.lifecycle_state ?? resultState) === 'UNKNOWN' ? (
                    <IconAlert size={16} />
                  ) : (
                    <IconShield size={16} />
                  )}
                  <div>
                    <strong data-testid="result-lifecycle-badge">
                      {tradeStateLabel(liveTrackedOrder?.lifecycle_state ?? resultState)}
                    </strong>
                    <div className="r42-row-sub" style={{ marginTop: 2 }}>
                      {resultSummary}
                    </div>
                  </div>
                </div>
              </div>

              <div className="r42-note-strip">{resultDetail}</div>

              {liveTrackedOrder && target.action === 'CLOSE_POSITION' && (
                <div className="r42-sim-controls">
                  <div className="r42-field-head">
                    <strong>挂单撮合与异常演练</strong>
                    <span className="r42-muted-xs r42-num">
                      当前已成 {liveTrackedOrder.filled_qty} / {liveTrackedOrder.qty}
                    </span>
                  </div>

                  {liveTrackedOrder.lifecycle_state === 'UNKNOWN' ? (
                    <div className="r42-guard-banner warn">
                      <div className="r42-guard-row">
                        <IconAlert size={15} />
                        <span>已触发超时保护：禁止盲目重发，请先对账确认挂单真实状态。</span>
                      </div>
                      <button
                        type="button"
                        className="r42-btn primary sm"
                        onClick={() => onDrillState(liveTrackedOrder.order_id, 'ACKNOWLEDGED')}
                        data-testid="btn-reconcile-unknown"
                      >
                        对账查询
                      </button>
                    </div>
                  ) : (
                    <div className="r42-preset-row">
                      <button
                        type="button"
                        className="r42-btn subtle sm"
                        onClick={() => {
                          onSimulateFill(liveTrackedOrder.order_id, 0.5);
                          setResultState('PARTIALLY_FILLED');
                        }}
                        data-testid="result-sim-partial-fill"
                      >
                        模拟部分成交 50%
                      </button>
                      <button
                        type="button"
                        className="r42-btn primary sm"
                        onClick={() => {
                          onSimulateFill(liveTrackedOrder.order_id, 1);
                          setResultState('FILLED');
                        }}
                        data-testid="result-sim-full-fill"
                      >
                        模拟全部成交
                      </button>
                      <button
                        type="button"
                        className="r42-btn danger-soft sm"
                        onClick={() => {
                          onCancelOrder({ orderId: liveTrackedOrder.order_id });
                          setResultState('CANCELED');
                        }}
                        data-testid="result-sim-cancel"
                      >
                        撤销余量
                      </button>
                      <button
                        type="button"
                        className="r42-btn ghost sm"
                        onClick={() => onDrillState(liveTrackedOrder.order_id, 'UNKNOWN')}
                        data-testid="btn-drill-unknown"
                      >
                        演练状态未知
                      </button>
                    </div>
                  )}
                </div>
              )}

              {liveTrackedOrder && (
                <div className="r42-id-foot r42-mono">
                  委托状态{' '}
                  {orderStatusText(liveTrackedOrder.status, liveTrackedOrder.filled_qty, liveTrackedOrder.lifecycle_state)}
                </div>
              )}
            </div>
          )}

          {step !== 'result' && validation.errors.length > 0 && (
            <div className="r42-alert-box error" role="alert" data-testid="validation-errors">
              {validation.errors.map((err) => (
                <div key={err}>{err}</div>
              ))}
            </div>
          )}
          {step !== 'result' && validation.warnings.length > 0 && (
            <div className="r42-alert-box warn" role="status">
              {validation.warnings.map((w) => (
                <div key={w}>{w}</div>
              ))}
            </div>
          )}
        </div>

        <footer className="r42-drawer-foot">
          {step === 'draft' && (
            <>
              <button type="button" className="r42-btn subtle" onClick={onClose}>
                取消
              </button>
              <button
                type="button"
                className="r42-btn primary"
                disabled={validation.errors.length > 0}
                onClick={() => setStep('review')}
                data-testid="action-next-review"
              >
                预览核对
              </button>
            </>
          )}

          {step === 'review' && (
            <>
              <button type="button" className="r42-btn subtle" onClick={() => setStep('draft')}>
                返回修改
              </button>
              <button
                type="button"
                className="r42-btn primary"
                disabled={validation.errors.length > 0}
                onClick={handleConfirm}
                data-testid="action-confirm-submit"
              >
                确认执行（模拟）
              </button>
            </>
          )}

          {step === 'result' && (
            <button
              type="button"
              className="r42-btn primary"
              style={{ width: '100%' }}
              onClick={onClose}
              data-testid="action-done-btn"
            >
              完成并返回
            </button>
          )}
        </footer>
      </div>
    </div>
  );
}
