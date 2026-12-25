import { useMemo, useRef, useState } from 'react';
import { DAILY_REALIZED_PNL, PORTFOLIO_CURVES } from '../data/fixtures';
import type {
  DisplayCurrency,
  FillRecord,
  LedgerTab,
  PeriodKey,
  RoiBasis,
  SimulationLogEntry,
} from '../types/terminal';
import { DesktopAccountHero, MobileAccountHero } from './account/AccountHero';
import { LedgerFilterBar } from './account/LedgerFilters';
import { FillsSection, OpenOrdersSection, OrderHistorySection } from './account/OrdersFillsSection';
import { PositionsSection } from './account/PositionsSection';
import {
  LEDGER_TABS,
  type AccountCurveMetric,
  type AccountSortBy,
  type OrderCatFilter,
  type R42ActionTarget,
  type R42DetailSelection,
  type SideFilter,
} from './account/types';
import { useHorizontalTabSwipe } from './gestures';
import { tradeStateLabel, type PositionLayoutMode, type ResolvedTheme } from './helpers';
import { IconRefresh } from './Icons';
import type { DerivedAccount, DerivedPosition, SimOrderRecord } from './simEngine';

export { LiveAccountView } from './account/LiveAccountView';
export type { R42ActionTarget, R42DetailSelection } from './account/types';

