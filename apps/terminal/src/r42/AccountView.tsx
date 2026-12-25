import { label } from "./labels";
import { PortfolioManifestCard } from "./PortfolioAttributionPanel";
import { decimal, obj, safeSymbol } from "../contracts";
import type { LiveData } from "../adapters/apiAdapter";
import { useMemo, useRef, useState } from 'react';
import { DAILY_REALIZED_PNL, PORTFOLIO_CURVES } from '../data/fixtures';
import type {
  CurveMetric,
  DisplayCurrency,
  FillRecord,
  LedgerTab,
  PeriodKey,
  RoiBasis,
  SimulationLogEntry,
} from '../types/terminal';
import { formatMoney, formatPct, formatPrice, signedTone } from '../utils/format';
import { PortfolioChart } from './Charts';
import { useHorizontalTabSwipe } from './gestures';
import {
  baseAsset,
  formatShortStamp,
  marginModeText,
  orderSideText,
  orderStatusText,
  orderTypeText,
  sideShort,
  sideText,
  splitEquityParts,
  tradeStateLabel,
  type PositionLayoutMode,
  type ResolvedTheme,
} from './helpers';
import {
  AssetIcon,
  IconAlert,
  IconChevronDown,
  IconChevronRight,
  IconFilter,
  IconGrid,
  IconRefresh,
  IconSearch,
  IconShield,
  IconTable,
} from './Icons';
import type { DerivedAccount, DerivedPosition, SimOrderRecord } from './simEngine';

export type R42DetailSelection =
  | { kind: 'position'; positionId: string }
  | { kind: 'order'; orderId: string }
  | { kind: 'fill'; fill: FillRecord };

export type R42ActionTarget =
  | { action: 'CLOSE_POSITION'; positionId: string }
  | { action: 'SET_TP_SL'; positionId: string }
  | { action: 'AMEND_ORDER'; orderId: string }
  | { action: 'CANCEL_ORDER'; orderId: string };

const LEDGER_TABS: readonly LedgerTab[] = ['positions', 'open_orders', 'order_history', 'fills'];

const PERIODS: { id: PeriodKey; label: string }[] = [
  { id: '1D', label: '1D' },
  { id: '7D', label: '7D' },
  { id: '30D', label: '30D' },
  { id: '90D', label: '90D' },
  { id: 'ALL', label: '全部' },
];

const CURVES: { id: CurveMetric | 'daily_realized'; label: string }[] = [
  { id: 'equity', label: '资产净值' },
  { id: 'cum_pnl', label: '累计交易收益' },
  { id: 'daily_realized', label: '每日已实现' },
  { id: 'drawdown', label: '净值回撤' },
  { id: 'fee_funding', label: '费用与资金费' },
];

