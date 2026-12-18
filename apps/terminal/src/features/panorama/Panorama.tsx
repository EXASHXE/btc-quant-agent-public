import { useState } from 'react';
import {
  decimal,
  frames,
  list,
  obj,
  symbols,
  text,
  visible,
  type Frame,
  type Snapshot,
  type SymbolName,
  type ThemeName,
} from '../../contracts';
import { MarketChart } from '../../components/MarketChart';
import { Positions } from '../../components/Positions';
import { Empty, Fields, LaneBadge, Metric, Panel, Source, Status } from '../../components/Primitives';

export function Panorama({
  market,
  bars,
  opps,
  risk,
  symbol,
  frame,
  onSymbol,
  onFrame,
  onEpisode,
  onAccount,
  hide,
  theme = 'ouroboros',
}: {
  market: Snapshot;
  bars: Snapshot;
  opps: Snapshot;
  risk: Snapshot;
  symbol: SymbolName;
  frame: Frame;
  onSymbol: (s: SymbolName) => void;
  onFrame: (f: Frame) => void;
  onEpisode: (id: string) => void;
  onAccount: () => void;
  hide: boolean;
  theme?: ThemeName;
}) {
  const [levels, setLevels] = useState(true);
  const [opt, setOpt] = useState(false);
  const row = visible(market) ? list(market.symbols).find((s) => s.symbol === symbol) : undefined;
  const mark = obj(row?.mark);
  const quote = obj(row?.quote);
  const oi = obj(row?.open_interest);
  const regimes = obj(row?.regimes);
  const enabled = visible(market) ? new Set(list(market.symbols).map((s) => s.symbol)) : new Set();
  const choices = opt ? symbols : symbols.slice(0, 3);
  const opportunity =
    opps.freshness_status === 'AVAILABLE'
      ? list(opps.opportunities).find(
          (x) => x.symbol === symbol && x.expired === false && x.freshness_status === 'AVAILABLE'
        )
      : undefined;
  const g = obj(opportunity?.geometry);
  const exitPolicy = obj(opportunity?.exit_policy);
  const execHint = obj(opportunity?.execution_hint);

  return (
    <>
      <div className="heading">
        <div>
          <span className="eyebrow">MARKET / WORKSTATION</span>
          <h1>市场全景</h1>
        </div>
        <Source data={market} />
      </div>
      <div className="market-mast panel hero-surface">
        <div>
          <b>{symbol}</b>
          <small>USDT 永续</small>
        </div>
        <div className="quote-price">
          <strong>{decimal(mark.markPrice)}</strong>
          <Status value={mark.freshness_status} />
        </div>
        <Metric label={'资金费率 · ' + text(mark.freshness_status)} value={mark.lastFundingRate} />
        <Metric label={'OI · ' + text(oi.freshness_status)} value={oi.openInterest} />
        <Metric label={'价差 bps · ' + text(quote.freshness_status)} value={quote.spread_bps} />
      </div>
      {market.freshness_status !== 'AVAILABLE' && (
        <div className="alert">行情 {market.freshness_status} · 不将历史或缺失数据标记为实时。</div>
      )}
      <div className="work-grid">
        <Panel
          title="自选标的"
          className="watch"
          extra={
            <button
              className="secondary"
              onClick={() => {
                if (opt && symbols.slice(3).includes(symbol)) onSymbol('BTCUSDT');
                setOpt(!opt);
              }}
            >
              {opt ? '基础 3' : '＋ 2'}
            </button>
          }
        >
          <div className="watch-list">
            {choices.map((s) => {
              const a = list(market.symbols).find((r) => r.symbol === s);
              return (
                <button
                  key={s}
                  disabled={symbols.slice(3).includes(s) && !enabled.has(s)}
                  onClick={() => onSymbol(s)}
                  className={s === symbol ? 'active' : ''}
                >
                  <b>{s.replace('USDT', '')}</b>
                  <span>{visible(market) ? decimal(obj(a?.mark).markPrice) : '—'}</span>
                  <small>{enabled.has(s) ? text(a?.freshness_status) : '未启用/不可用'}</small>
                </button>
              );
            })}
          </div>
        </Panel>
        <section className="panel chart-panel">
          <div className="chart-tools">
            <div className="segments">
              {frames.map((f) => (
                <button key={f} className={frame === f ? 'active' : ''} onClick={() => onFrame(f)}>
                  {f}
                </button>
              ))}
            </div>
            <button className="secondary" onClick={() => setLevels(!levels)}>
              {levels ? '隐藏几何' : '显示几何'}
            </button>
          </div>
          <Source data={bars} />
          <MarketChart bars={bars} geometry={opportunity ? g : undefined} levels={levels} theme={theme} />
          <div className="mtf">
            {[...frames].reverse().map((f) => (
              <div key={f}>
                <span>{f}</span>
                <b>{text(regimes[f])}</b>
              </div>
            ))}
          </div>
        </section>
        <Panel
          title="策略检视"
          extra={opportunity ? <LaneBadge mode={opportunity.observation_mode} /> : <span className="eyebrow">MULTI-STRAT</span>}
        >
          {opportunity ? (
            <>
              <div className="signal">
                <span className={opportunity.direction === 'LONG' ? 'positive' : 'negative'}>
                  {text(opportunity.direction)} · {text(opportunity.market_status)}
                </span>
                <h3>{text(opportunity.family)}</h3>
                <small>
                  {text(opportunity.strategy_id)}
                  {opportunity.strategy_version ? ` v${text(opportunity.strategy_version)}` : ''}
                </small>
              </div>
              <Fields
                rows={[
                  ['入场参考', g.entry_low ?? g.entry_price],
                  ['止损', g.hard_stop],
                  ['出场策略', exitPolicy.summary ?? exitPolicy.policy_kind ?? 'FIXED_TP_SL', 'text'],
                  ['执行提示', execHint.profile ?? 'TAKER', 'text'],
                  ['同向批次数', opportunity.batch_sync_count, 'text'],
                  ...list(g.targets).map((t, i): [string, unknown] => ['TP' + (i + 1), t.price]),
                ]}
              />
              <button className="primary" onClick={() => onEpisode(text(opportunity.episode_id))}>
                查看机会与预览参数
              </button>
            </>
          ) : (
            <Empty data={opps} label="暂无有效关联机会" />
          )}
        </Panel>
      </div>
      <Panel
        title="当前持仓"
        extra={
          <button className="secondary" onClick={onAccount}>
            账户详情 ↗
          </button>
        }
      >
        <Positions
          risk={risk}
          hide={hide}
          compact
          onSymbol={(s) => {
            if (symbols.includes(s as SymbolName) && enabled.has(s)) onSymbol(s as SymbolName);
          }}
        />
      </Panel>
    </>
  );
}
