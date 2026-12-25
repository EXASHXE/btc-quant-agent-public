import { useEffect, useMemo, useRef, useState } from 'react';
import { MARKET_SYMBOLS, OPPORTUNITIES } from '../data/fixtures';
import type { DisplayCurrency, OpportunityRecord, UniverseSymbol } from '../types/terminal';
import { useSwipeRightBack } from './gestures';
import { formatEntryPositionText } from './helpers';
import { OpportunityDetail } from './opportunities/OpportunityDetail';
import { OpportunityList } from './opportunities/OpportunityList';
import { computeOpportunitySizing, type DerivedAccount, type DerivedPosition } from './simEngine';

export { LiveOpportunitiesView } from './opportunities/LiveOpportunitiesView';

export function OpportunitiesView({
  initialSymbol,
  openDetail,
  account,
  positions,
  hide,
  currency,
  isMobile,
  onOpenChart,
  onRegisterBackHandler,
  onOverlayChange,
}: {
  openDetail: boolean;
  initialSymbol: UniverseSymbol | null;
  account: DerivedAccount;
  positions: DerivedPosition[];
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  onOpenChart: (sym: UniverseSymbol) => void;
  onRegisterBackHandler?: (handler: (() => boolean) | null) => void;
  onOverlayChange?: (open: boolean) => void;
}) {
  const defaultOpp =
    OPPORTUNITIES.find((o) => o.symbol === initialSymbol) ??
    OPPORTUNITIES.find((o) => o.market_status === 'ELIGIBLE') ??
    OPPORTUNITIES[0];

  const [selectedId, setSelectedId] = useState<string>(defaultOpp.episode_id);
  const [mobileDetailOpen, setMobileDetailOpen] = useState<boolean>(openDetail);
  const [riskTier, setRiskTier] = useState<'2.0' | '3.0' | '4.0'>('2.0');
  const mobileDetailRef = useRef<HTMLElement>(null);

  useSwipeRightBack({
    enabled: isMobile && mobileDetailOpen,
    onBack: () => setMobileDetailOpen(false),
    containerRef: mobileDetailRef,
  });

  useEffect(() => {
    const active = isMobile && mobileDetailOpen;
    onOverlayChange?.(active);
    if (!onRegisterBackHandler) return undefined;
    if (active) {
      onRegisterBackHandler(() => {
        setMobileDetailOpen(false);
        return true;
      });
    } else {
      onRegisterBackHandler(null);
    }
    return () => {
      onRegisterBackHandler(null);
      onOverlayChange?.(false);
    };
  }, [isMobile, mobileDetailOpen, onOverlayChange, onRegisterBackHandler]);

  const selectedOpp = useMemo(
    () => OPPORTUNITIES.find((o) => o.episode_id === selectedId) ?? OPPORTUNITIES[0],
    [selectedId]
  );

  const symData = MARKET_SYMBOLS.find((m) => m.symbol === selectedOpp.symbol) ?? MARKET_SYMBOLS[0];
  const linkedPos = positions.find((p) => p.symbol === selectedOpp.symbol);
  const entryPos = formatEntryPositionText(symData.mark_price, selectedOpp.entry_low, selectedOpp.entry_high);

  // Dynamic Sizing synchronized with live simulated account equity & Fixed-R state (Section 4.2)
  const dynamicSizing = useMemo(
    () => computeOpportunitySizing(selectedOpp, account, riskTier),
    [selectedOpp, account, riskTier]
  );

  const handleSelectOpp = (opp: OpportunityRecord) => {
    setSelectedId(opp.episode_id);
    setRiskTier('2.0');
    if (isMobile) setMobileDetailOpen(true);
  };

  const listNode = (
    <OpportunityList
      selectedEpisodeId={selectedOpp.episode_id}
      hide={hide}
      isMobile={isMobile}
      mobileDetailOpen={mobileDetailOpen}
      onSelectOpp={handleSelectOpp}
    />
  );

  const detailNode = (
    <OpportunityDetail
      mobileDetailRef={mobileDetailRef}
      opp={selectedOpp}
      symData={symData}
      linkedPos={linkedPos}
      entryPos={entryPos}
      account={account}
      dynamicSizing={dynamicSizing}
      riskTier={riskTier}
      hide={hide}
      currency={currency}
      isMobile={isMobile}
      onChangeRiskTier={setRiskTier}
      onBack={() => setMobileDetailOpen(false)}
      onOpenChart={onOpenChart}
    />
  );

  return (
    <div className="r42-stack">
      {isMobile ? (
        mobileDetailOpen ? detailNode : listNode
      ) : (
        <section className="r42-opp-layout" aria-label="交易机会分析中心">
          {listNode}
          {detailNode}
        </section>
      )}
    </div>
  );
}