export function AccountView({
  account,
  positions,
  openOrders,
  orderHistory,
  fills,
  simLogs,
  theme,
  hide,
  currency,
  isMobile,
  posLayout,
  onChangePosLayout,
  onSelectDetail,
  onManage,
  onSimulateFill,
  onResetFixtures,
}: {
  account: DerivedAccount;
  positions: DerivedPosition[];
  openOrders: SimOrderRecord[];
  orderHistory: SimOrderRecord[];
  fills: FillRecord[];
  simLogs: SimulationLogEntry[];
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  isMobile: boolean;
  posLayout: PositionLayoutMode;
  onChangePosLayout: (mode: PositionLayoutMode) => void;
  onSelectDetail: (sel: R42DetailSelection) => void;
  onManage: (target: R42ActionTarget) => void;
  onSimulateFill: (orderId: string, fraction: number) => void;
  onResetFixtures: () => void;
}) {
  const [period, setPeriod] = useState<PeriodKey>('30D');
  const [curveMetric, setCurveMetric] = useState<AccountCurveMetric>('equity');
  const [hoverInfo, setHoverInfo] = useState<{ time: string; value: string; sub?: string } | null>(null);
  const [mobileChartOpen, setMobileChartOpen] = useState(false);
  const [mobileFiltersOpen, setMobileFiltersOpen] = useState(false);

  const [ledgerTab, setLedgerTab] = useState<LedgerTab>('positions');
  const [ledgerDir, setLedgerDir] = useState<'left' | 'right' | null>(null);
  const ledgerRef = useRef<HTMLElement>(null);
  const ledgerStageRef = useRef<HTMLDivElement>(null);
  const changeLedgerTab = (next: LedgerTab, dir?: 'left' | 'right') => {
    setLedgerTab((prev) => {
      if (prev === next) return prev;
      setLedgerDir(dir ?? (LEDGER_TABS.indexOf(next) > LEDGER_TABS.indexOf(prev) ? 'left' : 'right'));
      return next;
    });
  };
  useHorizontalTabSwipe({
    enabled: isMobile,
    tabs: LEDGER_TABS,
    activeTab: ledgerTab,
    onChangeTab: (next, dir) => {
      setLedgerDir(dir);
      setLedgerTab(next);
    },
    containerRef: ledgerRef,
    stageRef: ledgerStageRef,
  });

  const [roiBasis, setRoiBasis] = useState<RoiBasis>('margin');
  const [search, setSearch] = useState('');
  const [sideFilter, setSideFilter] = useState<SideFilter>('ALL');
  const [orderCatFilter, setOrderCatFilter] = useState<OrderCatFilter>('ALL');
  const [histStatusFilter, setHistStatusFilter] = useState<string>('ALL');
  const [sortBy, setSortBy] = useState<AccountSortBy>('pnl_desc');

  const activeCurveData =
    curveMetric === 'daily_realized' ? DAILY_REALIZED_PNL : PORTFOLIO_CURVES[period][curveMetric];

  const filteredPositions = useMemo(() => {
    const q = search.trim().toUpperCase();
    return [...positions]
      .filter((p) => {
        if (q && !p.symbol.includes(q) && !p.position_id.toUpperCase().includes(q)) return false;
        if (sideFilter === 'LONG') return p.side === 'LONG';
        if (sideFilter === 'SHORT') return p.side === 'SHORT';
        if (sideFilter === 'OFF_UNIVERSE') return p.off_universe;
        return true;
      })
      .sort((a, b) => {
        if (sortBy === 'pnl_desc') return Number(b.unrealized_pnl_usdt) - Number(a.unrealized_pnl_usdt);
        if (sortBy === 'notional_desc') return Number(b.notional_usdt) - Number(a.notional_usdt);
        return b.updated_at_ms - a.updated_at_ms;
      });
  }, [positions, search, sideFilter, sortBy]);

  const filteredOpenOrders = useMemo(() => {
    const q = search.trim().toUpperCase();
    return openOrders.filter((o) => {
      if (q && !o.symbol.includes(q) && !o.order_id.toUpperCase().includes(q)) return false;
      if (orderCatFilter !== 'ALL' && o.category !== orderCatFilter) return false;
      return true;
    });
  }, [openOrders, search, orderCatFilter]);

  const filteredOrderHistory = useMemo(() => {
    const q = search.trim().toUpperCase();
    return orderHistory.filter((o) => {
      if (q && !o.symbol.includes(q) && !o.order_id.toUpperCase().includes(q)) return false;
      if (histStatusFilter !== 'ALL' && o.status !== histStatusFilter) return false;
      return true;
    });
  }, [orderHistory, search, histStatusFilter]);

  const filteredFills = useMemo(() => {
    const q = search.trim().toUpperCase();
    return fills.filter((f) => {
      if (
        q &&
        !f.symbol.includes(q) &&
        !f.fill_id.toUpperCase().includes(q) &&
        !f.order_id.toUpperCase().includes(q)
      ) {
        return false;
      }
      return true;
    });
  }, [fills, search]);

  const hasActiveFilters =
    search.trim().length > 0 ||
    sideFilter !== 'ALL' ||
    orderCatFilter !== 'ALL' ||
    histStatusFilter !== 'ALL';

  const clearFilters = () => {
    setSearch('');
    setSideFilter('ALL');
    setOrderCatFilter('ALL');
    setHistStatusFilter('ALL');
  };

  const heroProps = {
    account,
    positions,
    openOrders,
    theme,
    hide,
    currency,
    period,
    curveMetric,
    activeCurveData,
    hoverInfo,
    mobileChartOpen,
    onChangePeriod: setPeriod,
    onChangeCurveMetric: setCurveMetric,
    onHover: setHoverInfo,
    onToggleMobileChart: () => setMobileChartOpen((v) => !v),
    onManage,
  };

  return (
    <div className="r42-stack">
      {!isMobile ? <DesktopAccountHero {...heroProps} /> : <MobileAccountHero {...heroProps} />}

      {/* SIMULATION ACTIVITY BAR */}
      {simLogs.length > 0 && (
        <section className="r42-sim-bar" aria-label="本地模拟状态栏">
          <div className="r42-sim-bar-left">
            <span className="r42-dot accent" />
            <span>
              <strong>本地模拟已同步（{simLogs.length}）</strong>
              <span className="r42-muted-xs" style={{ marginLeft: 8 }}>
                {simLogs[0].summary} · {tradeStateLabel(simLogs[0].state)}
              </span>
            </span>
          </div>
          <button type="button" className="r42-btn ghost sm" onClick={onResetFixtures}>
            <IconRefresh size={13} />
            <span>重置示例</span>
          </button>
        </section>
      )}

      {/* TRADING LEDGER: POSITIONS (HYBRID CARDS / TABLE) + ORDERS / HISTORY / FILLS */}
      <section ref={ledgerRef} className="r42-surface r42-ledger" aria-label="持仓与交易台账">
        <LedgerFilterBar
          isMobile={isMobile}
          ledgerTab={ledgerTab}
          positionsCount={positions.length}
          openOrdersCount={openOrders.length}
          orderHistoryCount={orderHistory.length}
          fillsCount={fills.length}
          mobileFiltersOpen={mobileFiltersOpen}
          hasActiveFilters={hasActiveFilters}
          search={search}
          sideFilter={sideFilter}
          roiBasis={roiBasis}
          orderCatFilter={orderCatFilter}
          histStatusFilter={histStatusFilter}
          sortBy={sortBy}
          posLayout={posLayout}
          onChangeLedgerTab={(tab) => changeLedgerTab(tab)}
          onToggleMobileFilters={() => setMobileFiltersOpen((v) => !v)}
          onChangeSearch={setSearch}
          onChangeSideFilter={setSideFilter}
          onChangeRoiBasis={setRoiBasis}
          onChangeOrderCatFilter={setOrderCatFilter}
          onChangeHistStatusFilter={setHistStatusFilter}
          onChangeSortBy={setSortBy}
          onChangePosLayout={onChangePosLayout}
        />

        <div
          key={ledgerTab}
          ref={ledgerStageRef}
          className={`r42-tab-stage ${
            ledgerDir === 'left' ? 'enter-from-right' : ledgerDir === 'right' ? 'enter-from-left' : ''
          }`}
        >
          {ledgerTab === 'positions' && (
            <PositionsSection
              totalPositions={positions.length}
              positions={filteredPositions}
              hasActiveFilters={hasActiveFilters}
              isMobile={isMobile}
              posLayout={posLayout}
              roiBasis={roiBasis}
              hide={hide}
              currency={currency}
              onClearFilters={clearFilters}
              onSelectDetail={onSelectDetail}
              onManage={onManage}
            />
          )}

          {ledgerTab === 'open_orders' && (
            <OpenOrdersSection
              orders={filteredOpenOrders}
              hasActiveFilters={hasActiveFilters}
              isMobile={isMobile}
              hide={hide}
              onClearFilters={clearFilters}
              onSelectDetail={onSelectDetail}
              onManage={onManage}
              onSimulateFill={onSimulateFill}
            />
          )}

          {ledgerTab === 'order_history' && (
            <OrderHistorySection
              orders={filteredOrderHistory}
              isMobile={isMobile}
              hide={hide}
              currency={currency}
              onClearFilters={clearFilters}
              onSelectDetail={onSelectDetail}
            />
          )}

          {ledgerTab === 'fills' && (
            <FillsSection
              fills={filteredFills}
              isMobile={isMobile}
              hide={hide}
              currency={currency}
              onClearFilters={clearFilters}
              onSelectDetail={onSelectDetail}
            />
          )}
        </div>
      </section>
    </div>
  );
}
