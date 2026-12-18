import { useState } from 'react';
import {
  decimal,
  list,
  obj,
  sign,
  sumDecimals,
  text,
  unavailable,
  visible,
  type CommandType,
  type Snapshot,
  type TradeMode,
} from '../../contracts';
import type { DataClient } from '../../platform/apiClient';
import { verifyExplicitConfirmation } from '../../platform/confirmAction';
import { Positions } from '../../components/Positions';
import { Empty, Fields, Metric, Panel, Source } from '../../components/Primitives';

const series: Record<string, number[]> = {
  '1D': [20, 30, 26, 42, 38, 55, 46, 68, 65, 80],
  '7D': [16, 28, 24, 31, 20, 49, 42, 58, 69, 79],
  '30D': [9, 18, 12, 29, 23, 42, 34, 53, 45, 65, 60, 80],
  '90D': [8, 22, 14, 32, 27, 46, 38, 54, 69, 61, 82],
  ALL: [5, 10, 25, 19, 40, 33, 48, 58, 51, 75, 84],
};

const fixtureCalendarDays: Record<number, string> = {
  2: '+42.10',
  4: '-18.50',
  6: '+65.20',
  9: '+31.40',
  11: '-12.00',
  14: '+84.90',
  16: '+28.30',
  18: '+51.70',
};

function RealizedCalendar({ fixture, hide }: { fixture: boolean; hide: boolean }) {
  const [selectedDay, setSelectedDay] = useState<number | null>(null);
  if (!fixture) {
    return (
      <div className="empty">
        UNAVAILABLE · 历史成交、费用及每日已实现收益流水未接入；不以资产变动伪造交易收益。
      </div>
    );
  }
  const offset = 1; // 6-week reserved layout matching R4.2
  const daysInMonth = 31;
  return (
    <div className="r42-calendar" data-testid="realized-calendar">
      <div className="r42-calendar-grid" role="group" aria-label="每日已实现盈亏日历 UTC">
        {['一', '二', '三', '四', '五', '六', '日'].map((d) => (
          <div key={d} className="r42-calendar-week">
            周{d}
          </div>
        ))}
        {Array.from({ length: 42 }, (_, i) => {
          const day = i - offset + 1;
          if (day < 1 || day > daysInMonth) {
            return (
              <div
                key={i}
                className={'r42-calendar-day blank' + (i >= 35 ? ' trailing-week' : '')}
                aria-hidden="true"
              />
            );
          }
          const val = fixtureCalendarDays[day];
          if (!val) {
            return (
              <div key={i} className="r42-calendar-day">
                <span>{day}</span>
                <small>—</small>
              </div>
            );
          }
          const neg = val.startsWith('-');
          const cls =
            'r42-calendar-day ' + (hide ? '' : neg ? 'loss' : 'gain') + (selectedDay === day ? ' selected' : '');
          return (
            <button
              key={i}
              type="button"
              className={cls}
              aria-pressed={selectedDay === day}
              onClick={() => setSelectedDay((prev) => (prev === day ? null : day))}
            >
              <span>{day}</span>
              <strong className={hide ? '' : neg ? 'negative' : 'positive'}>{hide ? '••' : val}</strong>
            </button>
          );
        })}
      </div>
      <div className="r42-calendar-selection">
        {selectedDay !== null ? (
          <>
            <span>UTC 12-{String(selectedDay).padStart(2, '0')} · 示例已实现</span>
            <strong>{hide ? '••••' : `${fixtureCalendarDays[selectedDay]} USDT`}</strong>
          </>
        ) : (
          <span>选择有记录的日期查看明细（独立示例 · 非真实历史）</span>
        )}
      </div>
    </div>
  );
}

