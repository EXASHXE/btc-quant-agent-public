import { useState } from 'react';
import { decimal, list, obj, safeSymbol, stamp } from '../../contracts';
import { chineseText, label } from '../labels';
import { LiveVsShadowAttributionCard } from '../PortfolioAttributionPanel';
import type { Service } from '../session';

export function LiveSystemView({
  service,
  onSettings,
  hide,
}: {
  service: Service;
  onSettings: () => void;
  hide: boolean;
}) {
  const { client, data } = service;
  const [prompt, setPrompt] = useState('');
  const [answer, setAnswer] = useState('');
  const [pending, setPending] = useState(false);
  const [receipts, setReceipts] = useState<Record<string, string>>({});
  async function send() {
    if (!client || pending || !prompt.trim()) return;
    setPending(true);
    setAnswer('');
    let output = '';
    try {
      const result = await client.runAi({ prompt: prompt.trim(), stream: true }, (event) => {
        if (event.event === 'token' && typeof event.data.delta === 'string') output += event.data.delta;
      });
      setAnswer(chineseText(result.advisory_text || output || '暂无回复'));
    } catch {
      setAnswer('暂时无法获取回复');
    } finally {
      setPending(false);
    }
  }
  async function acknowledge(key: string, revision: number) {
    if (!client) return;
    const update = (status: string) => setReceipts((old) => ({ ...old, [key]: status }));
    update('发送中');
    try {
      await client.ackReceipt({ dedupe_key: key, revision, state: 'HUMAN_ACTION', evidence_id: 'human-' + crypto.randomUUID() });
      update('人工已确认');
      service.refresh();
    } catch {
      update('未能确认，请稍后重试');
    }
  }
  const pb = data.ops.pilot_burnin;
  const isFresh = service.connected && data.account.freshness_status === 'AVAILABLE';
  const sourceLabel = isFresh ? '本地数据' : '数据延迟';
  const summaryBadge = isFresh ? '快照摘要' : '规则摘要';
  return (
    <>
      <div className="r42-sys-bar">
        <h3>AI 投研与决策支持</h3>
        <div className="r42-sym-line">
          <div className="r42-sys-status-pill" data-testid="live-ai-status-pill">
            <span className={`r42-dot ${isFresh ? 'accent' : 'warn'}`} />
            <span>{sourceLabel} · {summaryBadge}</span>
          </div>
          <button className="r42-btn subtle sm" onClick={onSettings}>设置</button>
        </div>
      </div>
      <details className="r42-surface r42-diag-card">
        <summary>提问与回复</summary>
        <form
          className="r42-stack"
          onSubmit={(e) => {
            e.preventDefault();
            void send();
          }}
        >
          <textarea
            aria-label="提问"
            className="r42-input"
            placeholder="输入想了解的行情或风险问题"
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            disabled={pending}
          />
          <button className="r42-btn primary" disabled={pending || !prompt.trim()}>
            {pending ? '分析中…' : '发送'}
          </button>
        </form>
        {answer && <div className="r42-assistant-bubble">{hide ? '内容已隐藏' : answer}</div>}
      </details>
      <section className="r42-surface r42-diag-card">
        <h3>系统运行状态</h3>
        <div className="r42-ledger-kv">
          {Object.entries({
            运行状态: data.health.liveness,
            交易模式: service.mode,
            认证方式: data.health.auth_mode,
            行情扫描: data.ops.radar.status,
            保护核验: data.ops.guardian.status,
            ...(data.ops.execution_worker.status !== 'UNAVAILABLE' ? { 执行进程: data.ops.execution_worker.status } : {}),
          }).map(([k, v]) => (
            <div key={k}>
              <span>{k}</span>
              <strong>{label(v)}</strong>
            </div>
          ))}
        </div>
        {pb && (
          <div data-testid="live-pilot-burnin">
            <h3>试运行观测遥测</h3>
            <div className="r42-ledger-kv r42-num">
              <div>
                <span>试运行状态</span>
                <strong>{label(pb.status)}</strong>
              </div>
              <div>
                <span>最近完成槽位</span>
                <strong>{pb.last_slot_ms !== undefined ? stamp(pb.last_slot_ms) : '暂无数据'}</strong>
              </div>
              <div>
                <span>交易所最新槽位</span>
                <strong>{pb.latest_venue_slot_ms !== undefined ? stamp(pb.latest_venue_slot_ms) : '暂无数据'}</strong>
              </div>
              <div>
                <span>游标滞后槽位</span>
                <strong>{pb.cursor_lag_slots !== undefined ? pb.cursor_lag_slots + ' 槽' : '暂无数据'}</strong>
              </div>
              <div>
                <span>时钟偏移 / 区间宽度</span>
                <strong>
                  {pb.venue_clock_offset_ms !== undefined ? pb.venue_clock_offset_ms + ' ms' : '暂无数据'} /{' '}
                  {pb.venue_bracket_width_ms !== undefined ? pb.venue_bracket_width_ms + ' ms' : '暂无数据'}
                </strong>
              </div>
              <div>
                <span>连续错误次数</span>
                <strong>{pb.consecutive_errors !== undefined ? pb.consecutive_errors + ' 次' : '暂无数据'}</strong>
              </div>
              <div>
                <span>降级原因</span>
                <strong>{pb.degraded_reason ? label(pb.degraded_reason, '运行降级') : '无'}</strong>
              </div>
              <div>
                <span>最近槽位模式</span>
                <strong>{pb.last_slot_mode ? label(pb.last_slot_mode) : '暂无数据'}</strong>
              </div>
              <div>
                <span>实时 / 回补槽位</span>
                <strong>
                  {pb.live_slot_count ?? 0} / {pb.backfill_slot_count ?? 0}
                </strong>
              </div>
              <div>
                <span>待发通知队列</span>
                <strong>{pb.pending_notifications ?? 0} 条</strong>
              </div>
            </div>
          </div>
        )}
        <h3>风控事件</h3>
        {!data.incidents.length && <p>暂无数据</p>}
        {data.incidents.map((i, n) => (
          <p key={n}>
            {safeSymbol(i.symbol) ? i.symbol : '系统'} · {label(i.state)} · {label(i.alert_type, '风险提醒')}
          </p>
        ))}
        <h3>通知记录</h3>
        {!data.notifications.length && <p>暂无数据</p>}
        {data.notifications.map((n, i) => {
          const key = typeof n.dedupe_key === 'string' ? n.dedupe_key : '';
          const state = n.latest_state ?? n.state ?? n.delivery_state ?? list(n.receipts).at(-1)?.state;
          return (
            <p key={i}>
              {label(state)}　{receipts[key]}
              {key && typeof n.revision === 'number' && state !== 'HUMAN_ACTION' && (
                <button
                  className="r42-btn subtle sm"
                  disabled={['发送中', '人工已确认'].includes(receipts[key])}
                  onClick={() => acknowledge(key, Number(n.revision))}
                >
                  人工确认
                </button>
              )}
            </p>
          );
        })}
      </section>
      <section className="r42-surface r42-diag-card">
        <h3>收益归因</h3>
        <div className="r42-ledger-kv">
          {Object.entries({
            prospective_baseline: '基准表现',
            shadow_v2_variant: '影子观察',
            execution_lift: '执行差异',
            manual_journal_tweaks: '人工调整',
            ai_advice: 'AI 建议',
            exchange_history: '交易历史',
          }).map(([key, name]) => {
            const row = obj(data.attribution[key]);
            const isAvailable = row.status === 'AVAILABLE' || row.freshness_status === 'AVAILABLE';
            const value = isAvailable ? decimal(row.net_pnl_usdt ?? row.total_execution_lift_usdt) : '—';
            const count =
              typeof row.count === 'number'
                ? row.count
                : typeof row.sample_count === 'number'
                ? row.sample_count
                : typeof row.trade_count === 'number'
                ? row.trade_count
                : undefined;
            const summary =
              count !== undefined && isAvailable
                ? count + ' 条记录'
                : label(row.status ?? row.freshness_status);
            return (
              <div key={key}>
                <span>{name}</span>
                <strong>{hide ? '••••' : value === '—' ? summary : value}</strong>
              </div>
            );
          })}
        </div>
      </section>
      <LiveVsShadowAttributionCard attribution={data.live_vs_shadow} hide={hide} />
    </>
  );
}
