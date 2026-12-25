import { useEffect, useRef, useState } from 'react';
import type { DisplayCurrency } from '../types/terminal';
import type { R42ActionTarget, R42DetailSelection } from './AccountView';
import { useSwipeRightBack } from './gestures';
import type { ResolvedTheme } from './helpers';
import type { DerivedPosition, SimOrderRecord } from './simEngine';
import { FillDetailContent } from './trade-detail/FillDetailContent';
import { OrderDetailContent } from './trade-detail/OrderDetailContent';
import { PositionDetailContent } from './trade-detail/PositionDetailContent';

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
        {selection.kind === 'position' && (
          <PositionDetailContent
            positionId={selection.positionId}
            positions={positions}
            theme={theme}
            hide={hide}
            currency={currency}
            isMobile={isMobile}
            chartTab={chartTab}
            onChangeChartTab={setChartTab}
            onClose={onClose}
            onManage={onManage}
            onSimulateFill={onSimulateFill}
          />
        )}
        {selection.kind === 'order' && (
          <OrderDetailContent
            orderId={selection.orderId}
            openOrders={openOrders}
            orderHistory={orderHistory}
            theme={theme}
            hide={hide}
            currency={currency}
            isMobile={isMobile}
            chartTab={chartTab}
            onChangeChartTab={setChartTab}
            onClose={onClose}
            onManage={onManage}
            onSimulateFill={onSimulateFill}
          />
        )}
        {selection.kind === 'fill' && (
          <FillDetailContent
            fill={selection.fill}
            positions={positions}
            openOrders={openOrders}
            orderHistory={orderHistory}
            hide={hide}
            currency={currency}
            isMobile={isMobile}
            onClose={onClose}
            onOpenRelated={onOpenRelated}
          />
        )}
      </div>
    </div>
  );
}
