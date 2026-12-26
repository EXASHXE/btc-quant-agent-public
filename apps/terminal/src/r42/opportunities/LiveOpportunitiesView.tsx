import { useEffect, useRef, useState } from 'react';
import { decimal, list, type PreviewInput, type Snapshot } from '../../contracts';
import type { UniverseSymbol } from '../../types/terminal';
import { label } from '../labels';
import type { Service } from '../session';

const ruleNames = {
  tick_size: '价格步长',
  step_size: '数量步长',
  min_qty: '最小数量',
  max_qty: '最大数量',
  min_notional: '最小名义金额',
  min_price: '最低价',
  max_price: '最高价',
  taker_fee_rate: '市价费率',
  maker_fee_rate: '挂单费率',
};
type LiveOpportunity = Service['data']['opportunities'][number];

function PreviewForm({ opp, service, hide }: { opp: LiveOpportunity; service: Service; hide: boolean }) {
  const [rules, setRules] = useState(
    () =>
      Object.fromEntries(
        Object.keys(ruleNames).map((k) => [k, decimal(opp.rules[k]) === '—' ? '' : decimal(opp.rules[k])])
      ) as PreviewInput['rules']
  );
  const [qty, setQty] = useState('');
  const [leverage, setLeverage] = useState('');
  const [result, setResult] = useState<Snapshot>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const order = opp.hint.profile === 'POST_ONLY_TTL' ? 'POST_ONLY_TTL' : opp.hint.profile === 'TAKER' ? 'MARKET' : 'LIMIT';
  const expired = () => opp.expiry_ms !== undefined && opp.expiry_ms <= Date.now();
  const ready =
    service.connected &&
    !expired() &&
    opp.freshness_status === 'AVAILABLE' &&
    opp.market_status === 'ELIGIBLE' &&
    opp.direction &&
    opp.revision &&
    [qty, leverage, opp.entry, opp.hard_stop, ...Object.values(rules), ...opp.targets.flatMap((t) => [t.price, t.fraction])].every(
      (v) => decimal(v) !== '—'
    );
  async function preview() {
    if (!ready || !service.client || !opp.revision || busy || expired()) return;
    setBusy(true);
    setResult(undefined);
    setError(false);
    const input: PreviewInput = {
      intent_id: 'preview-' + opp.episode_id.slice(0, 100),
      revision: opp.revision,
      symbol: opp.symbol,
      side: opp.direction === 'LONG' ? 'BUY' : 'SELL',
      order_type: order,
      quantity: qty,
      leverage,
      limit_price: order === 'MARKET' ? null : opp.entry,
      reference_price: order === 'MARKET' ? opp.entry : null,
      sl_price: opp.hard_stop,
      tp_targets: opp.targets.map(({ price, fraction }) => ({ price, fraction })),
      risk_pct: null,
      rules,
      use_account: false,
      maintenance_margin_rate: null,
      exit_policy: {
        policy_kind: typeof opp.policy === 'string' ? opp.policy : opp.targets.length ? 'FIXED_TP_SL' : 'DYNAMIC_STOP_ONLY',
        has_fixed_tp: !!opp.targets.length,
        hard_stop_required: true,
      },
      ...(opp.strategy_id !== '—' && { strategy_id: opp.strategy_id }),
      ...(order === 'POST_ONLY_TTL' && {
        ttl_ms: typeof opp.hint.ttl_ms === 'number' ? opp.hint.ttl_ms : undefined,
        fallback_to_taker: opp.hint.fallback_to_taker === true,
      }),
    };
    try {
      setResult(await service.client.preview(input));
    } catch {
      setError(true);
    } finally {
      setBusy(false);
    }
  }
  return (
    <form
      className="r42-stack"
      onChange={() => setResult(undefined)}
      onSubmit={(e) => {
        e.preventDefault();
        void preview();
      }}
    >
      <p>仅预览 · {label(opp.hint.profile, '限价')} · {opp.targets.length ? '固定止盈' : '动态出场'}，不会提交订单</p>
      <label>
        数量
        <input className="r42-input" inputMode="decimal" disabled={busy} value={qty} onChange={(e) => setQty(e.target.value)} />
      </label>
      <label>
        杠杆倍数
        <input
          className="r42-input"
          inputMode="decimal"
          disabled={busy}
          value={leverage}
          onChange={(e) => setLeverage(e.target.value)}
        />
      </label>
      <details>
        <summary>合约规则（请核实并补齐）</summary>
        <div className="r42-ledger-kv">
          {(Object.keys(ruleNames) as (keyof typeof ruleNames)[]).map((k) => (
            <div key={k}>
              <span>{ruleNames[k]}</span>
              <input
                className="r42-input"
                inputMode="decimal"
                aria-label={ruleNames[k]}
                value={rules[k]}
                disabled={busy}
                onChange={(e) => setRules({ ...rules, [k]: e.target.value })}
              />
            </div>
          ))}
        </div>
      </details>
      <button className="r42-btn primary" disabled={!ready || busy}>
        预览方案
      </button>
      {error && <p>未能获取预览，请核对参数与连接</p>}
      {result && (
        <div className="r42-ledger-kv">
          <strong>{result.valid === true ? '预览通过' : '预览未通过，请核对交易规则和风险限制'}</strong>
          {!hide && (
            <>
              {list(result.legs).map((leg, i) => (
                <div key={i}>
                  <span>{label(leg.role, '委托')}</span>
                  <strong>
                    {decimal(leg.quantity)} × {decimal(leg.price ?? leg.stop_price)}
                  </strong>
                </div>
              ))}
              <div>
                <span>预计费用</span>
                <strong>{decimal(result.estimated_fee)}</strong>
              </div>
              <div>
                <span>净盈亏比</span>
                <strong>{decimal(result.estimated_net_rr)}</strong>
              </div>
            </>
          )}
        </div>
      )}
    </form>
  );
}

