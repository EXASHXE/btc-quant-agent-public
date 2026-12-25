import { useEffect, useMemo, useRef, useState } from 'react';
import { getMarketBars, MARKET_SYMBOLS, OPPORTUNITIES } from '../data/fixtures';
import type { DisplayCurrency, FrameKey, UniverseSymbol } from '../types/terminal';
import type { R42ActionTarget, R42DetailSelection } from './AccountView';
import { useHorizontalTabSwipe } from './gestures';
import type { ResolvedTheme } from './helpers';
import { DesktopMarketView } from './market/DesktopMarketView';
import { MobileLayerSheet, MobileMarketView, MobileSymbolPickerSheet } from './market/MobileMarketView';
import { MARKET_SYMBOL_IDS, summarizeAlignment } from './market/shared';
import type { DerivedPosition } from './simEngine';

export { LiveMarketView } from './market/LiveMarketView';

export function MarketView({
  symbol,
  onSelectSymbol,
  positions,
  theme,
  hide,
  currency,
  isMobile,
  onSelectDetail,
  onManage,
  onOpenOpportunity,
  onRegisterBackHandler,
  onOverlayChange,
}: {
  symbol: UniverseSymbol;
  onSelectSymbol: (sym: UniverseSymbol) => void;
  positions: DerivedPosition[];
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  onSelectDetail: (sel: R42DetailSelection) => void;
  onManage: (target: R42ActionTarget) => void;
  onOpenOpportunity: (sym: UniverseSymbol) => void;
  onRegisterBackHandler?: (handler: (() => boolean) | null) => void;
  onOverlayChange?: (open: boolean) => void;
}) {
  const [frame, setFrame] = useState<FrameKey>('1h');
  const [showStrategy, setShowStrategy] = useState(true);
  const [showPosition, setShowPosition] = useState(true);
  const [viewScope, setViewScope] = useState<'market' | 'plan'>('market');
  const [expanded, setExpanded] = useState(false);
  const [resetNonce, setResetNonce] = useState(0);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [layerSheetOpen, setLayerSheetOpen] = useState(false);
  const [pickerQuery, setPickerQuery] = useState('');
  const [symDir, setSymDir] = useState<'left' | 'right' | null>(null);
  const mobileMarketRef = useRef<HTMLDivElement>(null);
  const mobileMarketStageRef = useRef<HTMLDivElement>(null);

  const changeSymbol = (next: UniverseSymbol, dir?: 'left' | 'right') => {
    if (next === symbol) return;
    setSymDir(
      dir ?? (MARKET_SYMBOL_IDS.indexOf(next) > MARKET_SYMBOL_IDS.indexOf(symbol) ? 'left' : 'right')
    );
    onSelectSymbol(next);
  };

  useHorizontalTabSwipe({
    enabled: isMobile && !pickerOpen && !layerSheetOpen,
    tabs: MARKET_SYMBOL_IDS,
    activeTab: symbol,
    containerRef: mobileMarketRef,
    stageRef: mobileMarketStageRef,
    onChangeTab: (next, dir) => {
      setSymDir(dir);
      onSelectSymbol(next);
    },
  });

  useEffect(() => {
    if (!pickerOpen && !layerSheetOpen) return undefined;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setPickerOpen(false);
        setLayerSheetOpen(false);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [pickerOpen, layerSheetOpen]);

  useEffect(() => {
    const active = isMobile && (pickerOpen || layerSheetOpen || expanded);
    onOverlayChange?.(active);
    if (!onRegisterBackHandler) return undefined;
    if (active) {
      onRegisterBackHandler(() => {
        if (pickerOpen) {
          setPickerOpen(false);
          return true;
        }
        if (layerSheetOpen) {
          setLayerSheetOpen(false);
          return true;
        }
        if (expanded) {
          setExpanded(false);
          return true;
        }
        return false;
      });
    } else {
      onRegisterBackHandler(null);
    }
    return () => {
      onRegisterBackHandler(null);
      onOverlayChange?.(false);
    };
  }, [isMobile, pickerOpen, layerSheetOpen, expanded, onOverlayChange, onRegisterBackHandler]);

  const activeSym = MARKET_SYMBOLS.find((m) => m.symbol === symbol) ?? MARKET_SYMBOLS[0];
  const activePos = positions.find((p) => p.symbol === symbol);
  const activeOpp = OPPORTUNITIES.find((o) => o.symbol === symbol);
  const bars = useMemo(() => getMarketBars(symbol, frame), [symbol, frame]);
  const alignment = summarizeAlignment(activeSym.regimes);

  const strategyGeometry = useMemo(() => {
    if (!activeOpp) return undefined;
    return {
      entry_low: activeOpp.entry_low,
      entry_high: activeOpp.entry_high,
      hard_stop: activeOpp.hard_stop,
      targets: activeOpp.targets.map((t) => ({ label: t.label, price: t.price })),
    };
  }, [activeOpp]);

  const positionOverlay = useMemo(() => {
    if (!activePos) return undefined;
    return {
      entry_price: activePos.entry_price,
      sl_price: activePos.sl_price,
      tp_targets: activePos.tp_targets.map((t) => ({ price: t.price })),
      side: activePos.side,
    };
  }, [activePos]);

  const activeLayerCount =
    (showStrategy && strategyGeometry ? 1 : 0) + (showPosition && positionOverlay ? 1 : 0);

  const filteredPickerSymbols = useMemo(() => {
    const q = pickerQuery.trim().toUpperCase();
    if (!q) return MARKET_SYMBOLS;
    return MARKET_SYMBOLS.filter((m) => m.symbol.includes(q));
  }, [pickerQuery]);

  return (
    <div className="r42-stack">
      {!isMobile ? (
        <DesktopMarketView
          symbol={symbol}
          activeSym={activeSym}
          activePos={activePos}
          activeOpp={activeOpp}
          bars={bars}
          alignment={alignment}
          strategyGeometry={strategyGeometry}
          positionOverlay={positionOverlay}
          positions={positions}
          frame={frame}
          showStrategy={showStrategy}
          showPosition={showPosition}
          viewScope={viewScope}
          expanded={expanded}
          resetNonce={resetNonce}
          theme={theme}
          hide={hide}
          currency={currency}
          onChangeSymbol={changeSymbol}
          onChangeFrame={setFrame}
          onToggleStrategy={() => setShowStrategy((v) => !v)}
          onTogglePosition={() => setShowPosition((v) => !v)}
          onToggleViewScope={() => setViewScope((v) => (v === 'market' ? 'plan' : 'market'))}
          onResetZoom={() => setResetNonce((n) => n + 1)}
          onToggleExpand={() => setExpanded((v) => !v)}
          onSelectDetail={onSelectDetail}
          onManage={onManage}
          onOpenOpportunity={onOpenOpportunity}
        />
      ) : (
        <MobileMarketView
          mobileMarketRef={mobileMarketRef}
          mobileMarketStageRef={mobileMarketStageRef}
          symbol={symbol}
          symDir={symDir}
          activeSym={activeSym}
          activePos={activePos}
          activeOpp={activeOpp}
          bars={bars}
          alignment={alignment}
          strategyGeometry={strategyGeometry}
          positionOverlay={positionOverlay}
          frame={frame}
          showStrategy={showStrategy}
          showPosition={showPosition}
          viewScope={viewScope}
          expanded={expanded}
          activeLayerCount={activeLayerCount}
          resetNonce={resetNonce}
          theme={theme}
          hide={hide}
          currency={currency}
          onOpenPicker={() => setPickerOpen(true)}
          onOpenLayers={() => setLayerSheetOpen(true)}
          onChangeFrame={setFrame}
          onToggleExpand={() => setExpanded((v) => !v)}
          onSelectDetail={onSelectDetail}
          onManage={onManage}
          onOpenOpportunity={onOpenOpportunity}
        />
      )}

      {isMobile && pickerOpen && (
        <MobileSymbolPickerSheet
          symbol={symbol}
          pickerQuery={pickerQuery}
          filteredPickerSymbols={filteredPickerSymbols}
          positions={positions}
          hide={hide}
          onChangeQuery={setPickerQuery}
          onSelectSymbol={(sym) => {
            changeSymbol(sym);
            setPickerOpen(false);
            setPickerQuery('');
          }}
          onClose={() => setPickerOpen(false)}
        />
      )}

      {isMobile && layerSheetOpen && (
        <MobileLayerSheet
          hasStrategy={!!strategyGeometry}
          hasPosition={!!positionOverlay}
          showStrategy={showStrategy}
          showPosition={showPosition}
          viewScope={viewScope}
          onToggleStrategy={() => setShowStrategy((v) => !v)}
          onTogglePosition={() => setShowPosition((v) => !v)}
          onChangeViewScope={setViewScope}
          onResetZoom={() => {
            setResetNonce((n) => n + 1);
            setLayerSheetOpen(false);
          }}
          onClose={() => setLayerSheetOpen(false)}
        />
      )}
    </div>
  );
}