function PerformanceStage({ fixture, hide }: { fixture: boolean; hide: boolean }) {
  const [period, setPeriod] = useState('30D');
  const [metric, setMetric] = useState<'equity' | 'pnl' | 'calendar'>('equity');
  const values = series[period].map((v, i) => (metric === 'equity' ? v : Math.max(0, v - 8 + (i % 3) * 5)));
  const points = values
    .map((v, i) => [(i * 600) / (values.length - 1), 120 - v])
    .map((p) => p.join(','))
    .join(' ');

  return (
    <>
      <div className="split">
        <div className="segments" role="tablist" aria-label="收益表现指标">
          {(
            [
              ['equity', '净值曲线'],
              ['pnl', '累计净收益'],
              ['calendar', '每日已实现日历'],
            ] as const
          ).map(([v, l]) => (
            <button
              key={v}
              role="tab"
              aria-selected={metric === v}
              onClick={() => setMetric(v)}
              className={metric === v ? 'active' : ''}
            >
              {l}
            </button>
          ))}
        </div>
        <span className="muted">{fixture ? 'FIXTURE' : 'UNAVAILABLE'}</span>
      </div>
      {metric === 'calendar' ? (
        <RealizedCalendar fixture={fixture} hide={hide} />
      ) : fixture ? (
        <>
          <svg className="equity-chart" viewBox="0 0 600 130" role="img" aria-label="独立模拟收益趋势，非真实历史">
            <defs>
              <linearGradient id="equityFill" x1="0" x2="0" y1="0" y2="1">
                <stop stopColor="var(--r42-profit)" stopOpacity=".24" />
                <stop offset="1" stopColor="var(--r42-profit)" stopOpacity="0" />
              </linearGradient>
            </defs>
            {[25, 55, 85, 115].map((y) => (
              <line key={y} x1="0" x2="600" y1={y} y2={y} stroke="var(--r42-line)" strokeDasharray="4 5" />
            ))}
            <polygon points={'0,130 ' + points + ' 600,130'} fill="url(#equityFill)" />
            <polyline points={points} fill="none" stroke="var(--r42-profit)" strokeWidth="2" />
          </svg>
          <div className="segments ranges">
            {Object.keys(series).map((p) => (
              <button key={p} className={period === p ? 'active' : ''} onClick={() => setPeriod(p)}>
                {p}
              </button>
            ))}
          </div>
          <small className="note">{hide ? '金额隐藏；' : ''}独立示例曲线，非账户历史。</small>
        </>
      ) : (
        <div className="empty">UNAVAILABLE · WP-1 尚无历史收益序列；不以资产变动伪造交易收益。</div>
      )}
    </>
  );
}

