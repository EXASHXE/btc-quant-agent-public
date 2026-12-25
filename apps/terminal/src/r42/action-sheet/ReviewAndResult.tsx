import type { DisplayCurrency, TradeOrderState } from '../../types/terminal';
import { formatMoney, formatPrice, isValidDecimal, signedTone } from '../../utils/format';
import type { R42ActionTarget } from '../AccountView';
import { baseAsset, orderStatusText, orderTypeText, tradeStateLabel } from '../helpers';
import { IconAlert, IconShield } from '../Icons';
import type { DerivedPosition, SimOrderRecord, TpTargetConfig } from '../simEngine';
import { qtyDecimalsFor } from './helpers';

export function ActionReviewStep({
  target,
  position,
  order,
  orderType,
  closeQty,
  closePrice,
  closeRemQty,
  closeEstPnl,
  closeEstFee,
  slInput,
  tpLegs,
  proposedStopRisk,
  amendPrice,
  amendQty,
  hide,
  currency,
}: {
  target: R42ActionTarget;
  position?: DerivedPosition;
  order?: SimOrderRecord;
  orderType: 'LIMIT' | 'MARKET';
  closeQty: string;
  closePrice: string;
  closeRemQty: number;
  closeEstPnl: string | null;
  closeEstFee: string | null;
  slInput: string;
  tpLegs: TpTargetConfig[];
  proposedStopRisk: string | null;
  amendPrice: string;
  amendQty: string;
  hide: boolean;
  currency: DisplayCurrency;
}) {
  return (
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
  );
}

export function ActionResultStep({
  target,
  liveTrackedOrder,
  resultState,
  resultSummary,
  resultDetail,
  onSimulateFill,
  onCancelOrder,
  onDrillState,
  onSetResultState,
}: {
  target: R42ActionTarget;
  liveTrackedOrder?: SimOrderRecord;
  resultState: TradeOrderState;
  resultSummary: string;
  resultDetail: string;
  onSimulateFill: (orderId: string, fraction: number) => void;
  onCancelOrder: (params: { orderId: string; idempotencyKey?: string }) => void;
  onDrillState: (orderId: string, nextState: 'UNKNOWN' | 'ACKNOWLEDGED') => void;
  onSetResultState: (next: TradeOrderState) => void;
}) {
  return (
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
                  onSetResultState('PARTIALLY_FILLED');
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
                  onSetResultState('FILLED');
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
                  onSetResultState('CANCELED');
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
  );
}
