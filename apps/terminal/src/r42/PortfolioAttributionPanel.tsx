import type { LiveData } from '../adapters/apiAdapter';
import { label } from './labels';

const SLEEVE_ORDER = [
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

function stopStatusMeta(status?: string): { text: string; tone: 'positive' | 'warn' | 'negative' | 'muted' } {
  if (status === 'EXCHANGE_PROTECTED' || status === 'PROTECTED' || status === 'ARMED' || status === 'OK') {
    return { text: '已保护', tone: 'positive' };
  }
  if (status === 'PARTIAL_PROTECTED' || status === 'PARTIAL_PROTECTION' || status === 'DEGRADED') {
    return { text: '部分保护', tone: 'warn' };
  }
  if (status === 'UNPROTECTED' || status === 'MISSING' || status === 'DISARMED') {
    return { text: '未保护', tone: 'negative' };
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
  const weights = portfolio?.sleeve_weights;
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
        <h3>多袖套组合与风控</h3>
        <span className="r42-sub-tag">
          {portfolio?.strategy_version ? `版本 ${portfolio.strategy_version}` : '待同步'}
        </span>
      </div>

      <div className="r42-v4-sleeves" aria-label="目标权重">
        {SLEEVE_ORDER.map(({ key, name }) => {
          const raw = weights?.[key] ?? '—';
          const num = parseNum(raw);
          const pctWidth = num !== null ? Math.min(100, Math.max(0, Math.abs(num) * 100)) : 0;
          const display = hide ? '••••' : num !== null ? `${(num * 100).toFixed(1)}%` : '暂无数据';
          return (
            <div key={key} className="r42-v4-sleeve-row" data-testid={`v4-sleeve-${name.toLowerCase()}`}>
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

export function LiveVsShadowAttributionCard({
  attribution,
  hide,
}: {
  attribution: LiveData['live_vs_shadow'];
  hide: boolean;
}) {
  const rows: { key: string; name: string; value?: string; suffix?: string }[] = [
    { key: 'signal-parity', name: '信号一致性', value: attribution?.signal_parity, suffix: '%' },
    { key: 'lot-gap', name: '最小名义与手数差', value: attribution?.min_notional_lot_gap, suffix: ' USDT' },
    { key: 'slip-fee', name: '滑点与手续费差', value: attribution?.slippage_and_fee_diff, suffix: ' USDT' },
    { key: 'fund-restart', name: '资金费与重启差', value: attribution?.funding_and_restart_diff, suffix: ' USDT' },
  ];

  return (
    <section className="r42-surface r42-diag-card" data-testid="v4-live-shadow-panel">
      <div className="r42-section-head">
        <h3>实盘 $500 vs 影子 $5,000 四维归因</h3>
        <span className="r42-muted-xs r42-num">
          {attribution?.as_of_date ?? '按日待同步'}
        </span>
      </div>

      <div className="r42-ledger-kv compact r42-num">
        <div>
          <span>实盘基准净值</span>
          <strong>{formatMasked(attribution?.live_equity_usdt, hide, ' USDT')}</strong>
        </div>
        <div>
          <span>影子基准净值</span>
          <strong>{formatMasked(attribution?.shadow_equity_usdt, hide, ' USDT')}</strong>
        </div>
      </div>

      <div className="r42-ledger-kv r42-num" style={{ marginTop: 10 }}>
        {rows.map((r) => (
          <div key={r.key} data-testid={`v4-attr-${r.key}`}>
            <span>{r.name}</span>
            <strong>{formatMasked(r.value, hide, r.suffix)}</strong>
          </div>
        ))}
      </div>
    </section>
  );
}
