import { useState } from 'react';
import {
  list,
  obj,
  symbols,
  text,
  unavailable,
  visible,
  type AiStreamEvent,
  type Snapshot,
} from '../../contracts';
import { ApiError, type DataClient } from '../../platform/apiClient';
import { Empty, Fields, Metric, Panel, Source } from '../../components/Primitives';

export function AiAttribution({
  client,
  attribution,
  episode,
  fixture,
  onRefresh,
}: {
  client: DataClient;
  attribution: Snapshot;
  episode: string | null;
  fixture: boolean;
  onRefresh?: () => Promise<void>;
}) {
  const [prompt, setPrompt] = useState('总结当前 BTCUSDT 市场状态与策略机会，并检查风控约束。');
  const [symbol, setSymbol] = useState<string>('BTCUSDT');
  const [running, setRunning] = useState(false);
  const [streamText, setStreamText] = useState('');
  const [toolEvents, setToolEvents] = useState<string[]>([]);
  const [result, setResult] = useState<Snapshot>(unavailable());
  const [error, setError] = useState('');

  const comps = obj(attribution.components);
  const baseline = obj(comps.prospective_baseline);
  const shadow = obj(comps.shadow_v2_variant);
  const lift = obj(comps.execution_lift);
  const manual = obj(comps.manual_journal_tweaks);
  const aiAdv = obj(comps.ai_advice);
  const exch = obj(comps.exchange_history);
  const linked = list(attribution.linked_episodes);

  const runAdvisory = async () => {
    if (!client.runAi || !prompt.trim()) return;
    setRunning(true);
    setStreamText('');
    setToolEvents([]);
    setError('');
    try {
      const finalSnap = await client.runAi(
        {
          prompt: prompt.trim(),
          symbol: symbol || null,
          episode_id: episode,
          stream: true,
        },
        (ev: AiStreamEvent) => {
          if (ev.event === 'token' && typeof ev.data.delta === 'string') {
            setStreamText((prev) => prev + String(ev.data.delta));
          } else if (ev.event === 'tool_call' || ev.event === 'tool_result') {
            setToolEvents((prev) => [
              ...prev,
              `${ev.event}: ${text(ev.data.tool)} (${text(ev.data.freshness_status ?? 'calling')})`,
            ]);
          }
        }
      );
      setResult(finalSnap);
      if (typeof finalSnap.advisory_text === 'string' && !streamText) {
        setStreamText(finalSnap.advisory_text);
      }
      await onRefresh?.();
    } catch (e) {
      setError(e instanceof ApiError ? `${e.status} · ${e.message}` : e instanceof Error ? e.message : 'AI_RUN_FAILED');
      setResult(e instanceof ApiError ? e.snapshot : unavailable('UNAVAILABLE', 'AI_RUN_FAILED'));
    } finally {
      setRunning(false);
    }
  };

  const tokenUsage = obj(result.token_usage);
  const draftPlan = obj(result.draft_plan);

  return (
    <>
      <div className="heading">
        <div>
          <span className="eyebrow">AI OPTION C-LITE · 6 TOOLS · ATTRIBUTION</span>
          <h1>AI 顾问与归因</h1>
        </div>
        <span className="badge accent">
          {fixture ? 'FIXTURE FALLBACK' : 'READ / DRAFT ONLY · TRADE DISABLED'}
        </span>
      </div>

      <Panel
        title="Option C-Lite 策略无关 AI 顾问"
        className="ai-surface"
        extra={<span className="badge">≤3 Rounds · ≤6 Read/Draft Tools</span>}
      >
        <div className="ai-form">
          <div className="ticket-grid">
            <label>
              标的上下文
              <select aria-label="AI 标的" value={symbol} onChange={(e) => setSymbol(e.target.value)}>
                <option value="">全部标的</option>
                {symbols.map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
            </label>
            <label>
              关联 Episode
              <input aria-label="AI Episode" value={episode || '未指定'} readOnly />
            </label>
          </div>
          <label>
            研判问题（禁止自动写个人记忆，禁止下单，禁止将 WATCH 提升为 EXECUTABLE）
            <textarea
              aria-label="AI 提示词"
              rows={3}
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
            />
          </label>
          <button
            className="primary"
            disabled={running || !client.runAi || !prompt.trim()}
            onClick={() => void runAdvisory()}
          >
            {running ? '运行有界工具循环…' : '发起 AI 研判 (POST /v1/ai/runs)'}
          </button>
        </div>
        {error && (
          <p className="alert" role="alert">
            {error}
          </p>
        )}
        {(Boolean(streamText) || Boolean(result.run_id)) && (
          <div className="preview-output">
            <div className="split">
              <h3>研判输出</h3>
              <span className={'badge ' + (result.fallback_used === true ? 'shadow' : 'eligible')}>
                {result.fallback_used === true
                  ? `FALLBACK: ${text(result.fallback_reason)}`
                  : text(result.run_status ?? result.status ?? 'STREAMING')}
              </span>
            </div>
            <div className="ai-stream-box" data-testid="ai-advisory-output">
              {streamText || text(result.advisory_text)}
            </div>
            {toolEvents.length > 0 && (
              <p className="note">工具轨迹：{toolEvents.join(' → ')}</p>
            )}
            <Fields
              rows={[
                ['Run ID', result.run_id, 'text'],
                ['Provider / Model', `${text(result.provider)} / ${text(result.model)}`, 'text'],
                ['Token 用量', tokenUsage.total_tokens, 'text'],
                ['Token 来源', tokenUsage.source ?? 'unknown', 'text'],
                ['Tool Calls / Rounds', `${text(result.tool_calls ?? 0)} / ${text(result.tool_rounds ?? 0)}`, 'text'],
              ]}
            />
            {draftPlan.plan_sha256 ? (
              <div className="leg">
                <b>草稿计划 (DRAFT ONLY · TRADE DISABLED)</b>
                <Fields
                  rows={[
                    ['Plan SHA-256', draftPlan.plan_sha256, 'text'],
                    ['出场策略', draftPlan.exit_policy_summary, 'text'],
                    ['估算手续费', draftPlan.estimated_fee],
                    ['净 R:R', draftPlan.estimated_net_rr ?? '动态出场 (N/A)', 'text'],
                  ]}
                />
              </div>
            ) : null}
          </div>
        )}
      </Panel>

      <Panel title="归因分解 (GET /v1/attribution)" extra={<Source data={attribution} />}>
        {!visible(attribution) ? (
          <Empty data={attribution} label="归因数据需要 private_read 授权或尚无记录" />
        ) : (
          <>
            <div className="attr-grid">
              <div className="leg">
                <Metric label="Prospective Baseline" value={baseline.count ?? 0} kind="text" />
                <small>状态: {text(baseline.status)}</small>
              </div>
              <div className="leg">
                <Metric label="Shadow V2 Variant" value={shadow.count ?? 0} kind="text" />
                <small>状态: {text(shadow.status)}</small>
              </div>
              <div className="leg" data-testid="execution-lift-card">
                <Metric
                  label="Execution Lift (Obs - Shadow)"
                  value={
                    lift.observed_minus_shadow_bps !== undefined && lift.observed_minus_shadow_bps !== null
                      ? `${text(lift.observed_minus_shadow_bps)} bps`
                      : '—'
                  }
                  kind="text"
                />
                <small>
                  {text(lift.status ?? 'UNAVAILABLE')} · n={text(lift.sample_count ?? 0)}
                  {lift.total_execution_lift_usdt !== undefined && lift.total_execution_lift_usdt !== null
                    ? ` · ${text(lift.total_execution_lift_usdt)} USDT`
                    : ''}
                </small>
              </div>
              <div className="leg">
                <Metric label="Manual Journal Tweaks" value={manual.count ?? 0} kind="text" />
                <small>状态: {text(manual.status)}</small>
              </div>
              <div className="leg">
                <Metric label="AI Advice Runs" value={aiAdv.count ?? 0} kind="text" />
                <small>状态: {text(aiAdv.status)}</small>
              </div>
              <div className="leg">
                <Metric label="Exchange History Trades" value={exch.trade_count ?? 0} kind="text" />
                <small>状态: {text(exch.status)}</small>
              </div>
            </div>
            {linked.length > 0 ? (
              <table className="attr-table" aria-label="按稳定 Episode ID 分离的归因矩阵">
                <thead>
                  <tr>
                    <th>Episode ID</th>
                    <th>Baseline</th>
                    <th>Shadow V2</th>
                    <th>Manual</th>
                    <th>AI Runs</th>
                  </tr>
                </thead>
                <tbody>
                  {linked.map((row) => (
                    <tr key={text(row.episode_id)}>
                      <td>{text(row.episode_id)}</td>
                      <td>{Array.isArray(row.prospective_baseline_ids) ? row.prospective_baseline_ids.length : 0}</td>
                      <td>{Array.isArray(row.shadow_v2_observation_ids) ? row.shadow_v2_observation_ids.length : 0}</td>
                      <td>{Array.isArray(row.manual_journal_trade_ids) ? row.manual_journal_trade_ids.length : 0}</td>
                      <td>{Array.isArray(row.ai_run_ids) ? row.ai_run_ids.length : 0}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="note">尚无跨数据域稳定 ID 关联记录。</p>
            )}
          </>
        )}
      </Panel>
    </>
  );
}
