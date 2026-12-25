import type { LiveData } from '../adapters/apiAdapter';
import { label } from './labels';

const SYMBOL_ORDER = [
  { key: 'BTCUSDT', name: 'BTC' },
  { key: 'ETHUSDT', name: 'ETH' },
  { key: 'SOLUSDT', name: 'SOL' },
] as const;

const DEFAULT_MAX_LEVERAGE = 1.85;

function parseNum(raw?: string): number | null {
  if (!raw || raw === '—') return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

function formatTier(raw?: string): string {
  if (!raw) return '待定';
  const n = Number(raw);
  if (!Number.isFinite(n)) return `$${raw}`;
  return `$${n.toLocaleString('en-US', { maximumFractionDigits: 2 })}`;
}

function stopStatusMeta(status?: string): { text: string; tone: 'positive' | 'warn' | 'negative' | 'muted' } {
  // ONLY CONFIRMED_PROTECTED covering open positions may display "已保护".
  if (status === 'CONFIRMED_PROTECTED') {
    return { text: '已保护', tone: 'positive' };
  }
  if (status === 'CONFIGURED_FLAT') {
    return { text: '空仓已配置', tone: 'muted' };
  }
  if (status === 'SIMULATED_PROTECTED') {
    return { text: '模拟保护', tone: 'muted' };
  }
  if (status === 'PENDING_PROTECTION') {
    return { text: '保护待确认', tone: 'warn' };
  }
  if (status === 'UNPROTECTED_FAULT') {
    return { text: '未保护故障', tone: 'negative' };
  }
  if (status === 'PARTIAL_PROTECTED' || status === 'PARTIAL_PROTECTION' || status === 'DEGRADED') {
    return { text: '部分保护', tone: 'warn' };
  }
  if (status === 'UNPROTECTED' || status === 'MISSING' || status === 'DISARMED') {
    return { text: '未保护', tone: 'negative' };
  }
  if (status === 'ARMED') {
    return { text: '已配置未核验', tone: 'muted' };
  }
  if (status === 'EXCHANGE_PROTECTED' || status === 'PROTECTED') {
    return { text: '待核验覆盖', tone: 'muted' };
  }
  return { text: status ? label(status, '待核验') : '待核验', tone: 'muted' };
}

function formatMasked(val: string | undefined, hide: boolean, suffix = ''): string {
  if (hide) return '••••';
  if (!val || val === '—') return '暂无数据';
  return suffix ? `${val}${suffix}` : val;
}

export function PortfolioManifestCard({
  portfolio,
  hide,
}: {
  portfolio: LiveData['portfolio_v2'];
  hide: boolean;
}) {
  const weights = portfolio?.symbol_weights;
  const grossNum = parseNum(portfolio?.gross_leverage);
  const maxNum = parseNum(portfolio?.max_gross_leverage) ?? DEFAULT_MAX_LEVERAGE;
  const maxLabel = portfolio?.max_gross_leverage && portfolio.max_gross_leverage !== '—'
    ? portfolio.max_gross_leverage
    : '1.85';
  const ratioPct = grossNum !== null && maxNum > 0 ? Math.min(100, Math.max(0, (grossNum / maxNum) * 100)) : 0;
  const overCap = grossNum !== null && grossNum > maxNum;
  const stopMeta = stopStatusMeta(portfolio?.catastrophe_stop_status);

  return (
    <section className="r42-surface r42-diag-card" data-testid="v4-portfolio-panel">
      <div className="r42-section-head">
        <h3>组合标的权重与风控</h3>
        <span className="r42-sub-tag">
          {portfolio?.strategy_version ? `版本 ${portfolio.strategy_version}` : '待同步'}
        </span>
      </div>

      <div className="r42-v4-sleeves" aria-label="标的权重">
        {SYMBOL_ORDER.map(({ key, name }) => {
          const raw = weights?.[key] ?? '—';
          const num = parseNum(raw);
          const pctWidth = num !== null ? Math.min(100, Math.max(0, Math.abs(num) * 100)) : 0;
          const display = hide ? '••••' : num !== null ? `${(num * 100).toFixed(1)}%` : '暂无数据';
          return (
            <div key={key} className="r42-v4-sleeve-row" data-testid={`v4-symbol-${name.toLowerCase()}`}>
              <div className="r42-v4-sleeve-head">
                <span className="r42-label">{name} 目标权重</span>
                <strong className="r42-num">{display}</strong>
              </div>
              <div className="r42-v4-meter" aria-hidden="true">
                <span className="r42-v4-meter-fill accent" style={{ width: `${hide ? 0 : pctWidth}%` }} />
              </div>
            </div>
          );
        })}
      </div>

      <div className="r42-v4-leverage" data-testid="v4-leverage-meter">
        <div className="r42-v4-sleeve-head">
          <span className="r42-label">总杠杆（上限 {maxLabel}x）</span>
          <strong className={`r42-num ${overCap ? 'negative' : grossNum !== null ? 'positive' : ''}`}>
            {hide ? '••' : grossNum !== null ? `${portfolio?.gross_leverage}x / ${maxLabel}x` : '暂无数据'}
          </strong>
        </div>
        <div className="r42-v4-meter" role="meter" aria-label="总杠杆使用率" aria-valuemin={0} aria-valuemax={maxNum} aria-valuenow={grossNum ?? 0}>
          <span
            className={`r42-v4-meter-fill ${overCap ? 'loss' : 'profit'}`}
            style={{ width: `${hide ? 0 : ratioPct}%` }}
          />
        </div>
      </div>

      <div className="r42-ledger-kv compact r42-num">
        <div>
          <span>灾难算法止损</span>
          <strong
            className={
              stopMeta.tone === 'positive'
                ? 'positive'
                : stopMeta.tone === 'warn'
                  ? 'r42-warn-text'
                  : stopMeta.tone === 'negative'
                    ? 'negative'
                    : ''
            }
            data-testid="v4-catastrophe-stop-status"
          >
            {stopMeta.text}
          </strong>
        </div>
        <div>
          <span>组合策略标识</span>
          <strong>{portfolio?.strategy_id ? label(portfolio.strategy_id, '活跃组合') : '待同步'}</strong>
        </div>
      </div>
    </section>
  );
}

function formatSignalParity(attribution: LiveData['live_vs_shadow'], hide: boolean): string {
  if (hide) return '••••';
  if (!attribution) return '暂无数据';
  const hasCoverage =
    typeof attribution.overlap_decisions === 'number' &&
    typeof attribution.total_decisions === 'number';
  const coverageSuffix = hasCoverage
    ? ` (${attribution.overlap_decisions}/${attribution.total_decisions})`
    : '';
  if (attribution.parity_status === 'NO_OVERLAP' || attribution.overlap_decisions === 0) {
    return `无重叠决策${coverageSuffix}`;
  }
  if (attribution.signal_parity && attribution.signal_parity !== '—') {
    return `${attribution.signal_parity}%${coverageSuffix}`;
  }
  return '暂无数据';
}

export function LiveVsShadowAttributionCard({
  attribution,
  hide,
}: {
  attribution: LiveData['live_vs_shadow'];
  hide: boolean;
}) {
  const source = attribution?.comparison_source ?? attribution?.live_source;
  const isShadowProxy = source === 'SHADOW_500_PROXY';
  const isLiveExecution = source === 'LIVE_EXECUTION' || source === 'EXECUTION_WORKER';
  const liveTierLabel = formatTier(attribution?.live_tier_usdt);
  const refTierLabel = formatTier(attribution?.reference_tier_usdt);

  const heading = isShadowProxy
    ? `影子 ${liveTierLabel} 代理 vs 影子 ${refTierLabel} 归因`
    : isLiveExecution
      ? `实盘 ${liveTierLabel} vs 影子 ${refTierLabel} 归因`
      : '账户 vs 影子基准归因';
  const primaryEquityLabel = isShadowProxy
    ? `影子 ${liveTierLabel} 代理净值`
    : isLiveExecution
      ? `实盘 ${liveTierLabel} 净值`
      : '待比较账户净值';
  const refEquityLabel = isLiveExecution || isShadowProxy
    ? `影子 ${refTierLabel} 基准净值`
    : '影子基准净值';
  const sourceLabel = isShadowProxy
    ? '影子代理'
    : isLiveExecution
      ? '实盘执行'
      : '来源待同步';

  const rows: { key: string; name: string; display: string }[] = [
    { key: 'signal-parity', name: '信号一致性', display: formatSignalParity(attribution, hide) },
    { key: 'lot-gap', name: '最小名义与手数差', display: formatMasked(attribution?.min_notional_lot_gap, hide, ' USDT') },
    { key: 'slip-fee', name: '滑点与手续费差', display: formatMasked(attribution?.slippage_and_fee_diff, hide, ' USDT') },
    { key: 'fund-restart', name: '资金费与重启差', display: formatMasked(attribution?.funding_and_restart_diff, hide, ' USDT') },
    { key: 'unattributed', name: '未归因残差', display: formatMasked(attribution?.unattributed_bps, hide, ' bps') },
  ];

  return (
    <section className="r42-surface r42-diag-card" data-testid="v4-live-shadow-panel">
      <div className="r42-section-head">
        <h3>{heading}</h3>
        <span className="r42-muted-xs r42-num" data-testid="v4-attr-comparison-source">
          {sourceLabel} · {attribution?.as_of_date ?? '按日待同步'}
        </span>
      </div>

      <div className="r42-ledger-kv compact r42-num">
        <div>
          <span>{primaryEquityLabel}</span>
          <strong>{formatMasked(attribution?.live_equity_usdt, hide, ' USDT')}</strong>
        </div>
        <div>
          <span>{refEquityLabel}</span>
          <strong>{formatMasked(attribution?.shadow_equity_usdt, hide, ' USDT')}</strong>
        </div>
      </div>

      <div className="r42-ledger-kv r42-num" style={{ marginTop: 10 }}>
        {rows.map((r) => (
          <div key={r.key} data-testid={`v4-attr-${r.key}`}>
            <span>{r.name}</span>
            <strong>{r.display}</strong>
          </div>
        ))}
      </div>
    </section>
  );
}
