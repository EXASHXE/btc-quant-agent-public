import { useEffect, useState } from 'react';
import { LocalNotifications } from '@capacitor/local-notifications';
import { obj } from '../contracts';
import { probeApiHealth } from '../platform/apiClient';
import { verifyExplicitConfirmation } from '../platform/confirmAction';
import { isNativeCapacitor } from '../platform/secureStorage';
import type { ThemePref, PositionLayoutMode } from './helpers';
import { IconClose } from './Icons';
import { label } from './labels';
import { push, type Service } from './session';
import { OPPORTUNITIES } from '../data/fixtures';
import { App } from '@capacitor/app';
import { version as webVersion } from '../../package.json';

const commands = ['ARM_KILL_SWITCH','DISARM_KILL_SWITCH','TRIGGER_RECONCILE'] as const;
export function SettingsSheet({service, mobile, close, theme, setTheme, texture, setTexture, hidden,
  setHidden, layout, setLayout, interval, setInterval, openEpisode}: {
  service:Service; mobile:boolean; close:()=>void; theme:ThemePref; setTheme:(v:ThemePref)=>void;
  texture:string; setTexture:(v:string)=>void; hidden:boolean; setHidden:(v:boolean)=>void;
  layout:PositionLayoutMode; setLayout:(v:PositionLayoutMode)=>void; interval:number;
  setInterval:(v:number)=>void; openEpisode:(id:string)=>void;
}) {
  const {client,base,mode,status,cursor,change,data,refresh} = service;
  const [live,setLive] = useState(!!base);
  const [url,setUrl] = useState(base || 'http://127.0.0.1:8765');
  const [token,setToken] = useState('');
  const [message,setMessage] = useState('');
  const [busy,setBusy] = useState(false);
  const [version,setVersion] = useState(webVersion);
  const [permission,setPermission] = useState(push.permissionStatus());
  const [confirmed,setConfirmed] = useState(false);
  const [feedback,setFeedback] = useState('');
  const [command,setCommand] = useState<typeof commands[number]>(commands[0]);
  const [diagnostics,setDiagnostics] = useState(false);
  const simulation = !!client && mode === 'SIMULATION';
  useEffect(() => {
    if (isNativeCapacitor()) void App.getInfo().then(info => setVersion(info.version)).catch(() => {});
    if (isNativeCapacitor()) void LocalNotifications.checkPermissions()
      .then(p => setPermission(p.display)).catch(() => setPermission('UNKNOWN'));
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    const escape = (e:KeyboardEvent) => { if (e.key === 'Escape') close(); };
    window.addEventListener('keydown',escape);
    return () => {document.body.style.overflow = previous; window.removeEventListener('keydown',escape);};
  },[close]);
  useEffect(() => { setConfirmed(false); setFeedback(''); }, [client,mode]);
  async function connection(action:'test'|'connect'|'disconnect') {
    setBusy(true);
    setMessage('');
    try {
      if (action === 'disconnect') {
        await change(null,'');
        setLive(false);
        setToken('');
        setMessage('已切换至演示数据');
        return;
      }
      const probe = await probeApiHealth(url,token);
      if (!probe.ok) { setMessage(probe.reason); return; }
      if (action === 'connect') {
        if (probe.auth_mode === 'BEARER_TOKEN' && !token.trim()) { setMessage('请输入访问口令'); return; }
        await change(url,token);
        setToken('');
      }
      setMessage(`服务${label(probe.liveness)} · ${probe.latency_ms} ms · ${label(probe.trade_mode)} · ${label(probe.auth_mode)}`);
    } catch { setMessage('连接设置失败，请检查访问口令和本机存储'); }
    finally { setBusy(false); }
  }
  async function submit() {
    if (!simulation || !confirmed || busy) return;
    const guard = verifyExplicitConfirmation({commandType:command,summary:label(command),explicitlyConfirmed:confirmed});
    if (!guard.confirmed) return;
    setConfirmed(false);
    setBusy(true);
    try {
      const res = await client.submitCommand({command_type:command,confirm:true,idempotency_key:guard.idempotencyKey});
      setFeedback(obj(res.result).accepted === true ? '指令已受理' : '指令未获确认');
      refresh();
    } catch { setFeedback('未能确认结果，请核对服务状态'); }
    finally { setBusy(false); }
  }
  const example = (client ? data.opportunities : OPPORTUNITIES)[0]?.episode_id;
  return <div className={`r42-overlay ${mobile?'is-sheet':'is-drawer'}`} role="dialog" aria-modal="true" aria-label="设置"
    onClick={e => {if (e.target === e.currentTarget) close();}}>
    <div className={mobile?'r42-sheet-panel r42-settings':'r42-drawer-panel r42-settings'}>
      {mobile && <div className="r42-sheet-handle"/>}
      <header className="r42-drawer-head"><strong>设置</strong><button autoFocus className="r42-icon-btn" onClick={close} aria-label="关闭设置"><IconClose/></button></header>
      <div className="r42-drawer-body">
        <section><h3>连接与数据源</h3>
          <div className="r42-segmented">
            <button disabled={busy} className={!live?'active':''} onClick={() => base ? void connection('disconnect') : setLive(false)}>演示数据</button>
            <button disabled={busy} className={live?'active':''} onClick={() => setLive(true)}>实时服务</button>
          </div>
          {live && <>
            <label>服务地址<input className="r42-input" type="url" autoCapitalize="none" disabled={busy} value={url} onChange={e=>{setUrl(e.target.value); setMessage('');}}/></label>
            <label>访问口令（可选，本机可留空）<input className="r42-input" type="password" autoComplete="off" disabled={busy} value={token} onChange={e=>{setToken(e.target.value); setMessage('');}}/></label>
            <div className="r42-settings-actions">
              <button className="r42-btn subtle" disabled={busy} onClick={()=>connection('test')}>测试连接</button>
              <button className="r42-btn primary" disabled={busy} onClick={()=>connection('connect')}>连接服务</button>
              {base && <button className="r42-btn ghost" disabled={busy} onClick={()=>connection('disconnect')}>断开</button>}
            </div>
          </>}
          {message && <p role="status">{message}</p>}
        </section>
        <section><h3>外观与偏好</h3>
          <label>主题<select className="r42-input" value={theme} onChange={e=>setTheme(e.target.value as ThemePref)}>
            <option value="ouroboros">暗玉</option><option value="ancient">远古</option><option value="ancient-light">晨光</option><option value="system">跟随系统</option>
          </select></label>
          <label>底纹浓度<select className="r42-input" value={texture} onChange={e=>setTexture(e.target.value)}>
            <option value="standard">标准</option><option value="vivid">浓郁</option><option value="off">关闭</option>
          </select></label>
          <label>默认隐藏金额<input type="checkbox" checked={hidden} onChange={e=>setHidden(e.target.checked)}/></label>
          <label>持仓视图<select className="r42-input" value={layout} onChange={e=>setLayout(e.target.value as PositionLayoutMode)}>
            <option value="cards">卡片</option><option value="table">表格</option>
          </select></label>
          <label>自动刷新间隔<select className="r42-input" value={interval} onChange={e=>setInterval(Number(e.target.value))}>
            {[15,30,60,0].map(n=><option key={n} value={n}>{n?n+'秒':'手动'}</option>)}
          </select></label>
        </section>
        <section><h3>推送与模拟风控</h3>
          <p>通知权限 · {label(permission)}</p>
          {service.receiptError && <p>设备回执未获确认</p>}
          <label>风控操作<select className="r42-input" disabled={!simulation || busy} value={command} onChange={e=>{setCommand(e.target.value as typeof command);setConfirmed(false);setFeedback('');}}>
            {commands.map(c=><option key={c} value={c}>{label(c)}</option>)}
          </select></label>
          {simulation ? <label>确认在模拟盘执行{label(command)}<input type="checkbox" disabled={busy} checked={confirmed} onChange={e=>setConfirmed(e.target.checked)}/></label>
            : <p>仅在已连接的模拟盘中可用</p>}
          <button className="r42-btn danger-soft" disabled={!simulation || !confirmed || busy} onClick={submit}>{label(command)}</button>
          {feedback && <p role="status">{feedback}</p>}
        </section>
        <details onToggle={e=>setDiagnostics(e.currentTarget.open)}><summary>高级诊断</summary>
          {diagnostics && <section>
            <p>连接状态 · {client?label(status):'演示数据'}</p>
            <p>运行状态 · {label(data.health.liveness)}　交易模式 · {label(mode)}</p>
            <p>认证方式 · {label(data.health.auth_mode)}</p>
            <p>流式游标 · {cursor || '暂无数据'}</p>
            <p>应用版本 · {version}</p><p>本机地址 · {isNativeCapacitor() && base?'已保存':'未保存'}</p>
            <button className="r42-btn subtle" disabled={!example} onClick={()=>{
              const id = push.episodeFromUrl('quant://opportunity/'+encodeURIComponent(example));
              if (id) {openEpisode(id);close();}
            }}>测试应用深链</button>
          </section>}
        </details>
      </div>
    </div>
  </div>;
}
