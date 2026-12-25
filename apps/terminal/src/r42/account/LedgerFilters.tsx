import type { LedgerTab, RoiBasis } from '../../types/terminal';
import type { PositionLayoutMode } from '../helpers';
import { IconFilter, IconGrid, IconSearch, IconTable } from '../Icons';
import type { AccountSortBy, OrderCatFilter, SideFilter } from './types';

export interface LedgerFilterBarProps {
  isMobile: boolean;
  ledgerTab: LedgerTab;
  positionsCount: number;
  openOrdersCount: number;
  orderHistoryCount: number;
  fillsCount: number;
  mobileFiltersOpen: boolean;
  hasActiveFilters: boolean;
  search: string;
  sideFilter: SideFilter;
  roiBasis: RoiBasis;
  orderCatFilter: OrderCatFilter;
  histStatusFilter: string;
  sortBy: AccountSortBy;
  posLayout: PositionLayoutMode;
  onChangeLedgerTab: (tab: LedgerTab) => void;
  onToggleMobileFilters: () => void;
  onChangeSearch: (value: string) => void;
  onChangeSideFilter: (value: SideFilter) => void;
  onChangeRoiBasis: (value: RoiBasis) => void;
  onChangeOrderCatFilter: (value: OrderCatFilter) => void;
  onChangeHistStatusFilter: (value: string) => void;
  onChangeSortBy: (value: AccountSortBy) => void;
  onChangePosLayout: (mode: PositionLayoutMode) => void;
}

