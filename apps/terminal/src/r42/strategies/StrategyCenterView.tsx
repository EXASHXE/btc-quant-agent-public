import { useState } from 'react';
import { ratioToPct, type LiveData } from '../../adapters/apiAdapter';
import { obj, sumDecimals, withinBudget, type CommandInput, type Snapshot } from '../../contracts';
import { ApiError } from '../../platform/apiClient';
import { verifyExplicitConfirmation } from '../../platform/confirmAction';
import { label } from '../labels';
import type { Service } from '../session';
import './strategies.css';

type Strategy = LiveData['ops']['strategy_catalog'][number];
type Action = Pick<CommandInput, 'command_type' | 'strategy_id' | 'target_mode' | 'allocations'>;
type Controls = { disabled: boolean; feedback: string; send: (action: Action, confirmed?: boolean) => Promise<void> };
const filters = ['全部', '运行中', '待启用', '未准入'] as const;
const blocked = (s: Strategy) => s.qualification === 'HOLD' || s.qualification === 'RETIRED';
const pct = (value: string) => value === '—' ? value : value + '%';

// Shift the decimal point as text. One extra fractional digit must never round into budget.
function weight(input: string) {
  if (!/^(?:0|[1-9]\d{0,2})(?:\.\d{1,126})?$/.test(input)) return null;
  const [whole, tail = ''] = input.split('.');
  const digits = whole.padStart(3, '0');
  return digits[0] + '.' + digits.slice(1) + tail.replace(/0+$/, '');
}

function AllocationEditor({ rows, disabled, send, feedback }: Controls & { rows: Strategy[] }) {
  const [draft, setDraft] = useState(() => Object.fromEntries(rows.map(s => [s.strategy_id, ratioToPct(s.allocation)])));
  const [confirmed, setConfirmed] = useState(false);
  const allocations: Record<string,string> = {};
  const amounts = rows.map(({strategy_id: id}) => {
    const value = weight(draft[id]);
    if (value !== null) allocations[id] = value;
    return value;
  });
  const total = sumDecimals(amounts);
  const valid = withinBudget(total);
  const percent = pct(ratioToPct(total));
  return <section className="r42-surface sc-panel sc-editor" aria-label="策略权重">
    <div className="sc-line"><h3>启用权重</h3><span className="r42-pill accent">ACTIVE</span></div>
    <p>提交后将替换组合配置。正权重策略将启用，剩余资金保留为现金。</p>
    {rows.map(({strategy_id: id}) => <label className="sc-weight" key={id}>
      <span>{id}</span>
      <input className="r42-input" inputMode="decimal" value={draft[id]} disabled={disabled}
        aria-label={id + ' 权重百分比'} onChange={e=>{
          setConfirmed(false);
          setDraft({...draft, [id]:e.target.value});
        }}/><span>%</span>
    </label>)}
    <div className="sc-line"><strong>总权重</strong><strong>{percent}</strong></div>
    <div className="sc-track"><div style={{width: valid ? percent : '100%'}} data-invalid={!valid}/></div>
    {!valid && <p role="alert">{total === null ? '请输入 0% 至 100% 的十进制权重' : '总权重超过 100%，请减少分配'}</p>}
    {rows.some(s => s.mode === 'PAUSE_NEW_ENTRIES' && /[1-9]/.test(allocations[s.strategy_id] ?? '')) &&
      <p role="alert">已暂停的策略仍有正权重，应用后将恢复开仓。</p>}
    <label className="sc-confirm"><input type="checkbox" checked={confirmed} disabled={!valid || disabled}
      onChange={e=>setConfirmed(e.target.checked)}/>确认应用模拟盘权重</label>
    <button className="r42-btn primary" disabled={disabled || !valid || !confirmed} onClick={()=>{
      setConfirmed(false);
      void send({command_type:'STRATEGY_SET_ALLOCATIONS', allocations}, confirmed);
    }}>应用组合权重</button>
    {feedback && <p role="status" className="sc-feedback">{feedback}</p>}
  </section>;
}

