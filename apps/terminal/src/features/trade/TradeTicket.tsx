import { useEffect, useMemo, useState } from 'react';
import {
  decimal,
  list,
  obj,
  text,
  unavailable,
  type ExitPolicyInput,
  type PreviewInput,
  type Snapshot,
  type TradeMode,
  type Wire,
} from '../../contracts';
import { ApiError, type DataClient } from '../../platform/apiClient';
import { verifyExplicitConfirmation } from '../../platform/confirmAction';
import { Fields, LaneBadge, Panel, Source } from '../../components/Primitives';

const required = [
  'tick_size',
  'step_size',
  'min_qty',
  'max_qty',
  'min_notional',
  'min_price',
  'max_price',
  'taker_fee_rate',
  'maker_fee_rate',
] as const;
type RuleKey = (typeof required)[number];
const blank = Object.fromEntries(required.map((k) => [k, ''])) as Record<RuleKey, string>;
const synthetic: Record<RuleKey, string> = {
  tick_size: '0.01',
  step_size: '0.001',
  min_qty: '0.001',
  max_qty: '100',
  min_notional: '5',
  min_price: '0',
  max_price: '0',
  taker_fee_rate: '0.0005',
  maker_fee_rate: '0.0002',
};
const validDecimal = (v: string) => decimal(v) !== '—';

