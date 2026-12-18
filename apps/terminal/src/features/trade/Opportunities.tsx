import { useState } from 'react';
import { decimal, list, obj, stamp, text, visible, type Snapshot, type TradeMode } from '../../contracts';
import type { DataClient } from '../../platform/apiClient';
import { Empty, Fields, LaneBadge, Panel, Source, Status } from '../../components/Primitives';
import { TradeTicket } from './TradeTicket';

export function Opportunities({
  client,
  data,
  detail,
  risk,
  episode,
  onEpisode,
  fixture,
  tradeMode = 'DISABLED',
  onRefresh,
}: {
  client: DataClient;
  data: Snapshot;
  detail: Snapshot;
  risk: Snapshot;
  episode: string | null;
  onEpisode: (s: string) => void;
  fixture: boolean;
  tradeMode?: TradeMode;
  onRefresh?: () => Promise<void>;
}) {
  const [dirFilter, setDirFilter] = useState<'ALL' | 'LONG' | 'SHORT'>('ALL');
  const [laneFilter, setLaneFilter] = useState<'ALL' | 'ELIGIBLE' | 'SHADOW'>('ALL');
  const selected = obj(detail.opportunity);
  const matched = selected.episode_id === episode && visible(detail);
  const selectedExit = obj(selected.exit_policy);
  const selectedExec = obj(selected.execution_hint);
  const selectedFilterMeta = obj(selected.filter_meta);

  const filtered = list(data.opportunities).filter((o) => {
    if (dirFilter !== 'ALL' && o.direction !== dirFilter) return false;
    const isShadow = o.observation_mode === 'SHADOW_OBSERVATION';
    if (laneFilter === 'ELIGIBLE' && isShadow) return false;
    if (laneFilter === 'SHADOW' && !isShadow) return false;
    return true;
  });

  return (
    <>
      <div className="heading">
        <div>
          <span className="eyebrow">SIGNALS / MULTI-STRATEGY PREVIEW</span>
          <h1>机会中心</h1>
        </div>
        <Source data={data} />
      </div>
      <div className="opps-grid">
        <Panel
          title="策略机会"
          extra={
            <div className="split">
              <div className="segments" aria-label="车道筛选">
                {(['ALL', 'ELIGIBLE', 'SHADOW'] as const).map((lane) => (
                  <button
                    key={lane}
                    className={laneFilter === lane ? 'active' : ''}
                    onClick={() => setLaneFilter(lane)}
                  >
                    {lane === 'ALL' ? '全部车道' : lane}
                  </button>
                ))}
              </div>
              <div className="segments" aria-label="方向筛选">
                {(['ALL', 'LONG', 'SHORT'] as const).map((x) => (
                  <button key={x} className={dirFilter === x ? 'active' : ''} onClick={() => setDirFilter(x)}>
                    {x === 'ALL' ? '全部' : x === 'LONG' ? '多' : '空'}
                  </button>
                ))}
              </div>
            </div>
          }
        >
          {!visible(data) ? (
            <Empty data={data} />
          ) : (
            <>
              {filtered.map((o) => {
                const ep = obj(o.exit_policy);
                const ex = obj(o.execution_hint);
                return (
                  <button
                    className={'opp-row ' + (episode === o.episode_id ? 'active' : '')}
                    key={text(o.episode_id)}
                    onClick={() => onEpisode(text(o.episode_id))}
                  >
                    <div className="split">
                      <b>{text(o.symbol)}</b>
                      <div className="split">
                        <LaneBadge mode={o.observation_mode} />
                        <span className={o.direction === 'LONG' ? 'positive' : 'negative'}>
                          {text(o.direction)}
                        </span>
                      </div>
                    </div>
                    <div className="split">
                      <span>
                        {text(o.strategy_id)} · {text(o.family)}
                      </span>
                      <span>{text(o.market_status)}</span>
                    </div>
                    <div className="split">
                      <small>
                        入场 {decimal(obj(o.geometry).entry_price ?? obj(o.geometry).entry_low)} ·{' '}
                        {text(ep.policy_kind ?? 'FIXED_TP_SL')} · {text(ex.profile ?? 'TAKER')}
                        {typeof o.batch_sync_count === 'number' && o.batch_sync_count > 1
                          ? ` · Sync×${o.batch_sync_count}`
                          : ''}
                      </small>
                      <Status value={o.freshness_status} />
                    </div>
                    <small>{o.expired === true ? 'EXPIRED' : stamp(o.expiry_ms)}</small>
                  </button>
                );
              })}
              {!filtered.length && <p className="empty">没有匹配的机会记录</p>}
            </>
          )}
        </Panel>
        <div className="detail-stack">
          {matched ? (
            <>
              <Panel
                title="机会详情"
                extra={
                  <div className="split">
                    <LaneBadge mode={selected.observation_mode} />
                    <Status value={selected.freshness_status} />
                  </div>
                }
              >
                <div className="split">
                  <b>
                    {text(selected.symbol)} · {text(selected.direction)}
                  </b>
                  <span>{text(selected.market_status)}</span>
                </div>
                <Fields
                  rows={[
                    ['策略', selected.strategy_id, 'text'],
                    ['策略版本', selected.strategy_version, 'text'],
                    ['观察车道', selected.observation_mode, 'text'],
                    ['结构', selected.family, 'text'],
                    ['出场策略', selectedExit.summary ?? selectedExit.policy_kind ?? 'FIXED_TP_SL', 'text'],
                    ['执行提示', selectedExec.profile ?? 'TAKER', 'text'],
                    ['同向批次数', selected.batch_sync_count, 'text'],
                    ['到期', stamp(selected.expiry_ms), 'text'],
                    ['研判状态', selected.advisory_status, 'text'],
                    ['Watchlist', selected.watchlist_status, 'text'],
                    ['结构失效', obj(selected.evidence).structural_invalidation],
                  ]}
                />
                {Object.keys(selectedFilterMeta).length > 0 && (
                  <details className="evidence-detail">
                    <summary>过滤 / 蒸馏模型诊断 (filter_meta)</summary>
                    <Fields
                      rows={Object.entries(selectedFilterMeta).map(([k, v]) => [k, v, 'text'])}
                    />
                  </details>
                )}
                <details className="evidence-detail">
                  <summary>确定性证据与关联记录</summary>
                  {['setup', 'trigger'].map((name) =>
                    obj(obj(selected.evidence)[name]).open_ms ? (
                      <div key={name}>
                        <b>{name.toUpperCase()}</b>
                        <Fields
                          rows={[
                            ['Open time', stamp(obj(obj(selected.evidence)[name]).open_ms), 'text'],
                            ['Open', obj(obj(selected.evidence)[name]).open],
                            ['High', obj(obj(selected.evidence)[name]).high],
                            ['Low', obj(obj(selected.evidence)[name]).low],
                            ['Close', obj(obj(selected.evidence)[name]).close],
                          ]}
                        />
                      </div>
                    ) : null
                  )}
                  <Fields
                    rows={[
                      ['Spec SHA-256', selected.spec_sha256, 'text'],
                      ['Publication SHA', selected.source_publication_sha256, 'text'],
                      ['Journal episode', obj(selected.journal_link).episode_id, 'text'],
                      ['Scorecard outcome', obj(selected.scorecard_link).outcome_status, 'text'],
                    ]}
                  />
                </details>
              </Panel>
              <TradeTicket
                key={text(selected.episode_id) + ':' + text(selected.revision)}
                client={client}
                opportunity={selected}
                risk={risk}
                fixture={fixture}
                tradeMode={tradeMode}
                onRefresh={onRefresh}
              />
            </>
          ) : (
            <Panel title="机会详情">
              <Empty
                data={detail}
                label={episode ? '机会不存在、未授权或尚未加载' : '选择一个机会查看详情'}
              />
            </Panel>
          )}
        </div>
      </div>
    </>
  );
}