function StrategyCard({ row, disabled, shadowDisabled, send, feedback }: Controls & { row: Strategy; shadowDisabled: boolean }) {
  const [confirm, setConfirm] = useState(false);
  const {strategy_id: id, qualification, mode, dev} = row;
  const locked = disabled || qualification !== 'QUALIFIED';
  const shadowLocked = shadowDisabled || qualification !== 'QUALIFIED';
  const shadow = mode === 'SHADOW';
  const exposed = mode === 'ACTIVE' || mode === 'PAUSE_NEW_ENTRIES';
  const target = (target_mode: CommandInput['target_mode']) => {
    setConfirm(false);
    void send({command_type:'STRATEGY_SET_MODE', strategy_id:id, target_mode}, target_mode === 'FLATTEN_AND_PAUSE' && confirm);
  };
  return <article className="r42-surface sc-panel" aria-label={id}>
    <div className="sc-line"><h3>{id}</h3><span className="r42-muted-xs">v{row.strategy_version}</span></div>
    <div className="sc-badges">
      <span className={'r42-pill ' + (blocked(row) ? 'warn' : 'accent')}>{blocked(row) ? '未准入 · ' : ''}{qualification}</span>
      <span className={'r42-pill ' + (mode === 'ACTIVE' ? 'long' : 'muted')}>{mode}</span>
      {mode === 'ACTIVE' && <strong>{pct(ratioToPct(row.allocation))}</strong>}
    </div>
    <div className="sc-benchmark">
      <small>DEV 历史参考 · $5,000</small>
      <dl className="sc-metrics">
        <div><dt>净收益率</dt><dd>{pct(dev.net)}</dd></div>
        <div><dt>Sharpe</dt><dd>{dev.sharpe}</dd></div>
        <div><dt>PeakDD</dt><dd>{pct(dev.drawdown)}</dd></div>
      </dl>
    </div>
    {(row.shadow !== '—' || row.live !== '—') && <p>前向归因
      {row.shadow !== '—' && ' · Shadow ' + pct(row.shadow)}
      {row.live !== '—' && ' · Live ' + pct(row.live)}</p>}
    {qualification !== 'QUALIFIED' && <p>{blocked(row) ? '未获运行准入，仅可查看' : '待资格审核，仅可查看'}</p>}
    {!exposed ? <button className="r42-btn subtle sm" disabled={shadowLocked}
      onClick={()=>target(shadow ? 'INACTIVE' : 'SHADOW')}>{shadow ? '退出 Shadow 赛马' : '加入 Shadow 赛马'}</button> :
      <>
        <p>暂停新开仓，继续保护与管理已有持仓</p>
        <button className="r42-btn subtle sm" disabled={locked || mode === 'PAUSE_NEW_ENTRIES'}
          onClick={()=>target('PAUSE_NEW_ENTRIES')}>暂停新开仓</button>
        <label className="sc-confirm"><input type="checkbox" checked={confirm} disabled={locked}
          onChange={e=>setConfirm(e.target.checked)}/>确认平掉该策略全部持仓并暂停</label>
        <button className="r42-btn danger-soft sm" disabled={!confirm || locked}
          onClick={()=>target('FLATTEN_AND_PAUSE')}>平仓并暂停</button>
      </>}
    {feedback && <p role="status" className="sc-feedback">{feedback}</p>}
  </article>;
}

function receipt(snapshot: Snapshot, flatten: boolean) {
  const result = obj(snapshot.result);
  const states = [snapshot.command_status, snapshot.status, result.status];
  if (result.accepted === false || snapshot.accepted === false ||
    states.some(s => s === 'REJECTED' || s === 'FAILED' || s === 'ERROR')) return '执行失败';
  if (states.some(s => s === 'PENDING' || s === 'QUEUED_FOR_WORKER')) {
    return flatten ? '已受理 / 等待平仓回执' : '已受理 / 等待执行回执';
  }
  if (result.accepted !== true && snapshot.accepted !== true) return '执行失败';
  return '已受理，请以服务端最新状态为准';
}

