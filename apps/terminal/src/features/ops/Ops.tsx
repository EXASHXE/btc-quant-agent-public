import { useState } from 'react';
import { list, obj, stamp, text, unavailable, visible, type Snapshot } from '../../contracts';
import type { DataClient } from '../../platform/apiClient';
import { Empty, Fields, LaneBadge, Metric, Panel, Source, Status } from '../../components/Primitives';

const RECEIPT_STATES = ['ATTEMPTED', 'PROVIDER_ACK', 'DEVICE_RECEIPT', 'HUMAN_ACTION'] as const;

export function Ops({
  health,
  ops,
  incidents,
  pushPermission,
  notifications = unavailable(),
  client,
  onRefresh,
}: {
  health: Snapshot;
  ops: Snapshot;
  incidents: Snapshot;
  pushPermission: string;
  notifications?: Snapshot;
  client?: DataClient;
  onRefresh?: () => Promise<void>;
}) {
  const [ackFeedback, setAckFeedback] = useState<string>('');
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const r = obj(ops.radar);
  const g = obj(ops.guardian);
  const ew = obj(ops.execution_worker);
  const t = obj(ops.transport);
  const ai = obj(ops.ai);
  const manifests = list(ops.strategy_manifests);
  const notifRows = list(notifications.notifications);

  const sendReceipt = async (
    dedupeKey: string,
    revision: number,
    state: 'HUMAN_ACTION'
  ) => {
    if (!client?.ackReceipt) return;
    setBusyKey(`${dedupeKey}:${revision}:${state}`);
    setAckFeedback('');
    try {
      const res = await client.ackReceipt({
        dedupe_key: dedupeKey,
        revision,
        state,
        evidence_id: `human-ack-${Date.now()}`,
      });
      setAckFeedback(
        res.freshness_status === 'AVAILABLE'
          ? `已记录人工确认 ${dedupeKey} rev ${revision} -> ${state}`
          : `回执被拒: ${text(res.reason)}`
      );
      await onRefresh?.();
    } catch (e) {
      setAckFeedback(e instanceof Error ? e.message : 'RECEIPT_FAILED');
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <>
      <div className="heading">
        <div>
          <span className="eyebrow">SYSTEM / HEALTH & PUSH RECEIPTS</span>
          <h1>系统运行</h1>
        </div>
        <Source data={ops} />
      </div>
      <div className="account-grid">
        <Panel title="运行与构建">
          <Source data={health} />
          <Fields
            rows={[
              ['Liveness', health.liveness, 'text'],
              ['Build pin', health.build_pin, 'text'],
              ['Auth mode', health.auth_mode ?? 'LOCAL_LOOPBACK', 'text'],
              ['Trade mode', text(health.trade_mode ?? 'DISABLED'), 'text'],
              ['通知权限', pushPermission, 'text'],
            ]}
          />
        </Panel>
        <Panel title="心跳">
          <div className="split">
            <b>Radar</b>
            <Status value={r.freshness_status} />
          </div>
          <Fields
            rows={[
              ['Tick state', r.tick_state, 'text'],
              ['Cycles', r.cycles, 'text'],
            ]}
          />
          <div className="split">
            <b>Guardian</b>
            <Status value={g.freshness_status} />
          </div>
          <Fields
            rows={[
              ['Tick state', g.tick_state, 'text'],
              ['Cycles', g.cycles, 'text'],
            ]}
          />
          <div className="split">
            <b>Execution Worker</b>
            <Status value={ew.freshness_status} />
          </div>
          <Fields
            rows={[
              ['Account state', ew.account_state ?? ew.tick_state, 'text'],
              ['Trade mode', ew.trade_mode, 'text'],
            ]}
          />
        </Panel>
      </div>
      <Panel
        title="推送回执与人工确认 (4-State Push Receipts)"
        extra={
          <span className="badge critical">
            未确认 CRITICAL: {text(notifications.unacknowledged_critical_count ?? 0)}
          </span>
        }
      >
        <Source data={notifications} />
        {ackFeedback && (
          <p className="alert" role="status">
            {ackFeedback}
          </p>
        )}
        {!visible(notifications) ? (
          <Empty data={notifications} label="推送回执列表不可用" />
        ) : notifRows.length === 0 ? (
          <p className="empty">当前无待确认推送记录</p>
        ) : (
          notifRows.map((n) => {
            const dkey = text(n.dedupe_key);
            const rev = typeof n.revision === 'number' ? n.revision : 1;
            const states = Array.isArray(n.states) ? (n.states as string[]) : [];
            const hasAttempted = states.includes('ATTEMPTED');
            const hasProv = states.includes('PROVIDER_ACK');
            const hasDev = states.includes('DEVICE_RECEIPT');
            const hasHuman = states.includes('HUMAN_ACTION');
            const canHumanAck = (hasAttempted || hasProv || hasDev) && !hasHuman;
            return (
              <div className="receipt-card" key={`${dkey}:${rev}`}>
                <div className="split">
                  <b>
                    {dkey} · rev {rev}
                  </b>
                  <span className={'badge ' + (n.severity === 'CRITICAL' ? 'critical' : 'accent')}>
                    {text(n.severity)}
                  </span>
                </div>
                <div className="receipt-steps" aria-label="4-state receipt trail">
                  {RECEIPT_STATES.map((st) => (
                    <span key={st} className={'receipt-step ' + (states.includes(st) ? 'done' : '')}>
                      {st}
                    </span>
                  ))}
                </div>
                <div className="split">
                  <small>到期 {stamp(n.expiry_ms)} · 尝试 {text(n.attempts)}</small>
                  {client?.ackReceipt && (
                    <div className="split">
                      {!hasDev && (
                        <span className="badge">设备回执待到达 (可直连人工确认)</span>
                      )}
                      <button
                        className="secondary"
                        disabled={!canHumanAck || busyKey !== null}
                        onClick={() => void sendReceipt(dkey, rev, 'HUMAN_ACTION')}
                      >
                        人工确认
                      </button>
                    </div>
                  )}
                </div>
              </div>
            );
          })
        )}
      </Panel>
      <div className="account-grid">
        <Panel title="TLS_OR_WIRE_FAILURE">
          <Source data={ops} />
          {visible(ops) ? (
            <div className="metrics-grid">
              <Metric label="滚动失败率（比例）" value={t.rate} />
              <Metric label="Runs" value={t.runs} kind="text" />
              <Metric label="Failures" value={t.failures} kind="text" />
              <Metric label="窗口 ms" value={t.window_ms} kind="text" />
            </div>
          ) : (
            <Empty data={ops} />
          )}
        </Panel>
        <Panel title="AI 使用量">
          <Fields
            rows={[
              ['调用 / 1h', ai.calls_last_hour, 'text'],
              ['Tokens', ai.tokens, 'text'],
              ['Token 来源', ai.token_usage_source ?? 'unknown', 'text'],
              ['Cost', ai.cost],
            ]}
          />
          <Source data={incidents} />
        </Panel>
      </div>
      {manifests.length > 0 && (
        <Panel title="策略清单哈希 (Active Strategy Manifests)">
          {manifests.map((m, i) => (
            <div className="db-row" key={i}>
              <b>
                {text(m.strategy_id)} v{text(m.strategy_version)}
              </b>
              <span>{text(m.spec_sha256).slice(0, 16)}…</span>
              <LaneBadge mode={m.observation_mode} />
            </div>
          ))}
        </Panel>
      )}
      <Panel title="SQLite 数据域">
        <Source data={ops} />
        {visible(ops) ? (
          Object.entries(obj(ops.databases)).map(([k, v]) => (
            <div className="db-row" key={k}>
              <b>{k}</b>
              <span>{text(obj(v).size_bytes)} bytes</span>
              <Status value={obj(v).status} />
            </div>
          ))
        ) : (
          <Empty data={ops} />
        )}
      </Panel>
    </>
  );
}
