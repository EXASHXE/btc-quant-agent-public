import { useEffect, useMemo, useState } from 'react';
import type { DisplayCurrency, TradeOrderState } from '../types/terminal';
import { formatPrice, isValidDecimal } from '../utils/format';
import type { R42ActionTarget } from './AccountView';
import {
  AmendOrderDraftForm,
  CancelOrderDraftForm,
  ClosePositionDraftForm,
  TpSlDraftForm,
} from './action-sheet/DraftForms';
import { priceDecimalsFor, priceStepFor, qtyDecimalsFor } from './action-sheet/helpers';
import { ActionResultStep, ActionReviewStep } from './action-sheet/ReviewAndResult';
import {
  baseAsset,
  marginModeText,
  orderSideText,
  orderTypeText,
  sideText,
  validateMultiTpSl,
} from './helpers';
import { AssetIcon, IconClose } from './Icons';
import { CORE_ONE_SIDE_RATE, type DerivedPosition, type SimOrderRecord, type TpTargetConfig } from './simEngine';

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
            <ClosePositionDraftForm
              position={position}
              orderType={orderType}
              closeQty={closeQty}
              closePrice={closePrice}
              closeRemQty={closeRemQty}
              closeEstPnl={closeEstPnl}
              closeEstFee={closeEstFee}
              hide={hide}
              currency={currency}
              onChangeOrderType={setOrderType}
              onChangeCloseQty={setCloseQty}
              onChangeClosePrice={setClosePrice}
              onAdjustPrice={adjustPrice}
              onApplyClosePct={applyClosePct}
            />
          )}

          {step === 'draft' && target.action === 'SET_TP_SL' && position && (
            <TpSlDraftForm
              position={position}
              slInput={slInput}
              tpLegs={tpLegs}
              allocSum={allocSum}
              proposedStopRisk={proposedStopRisk}
              hide={hide}
              currency={currency}
              onChangeSlInput={setSlInput}
              onAdjustPrice={adjustPrice}
              onAddTpLeg={addTpLeg}
              onUpdateTpLeg={updateTpLeg}
              onRemoveTpLeg={removeTpLeg}
            />
          )}

          {step === 'draft' && target.action === 'AMEND_ORDER' && order && (
            <AmendOrderDraftForm
              order={order}
              amendPrice={amendPrice}
              amendQty={amendQty}
              hide={hide}
              onChangeAmendPrice={setAmendPrice}
              onChangeAmendQty={setAmendQty}
            />
          )}

          {step === 'draft' && target.action === 'CANCEL_ORDER' && order && (
            <CancelOrderDraftForm order={order} hide={hide} />
          )}

          {step === 'review' && (
            <ActionReviewStep
              target={target}
              position={position}
              order={order}
              orderType={orderType}
              closeQty={closeQty}
              closePrice={closePrice}
              closeRemQty={closeRemQty}
              closeEstPnl={closeEstPnl}
              closeEstFee={closeEstFee}
              slInput={slInput}
              tpLegs={tpLegs}
              proposedStopRisk={proposedStopRisk}
              amendPrice={amendPrice}
              amendQty={amendQty}
              hide={hide}
              currency={currency}
            />
          )}

          {step === 'result' && (
            <ActionResultStep
              target={target}
              liveTrackedOrder={liveTrackedOrder}
              resultState={resultState}
              resultSummary={resultSummary}
              resultDetail={resultDetail}
              onSimulateFill={onSimulateFill}
              onCancelOrder={onCancelOrder}
              onDrillState={onDrillState}
              onSetResultState={setResultState}
            />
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