export function Account({
  risk,
  execution = unavailable(),
  incidents,
  fixture,
  hide,
  tradeMode = 'DISABLED',
  client,
  onRefresh,
}: {
  risk: Snapshot;
  execution?: Snapshot;
  incidents: Snapshot;
  fixture: boolean;
  hide: boolean;
  tradeMode?: TradeMode;
  client?: DataClient;
  onRefresh?: () => Promise<void>;
}) {
  const [guardian, setGuardian] = useState(false);
  const [confirmKill, setConfirmKill] = useState(false);
  const [cmdBusy, setCmdBusy] = useState(false);
  const [cmdFeedback, setCmdFeedback] = useState('');
  const data = obj(risk.account);
  const r = obj(risk.fixed_r);
  const p = obj(risk.protection_sources);
  const dailyLoss = obj(risk.daily_loss_utilization);
  const execWs = obj(execution.worker_state);
  const riskLocks = list(risk.active_risk_locks);
  const killArmed = risk.kill_switch_armed === true || execWs.kill_switch_armed === true;
  const dailyTier = text(dailyLoss.tier ?? execWs.daily_loss_tier ?? 'D0');
  const dailyUsedNum = Number(dailyLoss.used_pct ?? execWs.daily_loss_used_pct ?? 0);
  const dailyUsedPct = Number.isFinite(dailyUsedNum) ? Math.max(0, Math.min(100, dailyUsedNum)) : 0;

  const fireRiskCommand = async (cmdType: CommandType) => {
    if (!client?.submitCommand) return;
    const highImpact = cmdType !== 'TRIGGER_RECONCILE';
    const guard = verifyExplicitConfirmation({
      commandType: cmdType,
      summary: cmdType,
      explicitlyConfirmed: highImpact ? confirmKill : true,
    });
    if (!guard.confirmed) {
      setCmdFeedback(`需先勾选安全确认: ${guard.reason}`);
      return;
    }
    setCmdBusy(true);
    setCmdFeedback('');
    try {
      const res = await client.submitCommand({
        idempotency_key: guard.idempotencyKey,
        command_type: cmdType,
        confirm: highImpact,
        reason: `terminal_${cmdType.toLowerCase()}`,
      });
      const rObj = obj(res.result);
      setCmdFeedback(
        rObj.accepted === true
          ? `已执行 ${cmdType}: ${text(rObj.status)} (${text(rObj.account_state ?? rObj.final_account_state ?? 'OK')})`
          : `命令被拒: ${text(rObj.reason ?? res.reason ?? 'REJECTED')}`
      );
      setConfirmKill(false);
      await onRefresh?.();
    } catch (e) {
      setCmdFeedback(e instanceof Error ? e.message : 'RISK_COMMAND_FAILED');
    } finally {
      setCmdBusy(false);
    }
  };
  const m = (v: unknown) => (hide ? '••••' : decimal(v));
  const pnl =
    Array.isArray(risk.positions) && list(risk.positions).length === risk.positions.length
      ? sumDecimals(list(risk.positions).map((x) => x.unrealized_pnl_usdt))
      : null;
  const budget = decimal(r.portfolio_budget_usdt);
  const remaining = decimal(r.remaining_portfolio_budget_usdt);
  const gauge =
    budget !== '—' &&
    remaining !== '—' &&
    Number.isFinite(Number(budget)) &&
    Number.isFinite(Number(remaining)) &&
    Number(budget) > 0 &&
    Number(remaining) >= 0 &&
    Number(remaining) <= Number(budget);
  const acctState = text(risk.account_state ?? (visible(risk) ? 'READY' : 'HALTED'));

  return (
    <>
      <div className="heading">
        <div>
          <span className="eyebrow">PORTFOLIO / ACCOUNT · R4.2</span>
          <h1>账户收益</h1>
        </div>
        <div className="split">
          <span className={'badge ' + (acctState === 'READY' ? 'eligible' : 'shadow')}>
            ACCOUNT: {acctState}
          </span>
          <Source data={risk} />
        </div>
      </div>
      {!visible(risk) ? (
        <Panel title="账户总览">
          <Empty data={risk} label="账户数据未授权、不可用或已锁定" />
        </Panel>
      ) : (
        <>
          <Panel
            title="账户净值"
            className="hero-surface"
            extra={<span className="muted">USDT · {list(risk.positions).length} 持仓</span>}
          >
            <div className="equity-hero">
              <div className="hero-number">{m(data.total_equity_usdt)}</div>
              <div className="pnl-hero">
                <small>持仓浮盈亏 · USDT</small>
                <strong className={hide ? '' : sign(pnl)}>{hide ? '••••' : pnl ?? 'UNAVAILABLE'}</strong>
              </div>
            </div>
            <div className="metrics-grid">
              <Metric label="可用保证金" value={m(data.available_margin_usdt)} kind="text" />
              <Metric label="总敞口" value={m(data.gross_exposure_usdt)} kind="text" />
              <Metric label="有效杠杆" value={m(data.effective_leverage)} kind="text" />
              <Metric
                label="UTC 日亏损额度"
                value={
                  dailyLoss.used_pct !== undefined && dailyLoss.used_pct !== null
                    ? `${dailyTier} · ${text(dailyLoss.used_pct)}%`
                    : text(dailyLoss.status ?? 'UNAVAILABLE')
                }
                kind="text"
              />
            </div>
          </Panel>
          <Panel
            title="风险锁、UTC 日亏损仪表盘与紧急控制 (Risk Locks & Kill Switch)"
            extra={
              <span className={'badge ' + (killArmed || dailyTier !== 'D0' ? 'critical' : 'eligible')}>
                {killArmed ? 'KILL SWITCH ARMED' : `DAILY LOSS ${dailyTier}`}
              </span>
            }
          >
            <div className="metrics-grid" data-testid="daily-loss-meter">
              <Metric label="UTC 日亏损档位" value={dailyTier} kind="text" />
              <Metric label="已用日亏损比例" value={`${text(dailyLoss.used_pct ?? '0')}%`} kind="text" />
              <Metric label="D1 限额" value={`${text(dailyLoss.limit_pct ?? '3.5')}%`} kind="text" />
              <Metric label="活跃风险锁" value={riskLocks.length} kind="text" />
            </div>
            <progress
              className="risk-gauge"
              max={100}
              value={dailyUsedPct}
              aria-label="UTC 日亏损额度使用率"
            />
            {riskLocks.length > 0 && (
              <div className="leg">
                {riskLocks.map((lock, idx) => (
                  <div className="split" key={idx}>
                    <b>{text(lock.lock_type)}</b>
                    <span>{text(lock.reason ?? lock.scope)}</span>
                  </div>
                ))}
              </div>
            )}
            {client?.submitCommand && tradeMode === 'SIMULATION' && (
              <div className="preview-output" data-testid="kill-switch-controls">
                <label className="check-row">
                  <input
                    type="checkbox"
                    aria-label="显式确认高危风控操作"
                    checked={confirmKill}
                    onChange={(e) => setConfirmKill(e.target.checked)}
                  />
                  确认执行高危风控指令 (Kill Switch / 减仓平仓)
                </label>
                <div className="split">
                  {killArmed ? (
                    <button
                      className="primary"
                      disabled={!confirmKill || cmdBusy}
                      onClick={() => void fireRiskCommand('DISARM_KILL_SWITCH')}
                    >
                      解除 Kill Switch (DISARM)
                    </button>
                  ) : (
                    <button
                      className="primary"
                      disabled={!confirmKill || cmdBusy}
                      onClick={() => void fireRiskCommand('ARM_KILL_SWITCH')}
                    >
                      触发 Kill Switch (ARM)
                    </button>
                  )}
                  <button
                    className="secondary"
                    disabled={!confirmKill || cmdBusy}
                    onClick={() => void fireRiskCommand('FLATTEN_REDUCE_ONLY')}
                  >
                    全部减仓平仓 (FLATTEN)
                  </button>
                  <button
                    className="secondary"
                    disabled={cmdBusy}
                    onClick={() => void fireRiskCommand('TRIGGER_RECONCILE')}
                  >
                    触发 EXEC-08 对账 (RECONCILE)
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
          <div className="account-grid">
            <Panel title="收益表现与日历" className="perf-main">
              <PerformanceStage fixture={fixture} hide={hide} />
            </Panel>
            <Panel title="风险预算 / 保护" className="risk-aside">
              <div>
                <Fields
                  rows={[
                    ['账户状态', acctState, 'text'],
                    ['单笔预算', m(r.per_trade_budget_usdt), 'text'],
                    ['组合预算', m(r.portfolio_budget_usdt), 'text'],
                    ['剩余预算', m(r.remaining_portfolio_budget_usdt), 'text'],
                    ['预算状态', r.remaining_budget_status, 'text'],
                  ]}
                />
                {gauge && !hide ? (
                  <progress
                    className="risk-gauge"
                    max={Number(budget)}
                    value={Number(budget) - Number(remaining)}
                    aria-label="组合预算已占用，仅可视化"
                  />
                ) : (
                  <div className="risk-gauge unknown" aria-label="组合预算占用未知" />
                )}
              </div>
              <div>
                <div className="split">
                  <span>Normal 委托保护源</span>
                  <span className={p.normal === 'OK' ? 'positive' : 'warning'}>{text(p.normal)}</span>
                </div>
                <div className="split">
                  <span>Algo 条件保护源</span>
                  <span className={p.algo === 'OK' ? 'positive' : 'warning'}>{text(p.algo)}</span>
                </div>
                <p className="note">浮盈亏由同快照逐仓十进制精确相加；覆盖范围含观察外持仓与 Normal/Algo 保护。</p>
              </div>
            </Panel>
          </div>
          <Panel title="当前持仓 · 浮盈亏">
            <Positions risk={risk} hide={hide} />
          </Panel>
        </>
      )}
      <Panel
        title="Guardian · 异常与保护状态"
        extra={
          <button className="secondary" onClick={() => setGuardian(!guardian)} aria-expanded={guardian}>
            {guardian ? '收起' : '展开'}
          </button>
        }
      >
        <Source data={incidents} />
        {guardian &&
          (visible(incidents) ? (
            list(incidents.incidents).map((i, j) => (
              <Fields
                key={j}
                rows={[
                  ['事件', i.alert_type, 'text'],
                  ['状态', i.state, 'text'],
                  ['人工确认', i.acknowledgment_status, 'text'],
                ]}
              />
            ))
          ) : (
            <Empty data={incidents} />
          ))}
      </Panel>
    </>
  );
}