export function TradeTicket({
  client,
  opportunity,
  risk,
  fixture = false,
  tradeMode = 'DISABLED',
  onRefresh,
}: {
  client: DataClient;
  opportunity: Wire;
  risk: Snapshot;
  fixture?: boolean;
  tradeMode?: TradeMode;
  onRefresh?: () => Promise<void>;
}) {
  const g = obj(opportunity.geometry);
  const exitMeta = obj(opportunity.exit_policy);
  const execMeta = obj(opportunity.execution_hint);
  const defaultEntry = decimal(g.entry_price ?? g.entry ?? g.entry_reference ?? g.entry_low);
  const defaultOrderType: 'LIMIT' | 'MARKET' | 'POST_ONLY_TTL' =
    execMeta.profile === 'POST_ONLY_TTL' ? 'POST_ONLY_TTL' : 'LIMIT';

  const [mode, setMode] = useState<'quantity' | 'fixed'>('quantity');
  const [quantity, setQuantity] = useState(fixture ? '0.1' : '');
  const [riskPct, setRiskPct] = useState('0.02');
  const [leverage, setLeverage] = useState('3');
  const [order, setOrder] = useState<'LIMIT' | 'MARKET' | 'POST_ONLY_TTL'>(defaultOrderType);
  const [entry, setEntry] = useState(defaultEntry === '—' ? '' : defaultEntry);
  const [sl, setSl] = useState(decimal(g.hard_stop) === '—' ? '' : decimal(g.hard_stop));
  const [targets, setTargets] = useState<{ price: string; fraction: string }[]>(() => {
    const t = list(g.targets).map((item) => ({
      price: decimal(item.price) === '—' ? '' : decimal(item.price),
      fraction: decimal(item.fraction) === '—' ? '' : decimal(item.fraction),
    }));
    if (t.length > 0) return t;
    // Dynamic exit policies have optional empty TP list by default.
    return [];
  });
  const [rules, setRules] = useState<Record<RuleKey, string>>(fixture ? synthetic : blank);
  const [rulesOpen, setRulesOpen] = useState(!fixture);
  const [useAccount, setUseAccount] = useState(false);
  const [maintenance, setMaintenance] = useState('');
  const [result, setResult] = useState<Snapshot>(unavailable());
  const [pending, setPending] = useState(false);
  const [simConfirmed, setSimConfirmed] = useState(false);
  const [cmdBusy, setCmdBusy] = useState(false);
  const [cmdFeedback, setCmdFeedback] = useState('');

  const accountAvailable = risk.freshness_status === 'AVAILABLE' && !!risk.account;
  const fixed = mode === 'fixed';
  const intent =
    'preview-' +
    text(opportunity.episode_id)
      .replace(/[^A-Za-z0-9_.:-]/g, '_')
      .slice(0, 100);
  const isLimitLike = order === 'LIMIT' || order === 'POST_ONLY_TTL';

  const input = useMemo<PreviewInput>(() => {
    const base: PreviewInput = {
      intent_id: intent,
      revision: typeof opportunity.revision === 'number' ? opportunity.revision : 1,
      symbol: text(opportunity.symbol),
      side: opportunity.direction === 'SHORT' ? 'SELL' : 'BUY',
      order_type: order,
      quantity: fixed ? null : quantity,
      limit_price: isLimitLike ? entry : null,
      reference_price: order === 'MARKET' ? entry : null,
      sl_price: sl,
      tp_targets: targets,
      rules,
      risk_pct: fixed ? riskPct : null,
      leverage,
      maintenance_margin_rate: maintenance || null,
      use_account: (fixed || useAccount) && accountAvailable,
    };
    // Attach optional strategy/exit metadata for dynamic-exit or POST_ONLY_TTL previews
    // while keeping standard B2 fixture payloads byte-exact for recorded Core replay.
    if (targets.length === 0 || order === 'POST_ONLY_TTL' || opportunity.observation_mode === 'SHADOW_OBSERVATION') {
      const policy: ExitPolicyInput = {
        policy_kind:
          typeof exitMeta.policy_kind === 'string' && exitMeta.policy_kind
            ? exitMeta.policy_kind
            : targets.length === 0
              ? 'DYNAMIC_STOP_ONLY'
              : 'FIXED_TP_SL',
        has_fixed_tp: targets.length > 0,
        hard_stop_required: true,
        summary:
          typeof exitMeta.summary === 'string' && exitMeta.summary
            ? exitMeta.summary
            : targets.length === 0
              ? 'DYNAMIC_EXIT_STOP_PROTECTED'
              : undefined,
      };
      base.exit_policy = policy;
      if (typeof opportunity.strategy_id === 'string' && /^[A-Z][A-Z0-9_]{2,63}$/.test(opportunity.strategy_id)) {
        base.strategy_id = opportunity.strategy_id;
      }
      if (order === 'POST_ONLY_TTL') {
        base.ttl_ms = typeof execMeta.ttl_ms === 'number' && execMeta.ttl_ms > 0 ? execMeta.ttl_ms : 45000;
        base.fallback_to_taker = execMeta.fallback_to_taker === true;
      }
    }
    return base;
  }, [
    intent,
    opportunity.revision,
    opportunity.symbol,
    opportunity.direction,
    opportunity.observation_mode,
    opportunity.strategy_id,
    exitMeta.policy_kind,
    exitMeta.summary,
    execMeta.ttl_ms,
    execMeta.fallback_to_taker,
    order,
    isLimitLike,
    entry,
    sl,
    targets,
    rules,
    fixed,
    quantity,
    riskPct,
    leverage,
    maintenance,
    useAccount,
    accountAvailable,
  ]);

  // Optional TP: tp_targets=[] is valid when sl_price is provided!
  const ready =
    required.every((k) => validDecimal(rules[k])) &&
    validDecimal(entry) &&
    validDecimal(sl) &&
    targets.every((t) => validDecimal(t.price) && validDecimal(t.fraction)) &&
    (fixed ? accountAvailable : validDecimal(quantity)) &&
    (!useAccount || accountAvailable) &&
    (!maintenance || validDecimal(maintenance)) &&
    (opportunity.direction === 'LONG' || opportunity.direction === 'SHORT') &&
    opportunity.freshness_status === 'AVAILABLE' &&
    opportunity.expired === false;

  useEffect(() => {
    const controller = new AbortController();
    setResult(unavailable('UNAVAILABLE', ready ? 'PREVIEW_PENDING' : 'COMPLETE_INPUTS_OR_FRESH_EVIDENCE'));
    setPending(ready);
    if (!ready) return () => controller.abort();
    const timer = setTimeout(() => {
      void client
        .preview(input, controller.signal)
        .then((s) => {
          if (!controller.signal.aborted) {
            setResult(s);
            setPending(false);
          }
        })
        .catch((e) => {
          if (!controller.signal.aborted) {
            setResult(e instanceof ApiError ? e.snapshot : unavailable('UNAVAILABLE', 'PREVIEW_FAILED'));
            setPending(false);
          }
        });
    }, 350);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [client, input, ready]);

  const isShadow = opportunity.observation_mode === 'SHADOW_OBSERVATION';
  const simCommandEnabled = tradeMode === 'SIMULATION' && !!client.submitCommand && !isShadow;

  const dispatchSimCommand = async (cmdType: 'CONFIRM' | 'SNOOZE') => {
    if (!client.submitCommand) return;
    const guard = verifyExplicitConfirmation({
      commandType: cmdType,
      summary: `${cmdType} ${text(opportunity.symbol)}`,
      explicitlyConfirmed: cmdType === 'CONFIRM' ? simConfirmed : true,
    });
    if (!guard.confirmed) {
      setCmdFeedback(`需显式勾选确认框: ${guard.reason}`);
      return;
    }
    setCmdBusy(true);
    setCmdFeedback('');
    try {
      const res = await client.submitCommand({
        idempotency_key: guard.idempotencyKey,
        command_type: cmdType,
        confirm: cmdType === 'CONFIRM' ? true : false,
        intent_id: intent,
        episode_id: text(opportunity.episode_id),
        revision: typeof opportunity.revision === 'number' ? opportunity.revision : 1,
        plan_sha256: typeof result.plan_sha256 === 'string' ? result.plan_sha256 : undefined,
        symbol: text(opportunity.symbol),
        side: opportunity.direction === 'SHORT' ? 'SELL' : 'BUY',
        order_type: order,
        quantity: quantity || undefined,
        entry_price: entry || undefined,
        stop_price: sl || undefined,
        current_price: entry || undefined,
        leverage,
        margin_mode: 'ISOLATED',
        strategy_id: typeof opportunity.strategy_id === 'string' ? opportunity.strategy_id : 'B2_TREND_SETUP_V1',
        observation_mode: isShadow ? 'SHADOW_OBSERVATION' : 'ELIGIBLE',
        ttl_ms: order === 'POST_ONLY_TTL' ? 30000 : undefined,
      });
      const rObj = obj(res.result);
      setCmdFeedback(
        rObj.accepted === true
          ? `SIMULATION ${cmdType} 已处理 (${text(rObj.status)} · ${text(rObj.client_order_id ?? res.command_id)})`
          : `命令被拒: ${text(rObj.reason ?? res.reason ?? 'REJECTED')}`
      );
      setSimConfirmed(false);
      await onRefresh?.();
    } catch (e) {
      setCmdFeedback(e instanceof Error ? e.message : 'COMMAND_FAILED');
    } finally {
      setCmdBusy(false);
    }
  };

  return (
    <Panel
      title={tradeMode === 'SIMULATION' ? '参数检视与模拟执行 · SIMULATION' : '参数检视 · PREVIEW ONLY'}
      extra={
        <div className="split">
          {opportunity.observation_mode ? <LaneBadge mode={opportunity.observation_mode} /> : null}
          <span className={'status ' + (tradeMode === 'SIMULATION' ? 'available' : 'stale')}>
            {tradeMode === 'SIMULATION' ? 'SIMULATION SANDBOX' : 'TRADE DISABLED'}
          </span>
        </div>
      }
    >
      <div className="signal">
        <b>{text(opportunity.symbol)}</b>
        <span className={opportunity.direction === 'LONG' ? 'positive' : 'negative'}>
          {text(opportunity.direction)} · {text(opportunity.market_status)}
        </span>
        {targets.length === 0 && (
          <small>动态出场模式 · 无固定 TP（强制单一 SL 止损保护）</small>
        )}
      </div>
      <div className="segments">
        <button onClick={() => setMode('quantity')} className={!fixed ? 'active' : ''}>
          数量
        </button>
        <button disabled={!accountAvailable} onClick={() => setMode('fixed')} className={fixed ? 'active' : ''}>
          Fixed-R
        </button>
      </div>
      <div className="ticket-grid">
        {fixed ? (
          <label>
            Fixed-R 比例
            <select aria-label="Fixed-R 比例" value={riskPct} onChange={(e) => setRiskPct(e.target.value)}>
              {[
                ['0.005', '0.5%'],
                ['0.01', '1%'],
                ['0.02', '2%'],
                ['0.04', '4%'],
              ].map(([v, t]) => (
                <option key={v} value={v}>
                  {t}
                </option>
              ))}
            </select>
            <input
              type="range"
              aria-label="Fixed-R slider"
              min="0"
              max="3"
              step="1"
              value={['0.005', '0.01', '0.02', '0.04'].indexOf(riskPct)}
              onChange={(e) => setRiskPct(['0.005', '0.01', '0.02', '0.04'][Number(e.target.value)])}
            />
          </label>
        ) : (
          <label>
            数量
            <input aria-label="数量" inputMode="decimal" value={quantity} onChange={(e) => setQuantity(e.target.value)} />
          </label>
        )}
        <label>
          杠杆
          <select value={leverage} onChange={(e) => setLeverage(e.target.value)}>
            {['1', '2', '3', '5', '10'].map((x) => (
              <option key={x} value={x}>
                {x}×
              </option>
            ))}
          </select>
        </label>
        <label>
          订单类型
          <select
            aria-label="订单类型"
            value={order}
            onChange={(e) => setOrder(e.target.value as 'LIMIT' | 'MARKET' | 'POST_ONLY_TTL')}
          >
            <option value="LIMIT">LIMIT</option>
            <option value="MARKET">MARKET</option>
            <option value="POST_ONLY_TTL">POST_ONLY_TTL (GTX)</option>
          </select>
        </label>
        <label>
          {isLimitLike ? '限价' : '参考价'}
          <input value={entry} inputMode="decimal" onChange={(e) => setEntry(e.target.value)} />
        </label>
        <label>
          止损 SL（强制单一保护腿）
          <input value={sl} inputMode="decimal" onChange={(e) => setSl(e.target.value)} />
        </label>
        <label>
          维持保证金率（可选）
          <input value={maintenance} inputMode="decimal" onChange={(e) => setMaintenance(e.target.value)} />
        </label>
      </div>
      {targets.map((t, i) => (
        <div className="ticket-grid target" key={i}>
          <label>
            TP{i + 1} 价格
            <input
              value={t.price}
              inputMode="decimal"
              onChange={(e) => setTargets((old) => old.map((p, j) => (i === j ? { ...p, price: e.target.value } : p)))}
            />
          </label>
          <label>
            TP{i + 1} 数量比例（0–1）
            <input
              value={t.fraction}
              inputMode="decimal"
              onChange={(e) =>
                setTargets((old) => old.map((p, j) => (i === j ? { ...p, fraction: e.target.value } : p)))
              }
            />
          </label>
          <button className="secondary" onClick={() => setTargets((old) => old.filter((_, j) => i !== j))}>
            移除 TP{i + 1}
          </button>
        </div>
      ))}
      <div className="split">
        <button
          className="secondary"
          disabled={targets.length >= 10}
          onClick={() => setTargets((old) => [...old, { price: '', fraction: old.length === 0 ? '1' : '' }])}
        >
          ＋ 添加固定 TP
        </button>
        {targets.length > 0 && (
          <button className="secondary" onClick={() => setTargets([])}>
            切换动态出场（清空 TP）
          </button>
        )}
      </div>
      <label className="check-row">
        <input
          type="checkbox"
          disabled={!accountAvailable || fixed}
          checked={fixed ? accountAvailable : useAccount && accountAvailable}
          onChange={(e) => setUseAccount(e.target.checked)}
        />
        使用已授权的账户快照
      </label>
      <button className="secondary" aria-expanded={rulesOpen} onClick={() => setRulesOpen(!rulesOpen)}>
        交易规则 · {fixture ? 'FIXTURE' : 'CLIENT_PROVIDED_UNVERIFIED'} {rulesOpen ? '⌃' : '⌄'}
      </button>
      {rulesOpen && (
        <div className="ticket-grid rules">
          {required.map((k) => (
            <label key={k}>
              {k}
              <input
                aria-label={k}
                value={rules[k]}
                inputMode="decimal"
                onChange={(e) => setRules((old) => ({ ...old, [k]: e.target.value }))}
              />
            </label>
          ))}
        </div>
      )}
      <p className="note">
        {fixture
          ? 'FIXTURE：数量 0.1 / 0.2、默认参数匹配时回放冻结 Core 离线结果；动态出场与实时计算请连接本地 API。'
          : '真实模式规则须显式提供；支持无固定 TP 的动态出场策略；所有计算由后端 Core 完成，零订单提交。'}
      </p>
      <div className="preview-output">
        <h3>后端预览结果</h3>
        <Source data={result} />
        {pending ? (
          <p role="status">等待后端预览…</p>
        ) : (
          <>
            <b className={result.valid === true ? 'positive' : 'warning'}>
              {result.valid === true ? 'VALID · 仅预览' : result.valid === false ? 'REJECTED / UNAVAILABLE' : 'UNAVAILABLE'}
            </b>
            <Fields
              rows={[
                ['费用估算', result.estimated_fee],
                [
                  '净 R:R',
                  result.estimated_net_rr === null && result.valid === true
                    ? '动态出场 (N/A)'
                    : result.estimated_net_rr,
                  result.estimated_net_rr === null && result.valid === true ? 'text' : 'decimal',
                ],
                ['出场策略', result.exit_policy_summary, 'text'],
                ['Plan SHA-256', result.plan_sha256, 'text'],
                ['规则来源', result.rules_source, 'text'],
              ]}
            />
            {list(result.legs).map((l, i) => (
              <div key={i} className="leg">
                <b>
                  {text(l.role)} · {text(l.order_type)}
                  {l.time_in_force ? ` (${text(l.time_in_force)})` : ''}
                </b>
                <Fields
                  rows={[
                    ['方向', l.side, 'text'],
                    ['数量', l.quantity],
                    ['价格', l.price],
                    ['触发价', l.stop_price],
                    ['TP 比例', l.tp_fraction],
                    ['Reduce only', typeof l.reduce_only === 'boolean' ? String(l.reduce_only) : '—', 'text'],
                    ['Algo', typeof l.is_algo === 'boolean' ? String(l.is_algo) : '—', 'text'],
                  ]}
                />
              </div>
            ))}
            {Array.isArray(result.rejection_reasons) &&
              result.rejection_reasons.map((r, i) => (
                <p className="alert" key={i}>
                  {text(r)}
                </p>
              ))}
          </>
        )}
      </div>
      {simCommandEnabled && (
        <div className="preview-output" data-testid="sim-command-panel">
          <h3>模拟执行命令 (POST /v1/commands · SIMULATION ONLY)</h3>
          <label className="check-row">
            <input
              type="checkbox"
              aria-label="显式确认模拟执行"
              checked={simConfirmed}
              onChange={(e) => setSimConfirmed(e.target.checked)}
            />
            确认在 SIMULATION 沙盒执行（自动附带 SL 保护腿；实盘通道保持锁定）
          </label>
          <div className="split">
            <button
              className="primary"
              disabled={!simConfirmed || cmdBusy || !validDecimal(entry) || !validDecimal(sl)}
              onClick={() => void dispatchSimCommand('CONFIRM')}
            >
              模拟确认执行 (CONFIRM)
            </button>
            <button
              className="secondary"
              disabled={cmdBusy}
              onClick={() => void dispatchSimCommand('SNOOZE')}
            >
              延后提醒 (SNOOZE)
            </button>
          </div>
          {cmdFeedback && (
            <p className="alert" role="status">
              {cmdFeedback}
            </p>
          )}
        </div>
      )}
    </Panel>
  );
}
