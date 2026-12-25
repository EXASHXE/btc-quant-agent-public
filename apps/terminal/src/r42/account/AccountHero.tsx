import { PORTFOLIO_CURVES } from '../../data/fixtures';
import type { DisplayCurrency, PeriodKey } from '../../types/terminal';
import { formatMoney, formatPct, signedTone } from '../../utils/format';
import { PortfolioChart } from '../Charts';
import { baseAsset, splitEquityParts, type ResolvedTheme } from '../helpers';
import { IconAlert, IconChevronDown, IconShield } from '../Icons';
import type { DerivedAccount, DerivedPosition, SimOrderRecord } from '../simEngine';
import { RealizedCalendar } from './RealizedCalendar';
import { CURVES, getCurveNote, PERIODS, type AccountCurveMetric, type R42ActionTarget } from './types';

function ChartContextStrip({
  account,
  curveMetric,
  period,
  hide,
  currency,
}: {
  account: DerivedAccount;
  curveMetric: AccountCurveMetric;
  period: PeriodKey;
  hide: boolean;
  currency: DisplayCurrency;
}) {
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
}

export interface AccountHeroProps {
  account: DerivedAccount;
  positions: DerivedPosition[];
  openOrders: SimOrderRecord[];
  theme: ResolvedTheme;
  hide: boolean;
  currency: DisplayCurrency;
  period: PeriodKey;
  curveMetric: AccountCurveMetric;
  activeCurveData: typeof PORTFOLIO_CURVES['30D']['equity'];
  hoverInfo: { time: string; value: string; sub?: string } | null;
  mobileChartOpen: boolean;
  onChangePeriod: (period: PeriodKey) => void;
  onChangeCurveMetric: (metric: AccountCurveMetric) => void;
  onHover: (info: { time: string; value: string; sub?: string } | null) => void;
  onToggleMobileChart: () => void;
  onManage: (target: R42ActionTarget) => void;
}

export function DesktopAccountHero({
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
  onChangePeriod,
  onChangeCurveMetric,
  onHover,
  onManage,
}: AccountHeroProps) {
  const eqParts = splitEquityParts(account.total_equity_usdt, hide, currency);
  const firstUnprotected = account.unprotected_positions[0];
  const curveNote = getCurveNote(curveMetric, period);

  return (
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

      <section
        className={'r42-perf-grid ' + (curveMetric === 'daily_realized' ? 'calendar-mode' : '')}
        aria-label="收益表现与止损风险预算"
      >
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
                    onChangeCurveMetric(c.id);
                    onHover(null);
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
                      onChangePeriod(p.id);
                      onHover(null);
                    }}
                    data-testid={`period-btn-${p.id}`}
                  >
                    {p.label}
                  </button>
                ))}
              </div>
            )}
          </div>

          <ChartContextStrip
            account={account}
            curveMetric={curveMetric}
            period={period}
            hide={hide}
            currency={currency}
          />

          {curveMetric === 'daily_realized' ? (
            <RealizedCalendar hide={hide} currency={currency} />
          ) : (
            <PortfolioChart
              data={activeCurveData}
              metric={curveMetric}
              theme={theme}
              hide={hide}
              currency={currency}
              height={curveMetric === 'drawdown' || curveMetric === 'fee_funding' ? 216 : 252}
              onHover={onHover}
            />
          )}

          {curveMetric !== 'daily_realized' && (
            <div className="r42-chart-foot">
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
            </div>
          )}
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
  );
}

export function MobileAccountHero({
  account,
  theme,
  hide,
  currency,
  period,
  curveMetric,
  activeCurveData,
  mobileChartOpen,
  onChangePeriod,
  onChangeCurveMetric,
  onToggleMobileChart,
  onManage,
}: AccountHeroProps) {
  const eqParts = splitEquityParts(account.total_equity_usdt, hide, currency);
  const firstUnprotected = account.unprotected_positions[0];
  const curveNote = getCurveNote(curveMetric, period);

  return (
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
          onClick={onToggleMobileChart}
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
                  onClick={() => onChangeCurveMetric(c.id)}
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
                    onClick={() => onChangePeriod(p.id)}
                    data-testid={`period-btn-${p.id}`}
                  >
                    {p.label}
                  </button>
                ))}
              </div>
            )}
            <ChartContextStrip
              account={account}
              curveMetric={curveMetric}
              period={period}
              hide={hide}
              currency={currency}
            />
            {curveMetric === 'daily_realized' ? (
              <RealizedCalendar hide={hide} currency={currency} />
            ) : (
              <PortfolioChart
                data={activeCurveData}
                metric={curveMetric}
                theme={theme}
                hide={hide}
                currency={currency}
                height={164}
              />
            )}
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
  );
}