export function LedgerFilterBar({
  isMobile,
  ledgerTab,
  positionsCount,
  openOrdersCount,
  orderHistoryCount,
  fillsCount,
  mobileFiltersOpen,
  hasActiveFilters,
  search,
  sideFilter,
  roiBasis,
  orderCatFilter,
  histStatusFilter,
  sortBy,
  posLayout,
  onChangeLedgerTab,
  onToggleMobileFilters,
  onChangeSearch,
  onChangeSideFilter,
  onChangeRoiBasis,
  onChangeOrderCatFilter,
  onChangeHistStatusFilter,
  onChangeSortBy,
  onChangePosLayout,
}: LedgerFilterBarProps) {
  const tabItems: [LedgerTab, string, number][] = [
    ['positions', isMobile ? '持仓' : '当前持仓', positionsCount],
    ['open_orders', isMobile ? '委托' : '当前委托', openOrdersCount],
    ['order_history', isMobile ? '历史' : '历史委托', orderHistoryCount],
    ['fills', isMobile ? '成交' : '成交记录', fillsCount],
  ];

  return (
    <>
      <div className="r42-ledger-bar">
        <div className="r42-underline-tabs" role="tablist" aria-label="交易台账切换">
          {tabItems.map(([id, tabLabel, count]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={ledgerTab === id}
              className={`r42-utab ${ledgerTab === id ? 'active' : ''}`}
              onClick={() => onChangeLedgerTab(id)}
              data-testid={`ledger-tab-${id}`}
            >
              <span>{tabLabel}</span>
              {(id === 'positions' || id === 'open_orders') && (
                <span className="r42-count r42-num">{count}</span>
              )}
            </button>
          ))}
        </div>

        {isMobile ? (
          <button
            type="button"
            className={`r42-icon-btn ${mobileFiltersOpen || hasActiveFilters ? 'active' : ''}`}
            onClick={onToggleMobileFilters}
            aria-label="展开筛选与搜索"
            aria-expanded={mobileFiltersOpen}
            data-testid="mobile-filter-toggle"
          >
            <IconFilter size={15} />
          </button>
        ) : (
          <div className="r42-filters">
            <label className="r42-search">
              <IconSearch size={14} />
              <input
                type="search"
                placeholder="搜索合约…"
                aria-label="搜索合约或编号"
                value={search}
                onChange={(e) => onChangeSearch(e.target.value)}
              />
            </label>

            {ledgerTab === 'positions' && (
              <>
                <select
                  className="r42-select"
                  aria-label="持仓方向筛选"
                  value={sideFilter}
                  onChange={(e) => onChangeSideFilter(e.target.value as SideFilter)}
                >
                  <option value="ALL">全部持仓</option>
                  <option value="LONG">仅做多</option>
                  <option value="SHORT">仅做空</option>
                  <option value="OFF_UNIVERSE">观察外</option>
                </select>
                <select
                  className="r42-select"
                  aria-label="收益率口径"
                  value={roiBasis}
                  onChange={(e) => onChangeRoiBasis(e.target.value as RoiBasis)}
                >
                  <option value="margin">保证金 ROI</option>
                  <option value="notional">名义 ROI</option>
                </select>
                <select
                  className="r42-select"
                  aria-label="排序方式"
                  value={sortBy}
                  onChange={(e) => onChangeSortBy(e.target.value as AccountSortBy)}
                >
                  <option value="pnl_desc">按浮盈亏</option>
                  <option value="notional_desc">按名义敞口</option>
                  <option value="updated_desc">按更新时间</option>
                </select>

                {/* Coherent Desktop Position View Switcher (Persisted in localStorage) */}
                <div className="r42-view-toggle" role="group" aria-label="持仓视图模式">
                  <button
                    type="button"
                    className={`r42-vt-btn ${posLayout === 'cards' ? 'active' : ''}`}
                    onClick={() => onChangePosLayout('cards')}
                    aria-pressed={posLayout === 'cards'}
                    title="模块化卡片视图"
                    data-testid="pos-layout-cards"
                  >
                    <IconGrid size={14} />
                    <span>模块</span>
                  </button>
                  <button
                    type="button"
                    className={`r42-vt-btn ${posLayout === 'table' ? 'active' : ''}`}
                    onClick={() => onChangePosLayout('table')}
                    aria-pressed={posLayout === 'table'}
                    title="紧凑表格视图"
                    data-testid="pos-layout-table"
                  >
                    <IconTable size={14} />
                    <span>表格</span>
                  </button>
                </div>
              </>
            )}

            {ledgerTab === 'open_orders' && (
              <select
                className="r42-select"
                aria-label="委托类型筛选"
                value={orderCatFilter}
                onChange={(e) => onChangeOrderCatFilter(e.target.value as OrderCatFilter)}
              >
                <option value="ALL">全部委托</option>
                <option value="NORMAL">普通限价</option>
                <option value="ALGO">条件保护单</option>
              </select>
            )}

            {ledgerTab === 'order_history' && (
              <select
                className="r42-select"
                aria-label="历史状态筛选"
                value={histStatusFilter}
                onChange={(e) => onChangeHistStatusFilter(e.target.value)}
              >
                <option value="ALL">全部状态</option>
                <option value="FILLED">已成交</option>
                <option value="CANCELED">已撤销 / 部成撤单</option>
                <option value="EXPIRED">已过期</option>
                <option value="REJECTED">风控拒绝</option>
              </select>
            )}
          </div>
        )}
      </div>

      {/* Collapsible Mobile Filter Panel */}
      {isMobile && mobileFiltersOpen && (
        <div className="r42-m-filter-panel">
          <label className="r42-search" style={{ flex: 1 }}>
            <IconSearch size={14} />
            <input
              type="search"
              placeholder="搜索合约…"
              aria-label="搜索合约"
              value={search}
              onChange={(e) => onChangeSearch(e.target.value)}
            />
          </label>
          {ledgerTab === 'positions' && (
            <>
              <select
                className="r42-select"
                aria-label="筛选方向"
                value={sideFilter}
                onChange={(e) => onChangeSideFilter(e.target.value as SideFilter)}
              >
                <option value="ALL">全部</option>
                <option value="LONG">多仓</option>
                <option value="SHORT">空仓</option>
                <option value="OFF_UNIVERSE">观察外</option>
              </select>
              <select
                className="r42-select"
                aria-label="ROI口径"
                value={roiBasis}
                onChange={(e) => onChangeRoiBasis(e.target.value as RoiBasis)}
              >
                <option value="margin">保证金ROI</option>
                <option value="notional">名义ROI</option>
              </select>
            </>
          )}
          {ledgerTab === 'open_orders' && (
            <select
              className="r42-select"
              aria-label="委托类型"
              value={orderCatFilter}
              onChange={(e) => onChangeOrderCatFilter(e.target.value as OrderCatFilter)}
            >
              <option value="ALL">全部</option>
              <option value="NORMAL">普通</option>
              <option value="ALGO">保护单</option>
            </select>
          )}
          {ledgerTab === 'order_history' && (
            <select
              className="r42-select"
              aria-label="历史状态"
              value={histStatusFilter}
              onChange={(e) => onChangeHistStatusFilter(e.target.value)}
            >
              <option value="ALL">全部</option>
              <option value="FILLED">已成交</option>
              <option value="CANCELED">已撤销</option>
              <option value="EXPIRED">已过期</option>
              <option value="REJECTED">拒绝</option>
            </select>
          )}
        </div>
      )}
    </>
  );
}