export function LiveOpportunitiesView({
  service,
  episode,
  select,
  onChart,
  hide,
  isMobile = false,
  onRegisterBackHandler,
  onOverlayChange,
}: {
  service: Service;
  episode: string | null;
  select: (id: string | null) => void;
  onChart: (s: UniverseSymbol) => void;
  hide: boolean;
  isMobile?: boolean;
  onRegisterBackHandler?: (handler: (() => boolean) | null) => void;
  onOverlayChange?: (open: boolean) => void;
}) {
  const detail = useRef<HTMLDivElement>(null);
  const rows = service.data.opportunities;
  useEffect(() => {
    if (episode) detail.current?.scrollIntoView?.({block: 'start'});
  }, [episode, rows.length]);
  const selected = episode ? rows.find((o) => o.episode_id === episode) : rows[0];
  useEffect(() => {
    const active = isMobile && !!episode;
    onOverlayChange?.(active);
    if (!onRegisterBackHandler) return undefined;
    if (active) {
      onRegisterBackHandler(() => {
        select(null);
        return true;
      });
    } else {
      onRegisterBackHandler(null);
    }
    return () => {
      onRegisterBackHandler(null);
      onOverlayChange?.(false);
    };
  }, [isMobile, episode, select, onOverlayChange, onRegisterBackHandler]);
  return (
    <>
      <div className="r42-opp-list">
        <div className="r42-opp-list-head">
          <strong>交易机会</strong>
        </div>
        {rows.map((o) => (
          <button
            key={o.episode_id}
            className={`r42-opp-item ${selected === o ? 'active' : ''}`}
            onClick={() => select(o.episode_id)}
          >
            <div className="r42-opp-item-top">
              <strong>
                {o.symbol}
                {o.direction ? ' · ' + label(o.direction) : ''}
              </strong>
              <span>{o.shadow ? '影子观察' : label(o.market_status)}</span>
            </div>
            <span>
              {label(o.strategy_id, label(o.family, '策略详情待更新'))} · {label(o.freshness_status)}
            </span>
          </button>
        ))}
      </div>
      <div ref={detail} style={{scrollMarginTop: 64}}>
      {!selected ? (
        <p>{episode ? '该机会已失效或暂无数据' : '暂无数据'}</p>
      ) : (
        <article className="r42-surface r42-opp-detail">
          <header className="r42-opp-head">
            <strong>{selected.symbol}</strong>
            <button className="r42-btn subtle sm" onClick={() => onChart(selected.symbol)}>
              查看 K 线
            </button>
          </header>
          {selected.shadow && <p className="r42-muted-xs">影子观察仅用于策略对照记录，不进入执行通道</p>}
          <div className="r42-ledger-kv">
            <div>
              <span>参考入场价</span>
              <strong>{selected.entry}</strong>
            </div>
            <div>
              <span>止损价</span>
              <strong>{selected.hard_stop}</strong>
            </div>
            {selected.targets.map((t) => (
              <div key={t.label}>
                <span>{t.label}</span>
                <strong>{t.price}</strong>
              </div>
            ))}
          </div>
          {import.meta.env.DEV && <PreviewForm key={selected.episode_id + ':' + selected.revision} opp={selected} service={service} hide={hide} />}
        </article>
      )}
      </div>
    </>
  );
}
