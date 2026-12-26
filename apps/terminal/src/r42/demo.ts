import { useCallback, useMemo, useRef, useState } from 'react';
import type { TradeOrderState } from '../types/terminal';
export { OPPORTUNITIES } from '../data/fixtures';
export { AccountView } from './AccountView';
export { MarketView } from './MarketView';
export { OpportunitiesView } from './OpportunitiesView';
export { SystemView } from './SystemView';
export { ActionSheet } from './ActionSheet';
export { TradeDetailView } from './TradeDetailView';
import {
  amendOpenOrder,
  applyOrderFill,
  cancelOpenOrder,
  createInitialSimState,
  deriveAccount,
  derivePositions,
  savePositionProtection,
  setOrderLifecycleDrill,
  submitCloseOrder,
  type SimState,
  type TpTargetConfig,
} from './simEngine';

export function useSimulator() {
  const [simState, setSimState] = useState<SimState>(createInitialSimState);
  const simRef = useRef<SimState>(simState);
  simRef.current = simState;

  const positions = useMemo(() => derivePositions(simState), [simState]);
  const account = useMemo(() => deriveAccount(simState, positions), [simState, positions]);

  const handleSubmitClose = useCallback(
    (params: {
      positionId: string;
      orderType: 'LIMIT' | 'MARKET';
      qty: string;
      limitPrice: string;
      idempotencyKey: string;
    }): { orderId: string; state: TradeOrderState; duplicate: boolean } => {
      const res = submitCloseOrder(simRef.current, params);
      simRef.current = res.next;
      setSimState(res.next);
      return { orderId: res.orderId, state: res.state, duplicate: res.duplicate };
    },
    []
  );

  const handleSimulateFill = useCallback((orderId: string, fraction: number) => {
    const res = applyOrderFill(simRef.current, orderId, fraction);
    simRef.current = res.next;
    setSimState(res.next);
  }, []);

  const handleSaveProtection = useCallback(
    (params: {
      positionId: string;
      slPrice: string | null;
      tpTargets: TpTargetConfig[];
      idempotencyKey: string;
    }): { duplicate: boolean } => {
      const res = savePositionProtection(simRef.current, params);
      simRef.current = res.next;
      setSimState(res.next);
      return { duplicate: res.duplicate };
    },
    []
  );

  const handleAmendOrder = useCallback(
    (params: { orderId: string; price: string; qty: string; idempotencyKey: string }) => {
      const next = amendOpenOrder(simRef.current, params);
      simRef.current = next;
      setSimState(next);
    },
    []
  );

  const handleCancelOrder = useCallback((params: { orderId: string; idempotencyKey?: string }) => {
    const next = cancelOpenOrder(simRef.current, params);
    simRef.current = next;
    setSimState(next);
  }, []);

  const handleDrillState = useCallback((orderId: string, nextState: 'UNKNOWN' | 'ACKNOWLEDGED') => {
    const next = setOrderLifecycleDrill(simRef.current, orderId, nextState);
    simRef.current = next;
    setSimState(next);
  }, []);

  const handleResetFixtures = useCallback(() => {
    const fresh = createInitialSimState();
    simRef.current = fresh;
    setSimState(fresh);
  }, []);

  return { simState, positions, account, handleSimulateFill, handleResetFixtures,
    handleSubmitClose, handleSaveProtection, handleAmendOrder, handleCancelOrder, handleDrillState };
}
