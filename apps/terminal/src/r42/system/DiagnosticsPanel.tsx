import { OPS_SNAPSHOT } from '../../data/fixtures';
import { baseAsset, formatShortStamp } from '../helpers';
import { IconAlert, IconShield } from '../Icons';
import { label } from '../labels';
import type { DerivedAccount, OpsIncident } from '../simEngine';

export function DiagnosticsPanel({
  account,
  openIncidents,
}: {
  account: DerivedAccount;
  openIncidents: OpsIncident[];
}) {
  return (
    <section className="r42-diag-grid" aria-label="系统诊断与运行状态" data-testid="system-diagnostics-panel">
      <div className="r42-surface r42-diag-card span-2">
        <div className="r42-section-head">
          <h3>保护与风控事件</h3>
          <span className={`r42-pill ${openIncidents.length > 0 ? 'warn' : 'long'}`}>
            {openIncidents.length > 0 ? `${openIncidents.length} 项待确认` : '全部已闭环'}
          </span>
        </div>
        <div className="r42-inc-list">
          {account.active_incidents.map((inc) => (
            <div key={inc.id} className={`r42-inc-row ${inc.state.toLowerCase()}`}>
              <div className="r42-guard-row">
                {inc.state === 'OPEN' ? <IconAlert size={15} /> : <IconShield size={15} />}
                <div>
                  <div className="r42-sym-line">
                    <strong>{inc.symbol === 'SYSTEM' ? '系统' : baseAsset(inc.symbol)}</strong>
                    <span className={`r42-pill ${inc.state === 'OPEN' ? 'warn' : 'muted'} xs`}>
                      {inc.state === 'OPEN' ? '待处理' : '已恢复'}
                    </span>
                    <span className="r42-muted-xs r42-mono">{label(inc.alert_type)}</span>
                  </div>
                  <p className="r42-row-sub" style={{ marginTop: 3 }}>
                    {inc.summary}
                  </p>
                </div>
              </div>
              <span className="r42-muted-xs r42-num">{formatShortStamp(inc.last_seen_ms)}</span>
            </div>
          ))}
        </div>
      </div>

      <div className="r42-surface r42-diag-card">
        <div className="r42-section-head">
          <h3>运行边界与安全闸门</h3>
          <span className="r42-sub-tag">只读锁定</span>
        </div>
        <div className="r42-ledger-kv compact r42-mono">
          {OPS_SNAPSHOT.gates.map((g) => (
            <div key={g.key}>
              <span>{label(g.key)}</span>
              <strong>{label(g.value)}</strong>
            </div>
          ))}
        </div>
      </div>

      <div className="r42-surface r42-diag-card">
        <div className="r42-section-head">
          <h3>采集守护与链路心跳</h3>
          <span className="r42-pill long xs">正常</span>
        </div>
        <div className="r42-ledger-kv compact r42-num">
          <div>
            <span>行情扫描</span>
            <strong>
              {label(OPS_SNAPSHOT.radar.tick_state)} · {OPS_SNAPSHOT.radar.cycles} 周期
            </strong>
          </div>
          <div>
            <span>保护核验</span>
            <strong>
              {openIncidents.length > 0 ? `${openIncidents.length} 项待处理` : '已保护'} ·{' '}
              {OPS_SNAPSHOT.guardian.cycles} 周期
            </strong>
          </div>
          <div>
            <span>网络传输抖动 (近一小时)</span>
            <strong>
              {OPS_SNAPSHOT.transport.failures} / {OPS_SNAPSHOT.transport.runs} (
              {(Number(OPS_SNAPSHOT.transport.wire_failure_rate) * 100).toFixed(1)}%)
            </strong>
          </div>
          <div>
            <span>AI 服务</span>
            <strong className="r42-warn-text">暂未连接</strong>
          </div>
        </div>
      </div>

      <div className="r42-surface-quiet r42-diag-card">
        <div className="r42-section-head">
          <h3>已注册只读投研工具 ({OPS_SNAPSHOT.ai_option_c.tools_registered.length})</h3>
        </div>
        <div className="r42-tag-cloud r42-mono">
          {OPS_SNAPSHOT.ai_option_c.tools_registered.map((tool) => (
            <span key={tool} className="r42-sub-tag">
              {label(tool)}
            </span>
          ))}
        </div>
        <p className="r42-muted-xs" style={{ marginTop: 10 }}>
          {OPS_SNAPSHOT.ai_option_c.reason}
        </p>
      </div>

      <div className="r42-surface-quiet r42-diag-card">
        <div className="r42-section-head">
          <h3>本地持久化存储 ({OPS_SNAPSHOT.databases.length})</h3>
        </div>
        <div className="r42-ledger-kv compact r42-mono">
          {OPS_SNAPSHOT.databases.map((db) => (
            <div key={db.name}>
              <span>{label(db.name)}</span>
              <strong>
                {db.mode.startsWith('RO') ? '只读' : '可读写'} · {db.size_kb} 千字节
              </strong>
            </div>
          ))}
        </div>
      </div>
    </section>
  );
}