export default function StrategyCenterView({service}: {service: Service}) {
  const {strategy_catalog: rows, strategy_writable, shadow_writable, reload_required} = service.data.ops;
  const [filter,setFilter] = useState<typeof filters[number]>('全部');
  const [busy,setBusy] = useState(false);
  const [feedback,setFeedback] = useState('');
  const [subject,setSubject] = useState<string>();
  const qualified = rows.filter(s => s.qualification === 'QUALIFIED');
  const active = rows.filter(s => s.mode === 'ACTIVE');
  const total = sumDecimals(active.map(s=>s.allocation));
  const activeWritable = service.mode === 'SIMULATION' && strategy_writable;
  const shadowWritable = (service.mode === 'DISABLED' || service.mode === 'SIMULATION' || service.mode === 'LIVE_PILOT') && shadow_writable;
  const visible = rows.filter(s => filter === '全部' || (blocked(s) ? filter === '未准入'
    : s.mode === 'INACTIVE' ? filter === '待启用' : filter === '运行中'));
  async function send(action: Action, confirmed = false) {
    const isShadowToggle = action.command_type === 'STRATEGY_SET_MODE' &&
      (action.target_mode === 'SHADOW' || action.target_mode === 'INACTIVE');
    const permitted = isShadowToggle ? shadowWritable : activeWritable;
    if (!permitted || busy || !service.client) return;
    const guard = verifyExplicitConfirmation({commandType:action.command_type, targetMode:action.target_mode,
      explicitlyConfirmed:confirmed, summary:action.strategy_id ?? '策略组合'});
    if (!guard.confirmed) return;
    setSubject(action.strategy_id);
    setBusy(true);
    setFeedback('正在提交…');
    try {
      const response = await service.client.submitCommand({...action, idempotency_key:guard.idempotencyKey,
        ...(confirmed && {confirm:true})});
      setFeedback(receipt(response, action.target_mode === 'FLATTEN_AND_PAUSE'));
      service.refresh();
    } catch (err) { setFeedback(err instanceof ApiError && err.status >= 400 && err.status < 500 ? '执行失败' : '未确认执行结果，请刷新核对'); }
    finally { setBusy(false); }
  }
  const controls = { disabled: !activeWritable || busy, shadowDisabled: !shadowWritable || busy, send };
  return <div className="sc-center r42-stack">
    <dl className="r42-surface sc-metrics sc-overview">
      <div><dt>候选策略</dt><dd>{rows.length}</dd></div>
      <div><dt>Shadow 赛马</dt><dd>{rows.filter(s=>s.mode === 'SHADOW').length}</dd></div>
      <div><dt>ACTIVE 权重</dt><dd>{pct(ratioToPct(total))}</dd></div>
      <div><dt>交易模式</dt><dd><span className="r42-pill accent">{label(service.mode,'未连接')}</span></dd></div>
    </dl>
    {reload_required && <section className="r42-surface sc-panel" role="status" data-testid="reload-required-banner">
      <strong>组合配置已保存，待重启生效</strong>
      <p>新的策略启用权重已原子落盘，将在下一次服务重启或版本升级时完成因果预热并生效。</p>
    </section>}
    {!activeWritable && <p>{service.mode !== 'SIMULATION' ? (shadowWritable ? '仅模拟盘可调整启用权重与暂停平仓，Shadow 赛马可随时切换' : '仅模拟盘可调整策略，当前只读') : '服务端未提供可用的策略目录，当前只读'}</p>}
    <div className="sc-board">
      <div className="r42-stack">
        <div className="sc-filters" role="group" aria-label="策略筛选">
          {filters.map(f=><button className="r42-btn sm" key={f} aria-pressed={filter===f} onClick={()=>setFilter(f)}>{f}</button>)}
        </div>
        <div className="sc-cards">
          {visible.map(row=><StrategyCard key={[row.strategy_id,row.strategy_version,row.qualification,row.mode,activeWritable,shadowWritable].join('/')}
            row={row} {...controls} feedback={subject === row.strategy_id ? feedback : ''}/>)}
        </div>
        {!visible.length && <p>暂无匹配策略</p>}
      </div>
      {qualified.length > 0 && <AllocationEditor rows={qualified} {...controls} feedback={subject === undefined ? feedback : ''}
        key={JSON.stringify([activeWritable,...qualified.map(s=>[s.strategy_id,s.strategy_version,s.allocation,s.mode])])}/>}
    </div>
  </div>;
}