function RealizedCalendar({hide,currency}: {hide:boolean;currency:DisplayCurrency}) {
  const entries = useMemo(() => DAILY_REALIZED_PNL.map(d => ({date:new Date(d.time*1000).toISOString().slice(0,10),value:d.value})), []);
  const months = useMemo(() => [...new Set(entries.map(d => d.date.slice(0,7)))].sort(), [entries]);
  const [index,setIndex]=useState(months.length-1);
  const [selected,setSelected]=useState<string|null>(null);
  const month=months[index];
  const [year,m]=month.split('-').map(Number);
  const days=new Date(Date.UTC(year,m,0)).getUTCDate();
  const offset=(new Date(Date.UTC(year,m-1,1)).getUTCDay()+6)%7;
  const values=new Map(entries.filter(d=>d.date.startsWith(month)).map(d=>[Number(d.date.slice(-2)),d.value]));
  const total=[...values.values()].reduce((a,b)=>a+b,0);
  const blanks=Math.ceil((offset+days)/7)*7;
  return <div className="r42-calendar" data-testid="realized-calendar">
    <div className="r42-calendar-head">
      <div className="r42-calendar-month">
        <button type="button" aria-label="上个月" disabled={index===0} onClick={()=>{setIndex(i=>i-1);setSelected(null);}}>‹</button>
        <strong>{year}年{m}月</strong>
        <button type="button" aria-label="下个月" disabled={index===months.length-1} onClick={()=>{setIndex(i=>i+1);setSelected(null);}}>›</button>
      </div>
      <div className="r42-calendar-total"><span className="r42-muted-xs">已覆盖 {values.size} 日 · 合计</span><strong className={hide?'':signedTone(total.toFixed(2))}>{formatMoney(total.toFixed(2),{hide,currency,signed:true})} {currency}</strong></div>
    </div>
    <div className="r42-calendar-grid" role="group" aria-label="每日已实现盈亏日历 UTC">
      {['一','二','三','四','五','六','日'].map(d=><div key={d} className="r42-calendar-week">周{d}</div>)}
      {Array.from({length:42},(_,i)=>{
        const day=i-offset+1;
        if(day<1||day>days)return <div key={i} className={'r42-calendar-day blank'+(i>=blanks?' trailing-week':'')} aria-hidden="true"/>;
        const v=values.get(day);
        const label=v===undefined?'无数据':formatMoney(v.toFixed(2),{hide,currency,signed:true});
        const date=month+'-'+String(day).padStart(2,'0');
        const detail=date+' · '+label+(v===undefined?'':' '+currency);
        const cls='r42-calendar-day '+(v===undefined?'':hide?'has-value':v>0?'gain':v<0?'loss':'has-value');
        if(v===undefined)return <div key={i} className={cls} data-testid="calendar-missing" title={detail}><span className="r42-calendar-date">{day}</span><span className="r42-calendar-missing">—</span></div>;
        return <button key={i} type="button" className={cls+(selected===date?' selected':'')} data-testid="calendar-value" aria-label={detail} aria-pressed={selected===date} title={detail} onClick={()=>setSelected(prev=>prev===date?null:date)}>
          <span className="r42-calendar-date">{day}</span>
          <strong className={'r42-calendar-pnl '+(hide?'':signedTone(v.toFixed(2)))}>{label}</strong>
        </button>;
      })}
    </div>
    {selected ? <div className="r42-calendar-selection r42-num" data-testid="calendar-selected-detail"><span>{selected} · 已实现盈亏</span><strong className={hide?'':signedTone(values.get(Number(selected.slice(-2)))?.toFixed(2))}>{formatMoney(values.get(Number(selected.slice(-2)))?.toFixed(2),{hide,currency,signed:true})} {currency}</strong></div> : <div className="r42-calendar-selection r42-calendar-hint">选择有记录的日期，查看完整收益</div>}
    <div className="r42-calendar-note">UTC · {currency} · — 无历史数据（非零收益） · 历史快照不回填模拟成交</div>
  </div>;
}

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
  const [curveMetric, setCurveMetric] = useState<CurveMetric | 'daily_realized'>('equity');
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
  const [sideFilter, setSideFilter] = useState<'ALL' | 'LONG' | 'SHORT' | 'OFF_UNIVERSE'>('ALL');
  const [orderCatFilter, setOrderCatFilter] = useState<'ALL' | 'NORMAL' | 'ALGO'>('ALL');
  const [histStatusFilter, setHistStatusFilter] = useState<string>('ALL');
  const [sortBy, setSortBy] = useState<'pnl_desc' | 'notional_desc' | 'updated_desc'>('pnl_desc');

  const eqParts = splitEquityParts(account.total_equity_usdt, hide, currency);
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

  const curveNote =
    curveMetric === 'equity'
      ? period === '30D' || period === '90D' || period === 'ALL'
        ? '含周期内示例入金 +2,000 USDT（与累计交易收益分列核算）'
        : '反映账户总权益变动（含持仓浮盈亏）'
      : curveMetric === 'cum_pnl'
      ? '已剔除出入金划转，按零基线独立反映累计交易收益'
      : curveMetric === 'daily_realized'
      ? '按 UTC 日期展示近 14 日已实现盈亏快照；无数据不等于零收益'
      : curveMetric === 'drawdown'
      ? '水下回撤曲线 · 相对所选周期内净值峰值的回落幅度（0% 为峰值）'
      : '累计净成本阶梯曲线 · 汇总逐期手续费与资金费净流向（正值代表资金费净收入）';

  const firstUnprotected = account.unprotected_positions[0];

  const renderChartContextStrip = () => {
    if (curveMetric === 'daily_realized') return null;
    if (curveMetric === 'fee_funding') {
      return (
        <div className="r42-chart-kpi r42-num" data-testid="chart-kpi-fee">
          <span>
            {period} 交易手续费{' '}
            <strong className="negative">
              {formatMoney(account.period_fees_usdt[period], { hide, currency })} {currency}
            </strong>
          </span>
          <span className="r42-perf-dot" />
          <span>
            {period} 资金费净额{' '}
            <strong className={hide ? '' : signedTone(account.period_funding_usdt[period])}>
              {formatMoney(account.period_funding_usdt[period], { hide, currency, signed: true })} {currency}
            </strong>
          </span>
          <span className="r42-perf-dot" />
          <span className="r42-muted-xs">曲线为逐期净流向累计阶梯，周期汇总按费用/资金费分项列示</span>
        </div>
      );
    }
    if (curveMetric === 'drawdown') {
      return (
        <div className="r42-chart-kpi r42-num" data-testid="chart-kpi-drawdown">
          <span>
            {period} 最大回撤{' '}
            <strong className="negative">{formatPct(account.period_max_drawdown_pct[period], hide, false)}</strong>
          </span>
          <span className="r42-perf-dot" />
          <span>
            当前回撤 <strong>0.00%（处于周期新高附近）</strong>
          </span>
        </div>
      );
    }
    return null;
  };

  return (
    <div className="r42-stack">
      {/* ====================================================================
          DESKTOP: EDITORIAL MASTHEAD + 72/28 ANALYTICS & STOP-BASED RISK STAGE
         ==================================================================== */}
      {!isMobile ? (
        <>
          <section className="r42-masthead" aria-label="账户资产总览">
            <div className="r42-masthead-left">
              <div className="r42-eyebrow-row">
                <span className="r42-label">账户总权益</span>
                {currency === 'BTC' && <span className="r42-chip-muted">按 98,426.80 折算</span>}
                {currency === 'CNY' && <span className="r42-chip-muted">按 7.25 折算</span>}
                <span className="r42-muted-xs r42-num">快照 12-12 11:00 UTC</span>
              </div>
              <div className="r42-equity-row r42-num" data-testid="total-equity-value">
                <span className="r42-equity-whole">{eqParts.whole}</span>
                {eqParts.frac && <span className="r42-equity-frac">{eqParts.frac}</span>}
                <span className="r42-equity-unit">{currency}</span>
              </div>
              <div className="r42-perf-inline r42-num">
                <span className="r42-perf-pill">
                  <span>持仓浮盈 ({positions.length})</span>
                  <strong
                    className={hide ? '' : signedTone(account.total_unrealized_pnl_usdt)}
                    data-testid="total-unrealized-pnl"
                  >
                    {formatMoney(account.total_unrealized_pnl_usdt, { hide, currency, signed: true })}
                  </strong>
                </span>
                <span className="r42-perf-dot" aria-hidden="true" />
                <span className="r42-perf-inline-item">
                  <span>今日已实现</span>
                  <strong
                    className={hide ? '' : signedTone(account.today_realized_pnl_usdt)}
                    data-testid="today-realized-pnl"
                  >
                    {formatMoney(account.today_realized_pnl_usdt, { hide, currency, signed: true })}
                  </strong>
                </span>
                <span className="r42-perf-dot" aria-hidden="true" />
                <span className="r42-perf-inline-item">
                  <span>{period} 净收益</span>
                  <strong
                    className={hide ? '' : signedTone(account.period_net_pnl_usdt[period])}
                    data-testid="period-net-pnl"
                  >
                    {formatMoney(account.period_net_pnl_usdt[period], { hide, currency, signed: true })}
                  </strong>
                </span>
                <span className="r42-perf-dot" aria-hidden="true" />
                <span className="r42-perf-inline-item">
                  <span>{period} 最大回撤</span>
                  <strong className="negative">
                    {formatPct(account.period_max_drawdown_pct[period], hide, false)}
                  </strong>
                </span>
              </div>
            </div>

            <div className="r42-capital-strip r42-num" aria-label="资金与保证金概览">
              <div className="r42-cap-item">
                <span>可用保证金</span>
                <strong data-testid="available-margin-value">
                  {formatMoney(account.available_margin_usdt, { hide, currency })}
                </strong>
              </div>
              <div className="r42-cap-item">
                <span>已占保证金 ({account.margin_ratio_pct}%)</span>
                <strong data-testid="used-margin-value">
                  {formatMoney(account.used_margin_usdt, { hide, currency })}
                </strong>
              </div>
              <div className="r42-cap-item">
                <span>持仓总敞口</span>
                <strong data-testid="gross-exposure-value">
                  {formatMoney(account.gross_exposure_usdt, { hide, currency })}
                </strong>
              </div>
              <div className="r42-cap-item">
                <span>有效杠杆</span>
                <strong data-testid="effective-leverage-value">
                  {hide ? '••' : `${account.effective_leverage}x`}
                </strong>
              </div>
            </div>
          </section>

          <section className={'r42-perf-grid '+(curveMetric==='daily_realized'?'calendar-mode':'')} aria-label="收益表现与止损风险预算">
            <div className="r42-surface r42-perf-main">
              <div className="r42-toolbar">
                <div className="r42-underline-tabs compact" role="tablist" aria-label="绩效曲线指标">
                  {CURVES.map((c) => (
                    <button
                      key={c.id}
                      type="button"
                      role="tab"
                      aria-selected={curveMetric === c.id}
                      className={`r42-utab ${curveMetric === c.id ? 'active' : ''}`}
                      onClick={() => {
                        setCurveMetric(c.id);
                        setHoverInfo(null);
                      }}
                      data-testid={`curve-tab-${c.id}`}
                    >
                      {c.label}
                    </button>
                  ))}
                </div>

                {curveMetric !== 'daily_realized' && (
                  <div className="r42-periods" role="group" aria-label="统计周期">
                    {PERIODS.map((p) => (
                      <button
                        key={p.id}
                        type="button"
                        className={`r42-period-btn ${period === p.id ? 'active' : ''}`}
                        onClick={() => {
                          setPeriod(p.id);
                          setHoverInfo(null);
                        }}
                        data-testid={`period-btn-${p.id}`}
                      >
                        {p.label}
                      </button>
                    ))}
                  </div>
                )}
              </div>

              {renderChartContextStrip()}

              {curveMetric === 'daily_realized' ? <RealizedCalendar hide={hide} currency={currency} /> : (<PortfolioChart
                data={activeCurveData}
                metric={curveMetric}
                theme={theme}
                hide={hide}
                currency={currency}
                height={curveMetric === 'drawdown' || curveMetric === 'fee_funding' ? 216 : 252}
                onHover={setHoverInfo}
              />)}

              {curveMetric !== 'daily_realized' && <div className="r42-chart-foot">
                <span>
                  {hoverInfo
                    ? `${hoverInfo.time} · ${hoverInfo.value}${hoverInfo.sub ? ` (${hoverInfo.sub})` : ''}`
                    : curveNote}
                  {account.has_sim_mutations
                    ? '（历史曲线为基线快照，上方账户汇总已同步本地模拟成交）'
                    : ''}
                </span>
                <span className="r42-num">
                  {period} 费用 {formatMoney(account.period_fees_usdt[period], { hide, currency })} · 资金费{' '}
                  {formatMoney(account.period_funding_usdt[period], { hide, currency, signed: true })}
                </span>
              </div>}
            </div>

            {/* Subordinate Risk & Protection Sidebar — Stop-Distance-Based Fixed-R (Section 4.1) */}
            <aside className="r42-surface-quiet r42-risk-aside" aria-label="止损距离风险预算与保护状态">
              <div className="r42-aside-section">
                <div className="r42-aside-head">
                  <span className="r42-aside-title">止损保护覆盖</span>
                  <strong className="r42-num">
                    {account.protected_count} / {positions.length}
                  </strong>
                </div>

                {firstUnprotected ? (
                  <div className="r42-guard-banner warn" data-testid="unprotected-alert">
                    <div className="r42-guard-row">
                      <IconAlert size={15} />
                      <span>
                        {account.unprotected_positions.map((p) => baseAsset(p.symbol)).join('、')} 缺少止损保护
                      </span>
                    </div>
                    <button
                      type="button"
                      className="r42-link-btn"
                      onClick={() => onManage({ action: 'SET_TP_SL', positionId: firstUnprotected.position_id })}
                    >
                      立即补设
                    </button>
                  </div>
                ) : (
                  <div className="r42-guard-banner ok" data-testid="all-protected-badge">
                    <div className="r42-guard-row">
                      <IconShield size={15} />
                      <span>全部持仓均已配置有效止损单</span>
                    </div>
                  </div>
                )}
              </div>

              <div className="r42-aside-section" data-testid="fixed-r-summary">
                <div className="r42-aside-head">
                  <span className="r42-aside-title">止损距离风险 (Fixed-R)</span>
                  <strong
                    className={`r42-num ${
                      account.fixed_r.budget_status === 'UNPROTECTED_BLOCKED' ? 'r42-warn-text' : ''
                    }`}
                    data-testid="fixed-r-used-value"
                  >
                    {formatMoney(account.fixed_r.known_stop_risk_usdt, { hide, currency })}{' '}
                    <span className="r42-muted-xs">({account.fixed_r.utilization_pct}%)</span>
                  </strong>
                </div>

                <div
                  className="r42-meter"
                  role="progressbar"
                  aria-valuenow={account.fixed_r.utilization_pct}
                  aria-valuemin={0}
                  aria-valuemax={100}
                >
                  <div
                    className={`r42-meter-bar ${
                      account.fixed_r.budget_status === 'UNPROTECTED_BLOCKED' ? 'warn' : ''
                    }`}
                    style={{ width: `${account.fixed_r.utilization_pct}%` }}
                  />
                </div>

                <div className="r42-aside-kv r42-num">
                  <div>
                    <span>1R 上限 ({account.fixed_r.per_trade_pct}%)</span>
                    <strong>{formatMoney(account.fixed_r.per_trade_budget_usdt, { hide, currency })}</strong>
                  </div>
                  <div>
                    <span>组合净余量 ({account.fixed_r.portfolio_pct}% 上限)</span>
                    <strong
                      className={account.fixed_r.remaining_budget_usdt === null ? 'r42-warn-text' : ''}
                      data-testid="fixed-r-remaining-value"
                    >
                      {account.fixed_r.remaining_budget_usdt === null
                        ? '受限 (待补止损)'
                        : formatMoney(account.fixed_r.remaining_budget_usdt, { hide, currency })}
                    </strong>
                  </div>
                </div>

                <div className="r42-muted-xs" data-testid="fixed-r-status-note">
                  {account.fixed_r.budget_status === 'UNPROTECTED_BLOCKED'
                    ? `已保护持仓止损风险 ${formatMoney(account.fixed_r.known_stop_risk_usdt, { hide, currency })}；因 ${account.fixed_r.unprotected_risk_symbols
                        .map(baseAsset)
                        .join('、')} 未设止损，暂不核算净余量。`
                    : account.fixed_r.budget_status === 'PENDING_ORDER_UNPROTECTED'
                    ? `全部持仓已按止损距离计入风险（含 10bps 费滑点）；另检出 ${account.fixed_r.pending_unprotected_orders
                        .map((o) => baseAsset(o.symbol))
                        .join('、')} 未附止损开仓挂单。`
                    : '全部持仓与挂单均受止损约束（按标记价至止损价 + 10bps 费滑点核算）。'}
                </div>
              </div>

              <div className="r42-aside-section r42-aside-kv r42-num">
                <div>
                  <span>钱包结余 (已结算)</span>
                  <strong data-testid="wallet-balance-value">
                    {formatMoney(account.wallet_balance_usdt, { hide, currency })}
                  </strong>
                </div>
                <div>
                  <span>活跃委托 (普通 / 条件)</span>
                  <strong>
                    {openOrders.filter((o) => o.category === 'NORMAL').length} /{' '}
                    {openOrders.filter((o) => o.category === 'ALGO').length}
                  </strong>
                </div>
              </div>
            </aside>
          </section>
        </>
      ) : (
        /* ====================================================================
           MOBILE: COMPACT NATIVE EQUITY HEADER (BTC + SOL cleanly above fold)
           ==================================================================== */
        <section className="r42-m-hero" aria-label="移动端账户概览">
          <div className="r42-m-hero-top">
            <div>
              <div className="r42-label">账户总权益 ({currency})</div>
              <div className="r42-m-equity r42-num" data-testid="total-equity-value">
                <span>{eqParts.whole}</span>
                {eqParts.frac && <span className="r42-m-equity-frac">{eqParts.frac}</span>}
              </div>
            </div>
            <div className="r42-m-pnl-col r42-num">
              <div>
                <span>浮盈</span>
                <strong
                  className={hide ? '' : signedTone(account.total_unrealized_pnl_usdt)}
                  data-testid="total-unrealized-pnl"
                >
                  {formatMoney(account.total_unrealized_pnl_usdt, { hide, currency, signed: true })}
                </strong>
              </div>
              <div>
                <span>今日</span>
                <strong
                  className={hide ? '' : signedTone(account.today_realized_pnl_usdt)}
                  data-testid="today-realized-pnl"
                >
                  {formatMoney(account.today_realized_pnl_usdt, { hide, currency, signed: true })}
                </strong>
              </div>
            </div>
          </div>

          <div className="r42-m-cap-row r42-num">
            <div>
              <span>可用保证金</span>
              <strong data-testid="available-margin-value">
                {formatMoney(account.available_margin_usdt, { hide, currency })}
              </strong>
            </div>
            <div>
              <span>止损风险</span>
              <strong data-testid="fixed-r-used-value">
                {formatMoney(account.fixed_r.known_stop_risk_usdt, { hide, currency })}
              </strong>
            </div>
            <div className="right">
              <span>风险余量</span>
              <strong
                className={account.fixed_r.remaining_budget_usdt === null ? 'r42-warn-text' : ''}
                data-testid="fixed-r-remaining-value"
              >
                {account.fixed_r.remaining_budget_usdt === null
                  ? '受限 (缺止损)'
                  : formatMoney(account.fixed_r.remaining_budget_usdt, { hide, currency })}
              </strong>
            </div>
          </div>

          <div className="r42-m-spark">
            <button
              type="button"
              className="r42-m-spark-head"
              onClick={() => setMobileChartOpen((v) => !v)}
              aria-expanded={mobileChartOpen}
              data-testid="mobile-chart-toggle"
            >
              <span className="r42-num">
                {period} 净收益{' '}
                <strong
                  className={hide ? '' : signedTone(account.period_net_pnl_usdt[period])}
                  data-testid="period-net-pnl"
                >
                  {formatMoney(account.period_net_pnl_usdt[period], { hide, currency, signed: true })}
                </strong>
              </span>
              <span className="r42-m-spark-btn">
                {mobileChartOpen ? '收起' : '收益曲线'}
                <IconChevronDown
                  size={13}
                  style={{ transform: mobileChartOpen ? 'rotate(180deg)' : undefined, transition: 'transform 140ms' }}
                />
              </span>
            </button>

            {!mobileChartOpen ? (
              <PortfolioChart
                data={PORTFOLIO_CURVES[period].cum_pnl}
                metric="cum_pnl"
                theme={theme}
                hide={hide}
                currency={currency}
                height={42}
                minimal
              />
            ) : (
              <div className="r42-m-chart-box">
                <div className="r42-underline-tabs compact scroll" role="tablist">
                  {CURVES.map((c) => (
                    <button
                      key={c.id}
                      type="button"
                      role="tab"
                      aria-selected={curveMetric === c.id}
                      className={`r42-utab ${curveMetric === c.id ? 'active' : ''}`}
                      onClick={() => setCurveMetric(c.id)}
                      data-testid={`curve-tab-${c.id}`}
                    >
                      {c.label}
                    </button>
                  ))}
                </div>
                {curveMetric !== 'daily_realized' && (
                  <div className="r42-periods">
                    {PERIODS.map((p) => (
                      <button
                        key={p.id}
                        type="button"
                        className={`r42-period-btn ${period === p.id ? 'active' : ''}`}
                        onClick={() => setPeriod(p.id)}
                        data-testid={`period-btn-${p.id}`}
                      >
                        {p.label}
                      </button>
                    ))}
                  </div>
                )}
                {renderChartContextStrip()}
                {curveMetric === 'daily_realized' ? <RealizedCalendar hide={hide} currency={currency} /> : (<PortfolioChart
                  data={activeCurveData}
                  metric={curveMetric}
                  theme={theme}
                  hide={hide}
                  currency={currency}
                  height={164}
                />)}
                {curveMetric !== 'daily_realized' && <div className="r42-muted-xs">{curveNote}</div>}
              </div>
            )}
          </div>

          {firstUnprotected && (
            <div className="r42-guard-banner warn compact" data-testid="unprotected-alert">
              <div className="r42-guard-row">
                <IconAlert size={14} />
                <span>
                  {account.unprotected_positions.map((p) => baseAsset(p.symbol)).join('、')} 未设止损 · 净余量已阻断
                </span>
              </div>
              <button
                type="button"
                className="r42-link-btn"
                onClick={() => onManage({ action: 'SET_TP_SL', positionId: firstUnprotected.position_id })}
              >
                补设
              </button>
            </div>
          )}
        </section>
      )}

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

      {/* ====================================================================
          TRADING LEDGER: POSITIONS (HYBRID CARDS / TABLE) + ORDERS / HISTORY / FILLS
         ==================================================================== */}
      <section ref={ledgerRef} className="r42-surface r42-ledger" aria-label="持仓与交易台账">
        <div className="r42-ledger-bar">
          <div className="r42-underline-tabs" role="tablist" aria-label="交易台账切换">
            {(
              [
                ['positions', isMobile ? '持仓' : '当前持仓', positions.length],
                ['open_orders', isMobile ? '委托' : '当前委托', openOrders.length],
                ['order_history', isMobile ? '历史' : '历史委托', orderHistory.length],
                ['fills', isMobile ? '成交' : '成交记录', fills.length],
              ] as [LedgerTab, string, number][]
            ).map(([id, label, count]) => (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={ledgerTab === id}
                className={`r42-utab ${ledgerTab === id ? 'active' : ''}`}
                onClick={() => changeLedgerTab(id)}
                data-testid={`ledger-tab-${id}`}
              >
                <span>{label}</span>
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
              onClick={() => setMobileFiltersOpen((v) => !v)}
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
                  onChange={(e) => setSearch(e.target.value)}
                />
              </label>

              {ledgerTab === 'positions' && (
                <>
                  <select
                    className="r42-select"
                    aria-label="持仓方向筛选"
                    value={sideFilter}
                    onChange={(e) => setSideFilter(e.target.value as typeof sideFilter)}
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
                    onChange={(e) => setRoiBasis(e.target.value as RoiBasis)}
                  >
                    <option value="margin">保证金 ROI</option>
                    <option value="notional">名义 ROI</option>
                  </select>
                  <select
                    className="r42-select"
                    aria-label="排序方式"
                    value={sortBy}
                    onChange={(e) => setSortBy(e.target.value as typeof sortBy)}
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
                  onChange={(e) => setOrderCatFilter(e.target.value as typeof orderCatFilter)}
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
                  onChange={(e) => setHistStatusFilter(e.target.value)}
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
                onChange={(e) => setSearch(e.target.value)}
              />
            </label>
            {ledgerTab === 'positions' && (
              <>
                <select
                  className="r42-select"
                  aria-label="筛选方向"
                  value={sideFilter}
                  onChange={(e) => setSideFilter(e.target.value as typeof sideFilter)}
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
                  onChange={(e) => setRoiBasis(e.target.value as RoiBasis)}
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
                onChange={(e) => setOrderCatFilter(e.target.value as typeof orderCatFilter)}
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
                onChange={(e) => setHistStatusFilter(e.target.value)}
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

        <div
          key={ledgerTab}
          ref={ledgerStageRef}
          className={`r42-tab-stage ${ledgerDir === 'left' ? 'enter-from-right' : ledgerDir === 'right' ? 'enter-from-left' : ''}`}
        >
        {/* TAB 1: POSITIONS */}
        {ledgerTab === 'positions' &&
          (filteredPositions.length === 0 ? (
            <div className="r42-empty">
              <p>{positions.length === 0 ? '当前暂无在途持仓' : '没有符合当前筛选条件的持仓'}</p>
              {hasActiveFilters && (
                <button type="button" className="r42-btn subtle sm" onClick={clearFilters}>
                  清除筛选
                </button>
              )}
            </div>
          ) : !isMobile || posLayout === 'table' ? (
            posLayout === 'cards' ? (
              /* ==============================================================
                 DESKTOP MODULAR POSITION GRID (2-Col Purpose-Built Desk Modules)
                 ============================================================== */
              <div className="r42-pos-grid" data-testid="positions-cards-grid">
                {filteredPositions.map((pos) => {
                  const roi = roiBasis === 'margin' ? pos.roi_margin_pct : pos.roi_notional_pct;
                  return (
                    <article
                      key={pos.position_id}
                      className={`r42-pos-module ${pos.stop_risk_status !== 'BOUNDED' ? 'is-unprotected' : ''}`}
                      onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
                      data-testid={`pos-row-${pos.symbol}`}
                    >
                      {/* Row 1: Asset Identity + Headline Unrealized PnL & ROI */}
                      <div className="r42-pm-head">
                        <div className="r42-sym-cell">
                          <AssetIcon symbol={pos.symbol} size={30} />
                          <div>
                            <div className="r42-sym-line">
                              <strong className="r42-sym-name">{baseAsset(pos.symbol)} 永续</strong>
                              <span className={`r42-pill ${pos.side === 'LONG' ? 'long' : 'short'}`}>
                                {sideText(pos.side)} {pos.leverage}x
                              </span>
                              <span className="r42-sub-tag">{marginModeText(pos.margin_mode)}</span>
                              {pos.off_universe && <span className="r42-pill warn">观察外</span>}
                              {pos.active_close_orders.length > 0 && (
                                <span className="r42-pill accent">挂单平仓 {pos.active_close_orders.length}</span>
                              )}
                            </div>
                            <div className="r42-row-sub">持仓 {pos.duration_label}</div>
                          </div>
                        </div>

                        <div className="r42-pm-pnl right r42-num">
                          <div className={`r42-pm-pnl-val ${hide ? '' : signedTone(pos.unrealized_pnl_usdt)}`}>
                            {formatMoney(pos.unrealized_pnl_usdt, { hide, currency, signed: true })}{' '}
                            <span>{currency}</span>
                          </div>
                          <div className={`r42-pm-roi ${hide ? '' : signedTone(roi)}`}>
                            {roiBasis === 'margin' ? '保证金' : '名义'} ROI {formatPct(roi, hide)}
                          </div>
                        </div>
                      </div>

                      {/* Row 2: 4-Column Hairline Telemetry Grid */}
                      <div className="r42-pm-telemetry r42-num">
                        <div>
                          <span>持仓量 / 敞口</span>
                          <strong data-testid={`pos-qty-${pos.symbol}`}>
                            {hide ? '••••' : pos.qty} {baseAsset(pos.symbol)}
                          </strong>
                          <em>
                            {formatMoney(pos.notional_usdt, { hide, currency })} {currency}
                          </em>
                        </div>
                        <div>
                          <span>开仓 / 标记价</span>
                          <strong>{formatPrice(pos.entry_price, hide)}</strong>
                          <em>标记 {formatPrice(pos.mark_price, hide)}</em>
                        </div>
                        <div>
                          <span>保证金 / 强平价</span>
                          <strong>{formatMoney(pos.margin_usdt, { hide, currency })}</strong>
                          <em className={pos.liquidation_price ? 'r42-warn-text' : ''}>
                            强平 {pos.liquidation_price ? formatPrice(pos.liquidation_price, hide) : '—'}
                          </em>
                        </div>
                        <div className="right">
                          <span>1R 止损风险</span>
                          <strong
                            className={pos.stop_risk_usdt ? '' : 'r42-warn-text'}
                            data-testid={`pos-risk-${pos.symbol}`}
                          >
                            {pos.stop_risk_usdt
                              ? `${formatMoney(pos.stop_risk_usdt, { hide, currency })}`
                              : '未受保护'}
                          </strong>
                          <em>
                            {pos.stop_distance_pct ? `距止损 ${pos.stop_distance_pct}%` : '风险无上限'}
                          </em>
                        </div>
                      </div>

                      {/* Row 3: Protection Status + Inline Actions */}
                      <div className="r42-pm-foot" onClick={(e) => e.stopPropagation()}>
                        <div className="r42-pm-prot r42-num" data-testid={`pos-prot-${pos.symbol}`}>
                          <span className={`r42-pm-dot ${pos.sl_price ? 'ok' : 'warn'}`} />
                          <span className={pos.sl_price ? '' : 'r42-warn-text'}>
                            {pos.sl_price ? `SL ${formatPrice(pos.sl_price, hide)}` : '未设止损'}
                          </span>
                          <span className="r42-perf-dot" />
                          <span className="r42-muted-xs">
                            {pos.tp_targets.length > 1
                              ? `${pos.tp_targets.length} 档止盈 (${formatPrice(pos.tp_targets[0].price, hide)}…)`
                              : pos.tp_targets.length === 1
                              ? `TP ${formatPrice(pos.tp_targets[0].price, hide)}`
                              : '未设止盈'}
                          </span>
                        </div>

                        <div className="r42-row-actions">
                          <button
                            type="button"
                            className="r42-btn ghost sm"
                            onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
                          >
                            分析
                          </button>
                          <button
                            type="button"
                            className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'} sm`}
                            onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
                            data-testid={`btn-tpsl-${pos.symbol}`}
                          >
                            止盈止损
                          </button>
                          <button
                            type="button"
                            className="r42-btn danger-soft sm"
                            onClick={() => onManage({ action: 'CLOSE_POSITION', positionId: pos.position_id })}
                            data-testid={`btn-close-${pos.symbol}`}
                          >
                            平仓
                          </button>
                        </div>
                      </div>
                    </article>
                  );
                })}
              </div>
            ) : (
              /* ==============================================================
                 DESKTOP COMPACT TABLE VIEW (Switchable Alternative)
                 ============================================================== */
              <div className="r42-table-wrap">
                <table className="r42-table" data-testid="positions-table">
                  <thead>
                    <tr>
                      <th>合约与方向</th>
                      <th className="right">持仓量 / 名义敞口</th>
                      <th className="right">开仓均价 / 标记价</th>
                      <th className="right">保证金 / 强平价</th>
                      <th className="right">未实现盈亏 ({roiBasis === 'margin' ? '保证金 ROI' : '名义 ROI'})</th>
                      <th className="right">止损保护 / 1R 风险</th>
                      <th className="right">管理</th>
                    </tr>
                  </thead>
                  <tbody>
                    {filteredPositions.map((pos) => {
                      const roi = roiBasis === 'margin' ? pos.roi_margin_pct : pos.roi_notional_pct;
                      return (
                        <tr
                          key={pos.position_id}
                          onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
                          data-testid={`pos-row-${pos.symbol}`}
                        >
                          <td>
                            <div className="r42-sym-cell">
                              <AssetIcon symbol={pos.symbol} size={28} />
                              <div>
                                <div className="r42-sym-line">
                                  <strong className="r42-sym-name">{baseAsset(pos.symbol)}</strong>
                                  <span className={`r42-pill ${pos.side === 'LONG' ? 'long' : 'short'}`}>
                                    {sideText(pos.side)} {pos.leverage}x
                                  </span>
                                  <span className="r42-sub-tag">{marginModeText(pos.margin_mode)}</span>
                                  {pos.off_universe && <span className="r42-pill warn">观察外</span>}
                                </div>
                                <div className="r42-row-sub">
                                  持仓 {pos.duration_label}
                                  {pos.active_close_orders.length > 0 && (
                                    <span className="r42-pending-tag">
                                      · 挂单平仓 {pos.active_close_orders.length} 笔
                                    </span>
                                  )}
                                </div>
                              </div>
                            </div>
                          </td>
                          <td className="right r42-num">
                            <div className="r42-cell-strong" data-testid={`pos-qty-${pos.symbol}`}>
                              {hide ? '••••' : pos.qty} {baseAsset(pos.symbol)}
                            </div>
                            <div className="r42-row-sub">
                              {formatMoney(pos.notional_usdt, { hide, currency })} {currency}
                            </div>
                          </td>
                          <td className="right r42-num">
                            <div className="r42-cell-strong">{formatPrice(pos.entry_price, hide)}</div>
                            <div className="r42-row-sub">标记 {formatPrice(pos.mark_price, hide)}</div>
                          </td>
                          <td className="right r42-num">
                            <div className="r42-cell-strong">{formatMoney(pos.margin_usdt, { hide, currency })}</div>
                            <div className="r42-row-sub">
                              强平{' '}
                              <span className={pos.liquidation_price ? 'r42-warn-text' : ''}>
                                {pos.liquidation_price ? formatPrice(pos.liquidation_price, hide) : '—'}
                              </span>
                            </div>
                          </td>
                          <td className="right r42-num">
                            <div className={`r42-pnl-strong ${hide ? '' : signedTone(pos.unrealized_pnl_usdt)}`}>
                              {formatMoney(pos.unrealized_pnl_usdt, { hide, currency, signed: true })} {currency}
                            </div>
                            <div className={`r42-row-sub ${hide ? '' : signedTone(roi)}`}>
                              {formatPct(roi, hide)}
                            </div>
                          </td>
                          <td className="right r42-num" data-testid={`pos-prot-${pos.symbol}`}>
                            <div className={pos.sl_price ? 'r42-cell-strong' : 'r42-warn-text r42-cell-strong'}>
                              {pos.sl_price ? `SL ${formatPrice(pos.sl_price, hide)}` : '未设止损'}
                            </div>
                            <div className="r42-row-sub" data-testid={`pos-risk-${pos.symbol}`}>
                              {pos.stop_risk_usdt
                                ? `风险 ${formatMoney(pos.stop_risk_usdt, { hide, currency })}`
                                : '未受保护'}
                              {pos.tp_targets.length > 1
                                ? ` · ${pos.tp_targets.length} 档止盈`
                                : pos.tp_targets.length === 1
                                ? ` · TP ${formatPrice(pos.tp_targets[0].price, hide)}`
                                : ''}
                            </div>
                          </td>
                          <td className="right" onClick={(e) => e.stopPropagation()}>
                            <div className="r42-row-actions">
                              <button
                                type="button"
                                className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'} sm`}
                                onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
                                data-testid={`btn-tpsl-${pos.symbol}`}
                              >
                                止盈止损
                              </button>
                              <button
                                type="button"
                                className="r42-btn danger-soft sm"
                                onClick={() => onManage({ action: 'CLOSE_POSITION', positionId: pos.position_id })}
                                data-testid={`btn-close-${pos.symbol}`}
                              >
                                平仓
                              </button>
                            </div>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )
          ) : (
            /* Native Mobile Position Cards */
            <div className="r42-m-cards">
              {filteredPositions.map((pos) => {
                const roi = roiBasis === 'margin' ? pos.roi_margin_pct : pos.roi_notional_pct;
                return (
                  <article
                    key={pos.position_id}
                    className={`r42-pos-card ${pos.stop_risk_status !== 'BOUNDED' ? 'is-unprotected' : ''}`}
                    onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
                    data-testid={`m-pos-card-${pos.symbol}`}
                  >
                    <div className="r42-pos-card-top">
                      <div className="r42-sym-line">
                        <AssetIcon symbol={pos.symbol} size={24} />
                        <strong className="r42-sym-name">{baseAsset(pos.symbol)} 永续</strong>
                        <span className={`r42-pill ${pos.side === 'LONG' ? 'long' : 'short'}`}>
                          {sideShort(pos.side)} · {marginModeText(pos.margin_mode)} {pos.leverage}x
                        </span>
                        {pos.off_universe && <span className="r42-pill warn">观察外</span>}
                      </div>
                      <span className="r42-card-more">
                        分析 <IconChevronRight size={13} />
                      </span>
                    </div>

                    <div className="r42-pos-card-pnl r42-num">
                      <div>
                        <span>未实现盈亏 ({currency})</span>
                        <strong className={hide ? '' : signedTone(pos.unrealized_pnl_usdt)}>
                          {formatMoney(pos.unrealized_pnl_usdt, { hide, currency, signed: true })}
                        </strong>
                      </div>
                      <div className="right">
                        <span>收益率 ({roiBasis === 'margin' ? '保证金' : '名义'})</span>
                        <strong className={hide ? '' : signedTone(roi)}>{formatPct(roi, hide)}</strong>
                      </div>
                    </div>

                    <div className="r42-pos-card-metrics r42-num">
                      <div>
                        <span>持仓量</span>
                        <strong data-testid={`pos-qty-${pos.symbol}`}>
                          {hide ? '••••' : pos.qty} {baseAsset(pos.symbol)}
                        </strong>
                      </div>
                      <div>
                        <span>开仓均价</span>
                        <strong>{formatPrice(pos.entry_price, hide)}</strong>
                      </div>
                      <div className="right">
                        <span>标记价格</span>
                        <strong>{formatPrice(pos.mark_price, hide)}</strong>
                      </div>
                    </div>

                    <div className="r42-pos-card-prot r42-num">
                      <span className={pos.stop_risk_status === 'BOUNDED' ? '' : 'r42-warn-text'}>
                        {pos.sl_price === null
                          ? '未设止损'
                          : pos.stop_risk_status !== 'BOUNDED'
                          ? '止损保护不完整'
                          : `SL ${formatPrice(pos.sl_price, hide)}`}
                        {pos.tp_targets.length > 1
                          ? ` · ${pos.tp_targets.length}档TP`
                          : pos.tp_targets.length === 1
                          ? ` · TP ${formatPrice(pos.tp_targets[0].price, hide)}`
                          : ''}
                      </span>
                      <span>
                        1R{' '}
                        <strong className={pos.stop_risk_usdt ? '' : 'r42-warn-text'}>
                          {pos.stop_risk_usdt ? formatMoney(pos.stop_risk_usdt, { hide, currency }) : '无保护'}
                        </strong>
                      </span>
                    </div>

                    <div className="r42-pos-card-btns" onClick={(e) => e.stopPropagation()}>
                      <button
                        type="button"
                        className={`r42-btn ${pos.stop_risk_status !== 'BOUNDED' ? 'primary' : 'subtle'} sm`}
                        onClick={() => onManage({ action: 'SET_TP_SL', positionId: pos.position_id })}
                      >
                        止盈止损
                      </button>
                      <button
                        type="button"
                        className="r42-btn subtle sm"
                        onClick={() => onSelectDetail({ kind: 'position', positionId: pos.position_id })}
                      >
                        收益详情
                      </button>
                      <button
                        type="button"
                        className="r42-btn danger-soft sm"
                        onClick={() => onManage({ action: 'CLOSE_POSITION', positionId: pos.position_id })}
                      >
                        平仓
                      </button>
                    </div>
                  </article>
                );
              })}
            </div>
          ))}

        {/* TAB 2: OPEN ORDERS (Tabular on Desktop) */}
        {ledgerTab === 'open_orders' &&
          (filteredOpenOrders.length === 0 ? (
            <div className="r42-empty">
              <p>当前暂无活跃委托</p>
              {hasActiveFilters && (
                <button type="button" className="r42-btn subtle sm" onClick={clearFilters}>
                  清除筛选
                </button>
              )}
            </div>
          ) : !isMobile ? (
            <div className="r42-table-wrap">
              <table className="r42-table" data-testid="open-orders-table">
                <thead>
                  <tr>
                    <th>合约与委托角色</th>
                    <th>方向与限制</th>
                    <th className="right">委托价 / 触发价</th>
                    <th className="right">已成 / 总量</th>
                    <th>状态</th>
                    <th className="right">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredOpenOrders.map((ord) => {
                    const canSimFill =
                      ord.category === 'NORMAL' && ord.reduce_only && ord.lifecycle_state !== 'UNKNOWN';
                    return (
                      <tr
                        key={ord.order_id}
                        onClick={() => onSelectDetail({ kind: 'order', orderId: ord.order_id })}
                        data-testid={`open-order-row-${ord.order_id}`}
                      >
                        <td>
                          <div className="r42-sym-cell">
                            <AssetIcon symbol={ord.symbol} size={26} />
                            <div>
                              <div className="r42-sym-line">
                                <strong>{baseAsset(ord.symbol)} 永续</strong>
                                {ord.protection_role === 'SL' && <span className="r42-pill short">保护止损</span>}
                                {ord.protection_role === 'TP' && (
                                  <span className="r42-pill long">
                                    止盈 TP{ord.target_index ?? 1}
                                    {ord.alloc_pct ? ` (${ord.alloc_pct}%)` : ''}
                                  </span>
                                )}
                                {!ord.protection_role && (
                                  <span className="r42-sub-tag">
                                    {ord.category === 'ALGO' ? '条件单' : '普通限价'}
                                  </span>
                                )}
                              </div>
                              <div className="r42-row-sub">{orderTypeText(ord)}</div>
                            </div>
                          </div>
                        </td>
                        <td>
                          <div className="r42-sym-line">
                            <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                              {orderSideText(ord.side)}
                            </span>
                            {ord.reduce_only && <span className="r42-sub-tag">仅减仓</span>}
                          </div>
                        </td>
                        <td className="right r42-num">
                          <div className="r42-cell-strong">
                            {ord.price ? formatPrice(ord.price, hide) : '市价触发'}
                          </div>
                          <div className="r42-row-sub">
                            {ord.stop_price ? `触发 ${formatPrice(ord.stop_price, hide)}` : '限价挂单'}
                          </div>
                        </td>
                        <td className="right r42-num">
                          <div className="r42-cell-strong">
                            {hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}
                          </div>
                          <div className="r42-row-sub">
                            {Number(ord.filled_qty) > 0 ? '已部分成交' : '尚未成交'}
                          </div>
                        </td>
                        <td>
                          <span
                            className={`r42-pill ${
                              ord.lifecycle_state === 'UNKNOWN'
                                ? 'warn'
                                : ord.status === 'PARTIALLY_FILLED'
                                ? 'accent'
                                : 'muted'
                            }`}
                          >
                            {orderStatusText(ord.status, ord.filled_qty, ord.lifecycle_state)}
                          </span>
                        </td>
                        <td className="right" onClick={(e) => e.stopPropagation()}>
                          <div className="r42-row-actions">
                            {canSimFill && (
                              <button
                                type="button"
                                className="r42-btn subtle sm"
                                onClick={() => onSimulateFill(ord.order_id, 1)}
                                data-testid={`btn-fill-${ord.order_id}`}
                              >
                                模拟成交
                              </button>
                            )}
                            <button
                              type="button"
                              className="r42-btn subtle sm"
                              onClick={() => onManage({ action: 'AMEND_ORDER', orderId: ord.order_id })}
                              data-testid={`btn-amend-${ord.order_id}`}
                            >
                              改单
                            </button>
                            <button
                              type="button"
                              className="r42-btn danger-soft sm"
                              onClick={() => onManage({ action: 'CANCEL_ORDER', orderId: ord.order_id })}
                              data-testid={`btn-cancel-${ord.order_id}`}
                            >
                              撤单
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="r42-m-cards">
              {filteredOpenOrders.map((ord) => (
                <article
                  key={ord.order_id}
                  className="r42-pos-card"
                  onClick={() => onSelectDetail({ kind: 'order', orderId: ord.order_id })}
                  data-testid={`m-open-order-${ord.order_id}`}
                >
                  <div className="r42-pos-card-top">
                    <div className="r42-sym-line">
                      <AssetIcon symbol={ord.symbol} size={22} />
                      <strong>{baseAsset(ord.symbol)}</strong>
                      <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                        {orderSideText(ord.side)}
                      </span>
                      {ord.protection_role === 'SL' && <span className="r42-pill short">止损</span>}
                      {ord.protection_role === 'TP' && <span className="r42-pill long">TP{ord.target_index ?? 1}</span>}
                    </div>
                    <span className="r42-pill muted">
                      {orderStatusText(ord.status, ord.filled_qty, ord.lifecycle_state)}
                    </span>
                  </div>
                  <div className="r42-pos-card-metrics r42-num">
                    <div>
                      <span>委托/触发价</span>
                      <strong>{formatPrice(ord.price ?? ord.stop_price, hide)}</strong>
                    </div>
                    <div>
                      <span>已成 / 总量</span>
                      <strong>{hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}</strong>
                    </div>
                    <div className="right">
                      <span>类型</span>
                      <strong>{orderTypeText(ord)}</strong>
                    </div>
                  </div>
                  <div className="r42-pos-card-btns cols-2" onClick={(e) => e.stopPropagation()}>
                    <button
                      type="button"
                      className="r42-btn subtle sm"
                      onClick={() => onManage({ action: 'AMEND_ORDER', orderId: ord.order_id })}
                    >
                      改单
                    </button>
                    <button
                      type="button"
                      className="r42-btn danger-soft sm"
                      onClick={() => onManage({ action: 'CANCEL_ORDER', orderId: ord.order_id })}
                    >
                      撤单
                    </button>
                  </div>
                </article>
              ))}
            </div>
          ))}

        {/* TAB 3: ORDER HISTORY */}
        {ledgerTab === 'order_history' &&
          (filteredOrderHistory.length === 0 ? (
            <div className="r42-empty">
              <p>没有符合条件的历史委托</p>
              <button type="button" className="r42-btn subtle sm" onClick={clearFilters}>
                清除筛选
              </button>
            </div>
          ) : !isMobile ? (
            <div className="r42-table-wrap">
              <table className="r42-table" data-testid="order-history-table">
                <thead>
                  <tr>
                    <th>合约与类型</th>
                    <th>方向</th>
                    <th className="right">成交均价 / 委托价</th>
                    <th className="right">已成 / 总量</th>
                    <th>状态</th>
                    <th className="right">已实现盈亏</th>
                    <th className="right">更新时间</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredOrderHistory.map((ord) => (
                    <tr
                      key={ord.order_id}
                      onClick={() => onSelectDetail({ kind: 'order', orderId: ord.order_id })}
                      data-testid={`history-order-row-${ord.order_id}`}
                    >
                      <td>
                        <div className="r42-sym-cell">
                          <AssetIcon symbol={ord.symbol} size={26} />
                          <div>
                            <div className="r42-sym-line">
                              <strong>{baseAsset(ord.symbol)} 永续</strong>
                              {ord.is_round_trip && <span className="r42-pill accent">完整闭环</span>}
                            </div>
                            <div className="r42-row-sub">{orderTypeText(ord)}</div>
                          </div>
                        </div>
                      </td>
                      <td>
                        <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                          {orderSideText(ord.side)}
                        </span>
                      </td>
                      <td className="right r42-num">
                        <div className="r42-cell-strong">
                          {ord.avg_fill_price ? formatPrice(ord.avg_fill_price, hide) : '未成交'}
                        </div>
                        <div className="r42-row-sub">
                          委托 {formatPrice(ord.price ?? ord.stop_price, hide)}
                        </div>
                      </td>
                      <td className="right r42-num">{hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}</td>
                      <td>
                        <span
                          className={`r42-pill ${
                            ord.status === 'FILLED' ? 'long' : ord.status === 'REJECTED' ? 'short' : 'muted'
                          }`}
                        >
                          {orderStatusText(ord.status, ord.filled_qty)}
                        </span>
                      </td>
                      <td className="right r42-num">
                        {ord.realized_pnl_usdt ? (
                          <strong className={hide ? '' : signedTone(ord.realized_pnl_usdt)}>
                            {formatMoney(ord.realized_pnl_usdt, { hide, currency, signed: true })}
                          </strong>
                        ) : (
                          <span className="r42-muted-xs">—</span>
                        )}
                      </td>
                      <td className="right r42-num r42-row-sub">{formatShortStamp(ord.updated_at_ms)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="r42-m-cards">
              {filteredOrderHistory.map((ord) => (
                <article
                  key={ord.order_id}
                  className="r42-pos-card"
                  onClick={() => onSelectDetail({ kind: 'order', orderId: ord.order_id })}
                >
                  <div className="r42-pos-card-top">
                    <div className="r42-sym-line">
                      <AssetIcon symbol={ord.symbol} size={22} />
                      <strong>{baseAsset(ord.symbol)}</strong>
                      <span className={`r42-pill ${ord.side === 'BUY' ? 'long' : 'short'}`}>
                        {orderSideText(ord.side)}
                      </span>
                      {ord.is_round_trip && <span className="r42-pill accent">闭环</span>}
                    </div>
                    <span className="r42-pill muted">{orderStatusText(ord.status, ord.filled_qty)}</span>
                  </div>
                  <div className="r42-pos-card-metrics r42-num">
                    <div>
                      <span>成交均价</span>
                      <strong>{ord.avg_fill_price ? formatPrice(ord.avg_fill_price, hide) : '未成交'}</strong>
                    </div>
                    <div>
                      <span>已成 / 总量</span>
                      <strong>{hide ? '••••' : `${ord.filled_qty} / ${ord.qty}`}</strong>
                    </div>
                    <div className="right">
                      <span>已实现盈亏</span>
                      <strong className={ord.realized_pnl_usdt && !hide ? signedTone(ord.realized_pnl_usdt) : ''}>
                        {ord.realized_pnl_usdt
                          ? formatMoney(ord.realized_pnl_usdt, { hide, currency, signed: true })
                          : '—'}
                      </strong>
                    </div>
                  </div>
                </article>
              ))}
            </div>
          ))}

        {/* TAB 4: FILLS */}
        {ledgerTab === 'fills' &&
          (filteredFills.length === 0 ? (
            <div className="r42-empty">
              <p>没有匹配的成交记录</p>
              <button type="button" className="r42-btn subtle sm" onClick={clearFilters}>
                清除筛选
              </button>
            </div>
          ) : !isMobile ? (
            <div className="r42-table-wrap">
              <table className="r42-table" data-testid="fills-table">
                <thead>
                  <tr>
                    <th>合约与方向</th>
                    <th>角色</th>
                    <th className="right">成交价</th>
                    <th className="right">数量</th>
                    <th className="right">成交额</th>
                    <th className="right">手续费</th>
                    <th className="right">已实现盈亏</th>
                    <th className="right">成交时间</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredFills.map((f) => (
                    <tr
                      key={f.fill_id}
                      onClick={() => onSelectDetail({ kind: 'fill', fill: f })}
                      data-testid={`fill-row-${f.fill_id}`}
                    >
                      <td>
                        <div className="r42-sym-cell">
                          <AssetIcon symbol={f.symbol} size={24} />
                          <div className="r42-sym-line">
                            <strong>{baseAsset(f.symbol)} 永续</strong>
                            <span className={`r42-pill ${f.side === 'BUY' ? 'long' : 'short'}`}>
                              {orderSideText(f.side)}
                            </span>
                          </div>
                        </div>
                      </td>
                      <td>
                        <span className="r42-sub-tag">{f.role === 'MAKER' ? '挂单' : '市价'}</span>
                      </td>
                      <td className="right r42-num">{formatPrice(f.price, hide)}</td>
                      <td className="right r42-num">{hide ? '••••' : f.qty}</td>
                      <td className="right r42-num">{formatMoney(f.notional_usdt, { hide, currency })}</td>
                      <td className="right r42-num negative">
                        {formatMoney(f.fee_usdt, { hide, currency, signed: true })}
                      </td>
                      <td className="right r42-num">
                        {f.realized_pnl_usdt ? (
                          <strong className={hide ? '' : signedTone(f.realized_pnl_usdt)}>
                            {formatMoney(f.realized_pnl_usdt, { hide, currency, signed: true })}
                          </strong>
                        ) : (
                          <span className="r42-muted-xs">开仓</span>
                        )}
                      </td>
                      <td className="right r42-num r42-row-sub">{formatShortStamp(f.timestamp_ms)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="r42-m-cards">
              {filteredFills.map((f) => (
                <article
                  key={f.fill_id}
                  className="r42-pos-card"
                  onClick={() => onSelectDetail({ kind: 'fill', fill: f })}
                >
                  <div className="r42-pos-card-top">
                    <div className="r42-sym-line">
                      <AssetIcon symbol={f.symbol} size={22} />
                      <strong>{baseAsset(f.symbol)}</strong>
                      <span className={`r42-pill ${f.side === 'BUY' ? 'long' : 'short'}`}>
                        {orderSideText(f.side)}
                      </span>
                      <span className="r42-sub-tag">{f.role === 'MAKER' ? '挂单' : '市价'}</span>
                    </div>
                    <span className="r42-row-sub r42-num">{formatShortStamp(f.timestamp_ms)}</span>
                  </div>
                  <div className="r42-pos-card-metrics r42-num">
                    <div>
                      <span>成交价</span>
                      <strong>{formatPrice(f.price, hide)}</strong>
                    </div>
                    <div>
                      <span>数量</span>
                      <strong>{hide ? '••••' : f.qty}</strong>
                    </div>
                    <div className="right">
                      <span>已实现盈亏</span>
                      <strong className={f.realized_pnl_usdt && !hide ? signedTone(f.realized_pnl_usdt) : ''}>
                        {f.realized_pnl_usdt
                          ? formatMoney(f.realized_pnl_usdt, { hide, currency, signed: true })
                          : '开仓'}
                      </strong>
                    </div>
                  </div>
                </article>
              ))}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}

// Sparse service records must never enter the simulation engine or its history charts.
export function LiveAccountView({data, hide, layout, mobile}: {
  data:LiveData; hide:boolean; layout:PositionLayoutMode; mobile:boolean;
}) {
  const {account,positions,orders,fills,risk} = data;
  const amount = (v:string) => hide ? '••••' : v === '—' ? '暂无数据' : v;
  const asset = (s:string) => safeSymbol(s) ? s : s === '—' ? '合约待同步' : '观察外';
  const daily = decimal(obj(risk.daily_loss_utilization).used_pct);
  return <>
    <section className={mobile?'r42-m-hero':'r42-masthead'}>
      <div className="r42-masthead-left">
        <div className="r42-label">账户总权益 (USDT) · {label(account.freshness_status)}</div>
        <div className={mobile?'r42-m-equity r42-num':'r42-equity-row r42-num'}>
          <span className={mobile?'':'r42-equity-whole'}>{amount(account.total_equity_usdt)}</span>
        </div>
      </div>
      <div className="r42-ledger-kv r42-num">
        <div><span>可用保证金</span><strong>{amount(account.available_margin_usdt)}</strong></div>
        <div><span>总敞口</span><strong>{amount(account.gross_exposure_usdt)}</strong></div>
        <div><span>今日已实现盈亏</span><strong>{amount(account.today_realized_pnl_usdt)}</strong></div>
        <div><span>当日亏损额度使用率（UTC）</span><strong>{daily==='—'?'暂无数据':daily+'%'}</strong></div>
        <div><span>账户状态</span><strong>{label(risk.account_state)}</strong></div>
      </div>
    </section>
    <section className="r42-surface r42-diag-card">
      <h3>当前持仓</h3>
      {!positions.length ? <p>暂无数据</p> : layout === 'table' ?
        <div className="r42-table-wrap"><table className="r42-table">
          <thead><tr>{['合约','方向','数量','入场价','标记价','浮盈亏','止损保护'].map(t=><th key={t}>{t}</th>)}</tr></thead>
          <tbody>{positions.map((p,i)=><tr key={i}><td>{asset(p.symbol)}</td><td>{label(p.side)}</td>
            <td>{amount(p.qty)}</td><td>{p.entry_price}</td><td>{p.mark_price}</td><td>{amount(p.unrealized_pnl_usdt)}</td>
            <td>{label(p.protection_status)}</td></tr>)}</tbody>
        </table></div> :
        <div className="r42-pos-grid">{positions.map((p,i)=><article key={i} className={`r42-pos-card ${p.protection_status !== 'EXCHANGE_PROTECTED' ? 'is-unprotected' : ''}`}>
          <div className="r42-pos-card-top"><strong>{asset(p.symbol)} · {label(p.side)}</strong><span>{label(p.protection_status)}</span></div>
          <div className="r42-ledger-kv compact r42-num">
            {Object.entries({'数量':amount(p.qty),'入场价':p.entry_price,'标记价':p.mark_price,'止损价':p.sl_price,
              '浮盈亏':amount(p.unrealized_pnl_usdt)}).map(([k,v])=><div key={k}><span>{k}</span><strong>{v}</strong></div>)}
          </div>
        </article>)}</div>}
    </section>
    <section className="r42-surface r42-diag-card">
      <h3>当前委托</h3>
      {!orders.length && <p>暂无数据</p>}
      {orders.map((o,i)=><p key={i}>{asset(o.symbol)} · {label(o.side)} · {label(o.state)} · {amount(o.qty)} × {o.price}</p>)}
      <h3>历史成交</h3>
      {!fills.length && <p>尚未接入历史流水</p>}
      {fills.map((f,i)=><p key={i}>{asset(f.symbol)} · {label(f.side)} · {amount(f.qty)} × {f.price} · 手续费 {amount(f.fee_usdt)}</p>)}
    </section>
    <PortfolioManifestCard portfolio={data.portfolio_v2} hide={hide} />
  </>;
}
