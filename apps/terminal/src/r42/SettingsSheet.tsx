import { useCallback, useEffect, useState } from 'react';
import { LocalNotifications } from '@capacitor/local-notifications';
import { obj } from '../contracts';
import { parsePairingUri } from '../platform/pairing';
import { exchangePairingCode, probeApiHealth } from '../platform/apiClient';
import { verifyExplicitConfirmation } from '../platform/confirmAction';
import {
  type UnifiedPushDistributor,
  type UnifiedPushRegistrationStatus,
} from '../platform/pushClient';
import { isNativeCapacitor } from '../platform/secureStorage';
import type { ThemePref, PositionLayoutMode } from './helpers';
import { IconClose } from './Icons';
import { label } from './labels';
import { push, type Service } from './session';
import { App } from '@capacitor/app';
import { version as webVersion } from '../../package.json';

const demoExample = import.meta.env.DEV ? (await import('../data/fixtures')).OPPORTUNITIES[0]?.episode_id : undefined;

const commands = ['ARM_KILL_SWITCH','DISARM_KILL_SWITCH','TRIGGER_RECONCILE'] as const;

function pushChannelStatusLabel(status: string, nativePlatform: boolean): string {
  if (!nativePlatform || status === 'UNSUPPORTED') return '仅安卓端可用';
  if (status === 'REGISTERED') return '已注册';
  if (status === 'PENDING') return '注册请求已发出';
  if (status === 'REGISTRATION_FAILED') return '注册失败';
  return '未注册';
}

function pushErrorLabel(reason: string | null): string {
  if (!reason) return '';
  if (reason.includes('NO_DISTRIBUTOR')) return '未发现可用分发器，请先安装推送分发应用';
  if (reason.includes('INVALID_PUSH_ENDPOINT')) return '推送端点不合法，仅允许私有加密或本机回环地址';
  return '通道注册未完成，请检查分发器状态';
}

export function SettingsSheet({service, mobile, close, theme, setTheme, texture, setTexture, hidden,
  setHidden, layout, setLayout, interval, setInterval, openEpisode}: {
  service:Service; mobile:boolean; close:()=>void; theme:ThemePref; setTheme:(v:ThemePref)=>void;
  texture:string; setTexture:(v:string)=>void; hidden:boolean; setHidden:(v:boolean)=>void;
  layout:PositionLayoutMode; setLayout:(v:PositionLayoutMode)=>void; interval:number;
  setInterval:(v:number)=>void; openEpisode:(id:string)=>void;
}) {
  const {client,base,mode,status,cursor,change,data,refresh} = service;
  const nativePlatform = isNativeCapacitor();
  const [live,setLive] = useState(!import.meta.env.DEV || !!base);
  const [url,setUrl] = useState(base || 'http://127.0.0.1:8765');
  const [token,setToken] = useState('');
  const [pairing,setPairing] = useState('');
  const [message,setMessage] = useState('');
  const [busy,setBusy] = useState(false);
  const [version,setVersion] = useState(webVersion);
  const [permission,setPermission] = useState(push.permissionStatus());
  const [distributors,setDistributors] = useState<UnifiedPushDistributor[]>([]);
  const [selectedDistributor,setSelectedDistributor] = useState('');
  const [pushStatus,setPushStatus] = useState<UnifiedPushRegistrationStatus | null>(null);
  const [pushFeedback,setPushFeedback] = useState('');
  const [pushBusy,setPushBusy] = useState(false);
  const [confirmed,setConfirmed] = useState(false);
  const [feedback,setFeedback] = useState('');
  const [command,setCommand] = useState<typeof commands[number]>(commands[0]);
  const [diagnostics,setDiagnostics] = useState(false);
  const simulation = !!client && mode === 'SIMULATION';

  const loadPushState = useCallback(async () => {
    try {
      const [dists, reg] = await Promise.all([
        push.getDistributors(),
        push.getRegistrationStatus(),
      ]);
      setDistributors(dists);
      setPushStatus(reg);
      if (nativePlatform) {
        setPermission(reg.permission_granted ? 'granted' : 'denied');
      }
      setSelectedDistributor(prev => {
        if (prev && dists.some(d => d.packageName === prev)) return prev;
        if (reg.distributor && dists.some(d => d.packageName === reg.distributor)) return reg.distributor;
        return dists[0]?.packageName ?? '';
      });
    } catch {
      /* keep prior state */
    }
  }, [nativePlatform]);

  useEffect(() => {
    if (nativePlatform) void App.getInfo().then(info => setVersion(info.version)).catch(() => {});
    if (nativePlatform) void LocalNotifications.checkPermissions()
      .then(p => setPermission(p.display)).catch(() => setPermission('UNKNOWN'));
    void loadPushState();
    const offLifecycle = push.subscribeLifecycle?.({
      onEndpointUpdated: () => {
        setPushFeedback('推送端点已更新并同步');
        void loadPushState();
      },
      onRegistrationFailed: (ev) => {
        setPushFeedback(pushErrorLabel(ev.reason));
        void loadPushState();
      },
      onUnregistered: () => {
        setPushFeedback('已注销统一推送通道');
        void loadPushState();
      },
    });
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    const escape = (e:KeyboardEvent) => { if (e.key === 'Escape') close(); };
    window.addEventListener('keydown',escape);
    return () => {
      offLifecycle?.();
      document.body.style.overflow = previous;
      window.removeEventListener('keydown',escape);
    };
  },[close, loadPushState, nativePlatform]);
  useEffect(() => { setConfirmed(false); setFeedback(''); }, [client,mode]);

  async function handlePushRegister() {
    if (!nativePlatform || pushBusy) return;
    setPushBusy(true);
    setPushFeedback('');
    try {
      const res = await push.register(selectedDistributor || undefined);
      setPushFeedback(res.status === 'PENDING' ? '已向分发器发起注册，等待端点回传' : '注册状态已刷新');
      await loadPushState();
    } catch (e) {
      setPushFeedback(pushErrorLabel(e instanceof Error ? e.message : null));
    } finally {
      setPushBusy(false);
    }
  }

  async function handlePushUnregister() {
    if (!nativePlatform || pushBusy) return;
    setPushBusy(true);
    setPushFeedback('');
    try {
      await push.unregister();
      setPushFeedback('已注销统一推送通道');
      await loadPushState();
    } catch {
      setPushFeedback('注销推送通道失败，请稍后重试');
    } finally {
      setPushBusy(false);
    }
  }

  async function handleReconcilePending() {
    if (pushBusy) return;
    setPushBusy(true);
    setPushFeedback('');
    try {
      const res = await push.reconcilePendingReceipts();
      if (client) refresh();
      await loadPushState();
      if (!nativePlatform) {
        setPushFeedback(client ? '已刷新服务端告警列表' : import.meta.env.DEV ? '当前为演示模式，重启补查仅在连接服务或安卓端生效' : '请先连接服务');
      } else if (res.pending_reconcile_count > 0) {
        setPushFeedback(`已触发重启补查，仍有 ${res.pending_reconcile_count} 条待核对记录`);
      } else {
        setPushFeedback('已触发重启补查，暂无待核对回执');
      }
    } catch {
      setPushFeedback('补查遗漏告警失败，请检查网络连接');
    } finally {
      setPushBusy(false);
    }
  }

  async function pair() {
    if (busy) return;
    setPairing('');
    setToken('');
    let parsed;
    try {
      parsed = parsePairingUri(pairing);
    } catch {
      setMessage('配对链接无效，请粘贴不含访问口令的完整配对链接');
      return;
    }
    setLive(true);
    setUrl(parsed.base_url);
    if (parsed.mode === 'single-owner') {
      setMessage('单人离线配对，请通过可信渠道获取访问口令并手动输入');
      return;
    }
    setBusy(true);
    setMessage('正在验证配对码…');
    try {
      const result = await exchangePairingCode(parsed.base_url, parsed.code);
      if (!result.ok) { setMessage(result.reason); return; }
      const probe = await probeApiHealth(parsed.base_url, result.token);
      if (!probe.ok) { setMessage(probe.reason); return; }
      await change(parsed.base_url, result.token);
      setMessage('配对成功，已连接实时服务');
    } catch { setMessage('配对失败，请检查本机安全存储'); }
    finally { setBusy(false); }
  }

  async function connection(action:'test'|'connect'|'disconnect') {
    setBusy(true);
    setMessage('');
    try {
      if (action === 'disconnect') {
        await change(null,'');
        setLive(!import.meta.env.DEV);
        setToken('');
        setMessage(import.meta.env.DEV ? '已切换至演示数据' : '已断开');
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
  const example = client ? data.opportunities[0]?.episode_id : demoExample;
  const channelState = pushStatus?.status ?? (nativePlatform ? 'UNREGISTERED' : 'UNSUPPORTED');
  return <div className={`r42-overlay ${mobile?'is-sheet':'is-drawer'}`} role="dialog" aria-modal="true" aria-label="设置"
    onClick={e => {if (e.target === e.currentTarget) close();}}>
    <div className={mobile?'r42-sheet-panel r42-settings':'r42-drawer-panel r42-settings'}>
      {mobile && <div className="r42-sheet-handle"/>}
      <header className="r42-drawer-head"><strong>设置</strong><button autoFocus className="r42-icon-btn" onClick={close} aria-label="关闭设置"><IconClose/></button></header>
      <div className="r42-drawer-body">
        <section><h3>连接与数据源</h3>
          <div className="r42-segmented">
            {import.meta.env.DEV && <button disabled={busy} className={!live?'active':''} onClick={() => base ? void connection('disconnect') : setLive(false)}>演示数据</button>}
            <button disabled={busy} className={live?'active':''} onClick={() => setLive(true)}>实时服务</button>
          </div>
          <label>配对码快速连接
            <input className="r42-input" type="password" autoComplete="off" disabled={busy}
              placeholder="粘贴 quant-pair://v1 配对链接" value={pairing}
              onChange={e=>{setPairing(e.target.value); setMessage('');}}/>
          </label>
          <button className="r42-btn subtle sm" disabled={busy || !pairing.trim()} onClick={pair}>解析并连接</button>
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
          <label>默认隐藏金额<input type="checkbox" className="r42-switch" checked={hidden} onChange={e=>setHidden(e.target.checked)}/></label>
          <label>持仓视图<select className="r42-input" value={layout} onChange={e=>setLayout(e.target.value as PositionLayoutMode)}>
            <option value="cards">卡片</option><option value="table">表格</option>
          </select></label>
          <label>自动刷新间隔<select className="r42-input" value={interval} onChange={e=>setInterval(Number(e.target.value))}>
            {[15,30,60,0].map(n=><option key={n} value={n}>{n?n+'秒':'手动'}</option>)}
          </select></label>
        </section>
        <section><h3>推送与模拟风控</h3>
          <p>通知权限 · {label(permission)}</p>
          <p>推送通道 · {pushChannelStatusLabel(channelState, nativePlatform)}</p>
          {pushStatus?.endpoint_redacted && <p>推送端点 · {pushStatus.endpoint_redacted}</p>}
          {pushStatus && pushStatus.pending_reconcile_count > 0 && <p>待补核对 · {pushStatus.pending_reconcile_count} 条</p>}
          {pushStatus?.last_error && <p>{pushErrorLabel(pushStatus.last_error)}</p>}
          {service.receiptError && <p>设备回执未获确认</p>}
          {nativePlatform && <label>推送分发器<select className="r42-input" disabled={pushBusy || distributors.length === 0} value={selectedDistributor}
            onChange={e=>setSelectedDistributor(e.target.value)}>
            {distributors.length === 0
              ? <option value="">未检测到分发器</option>
              : distributors.map(d=><option key={d.packageName} value={d.packageName}>{d.label}</option>)}
          </select></label>}
          <div className="r42-settings-actions">
            {nativePlatform && !pushStatus?.registered && <button className="r42-btn primary" disabled={pushBusy || distributors.length === 0} onClick={()=>void handlePushRegister()}>注册推送</button>}
            {nativePlatform && pushStatus?.registered && <button className="r42-btn ghost" disabled={pushBusy} onClick={()=>void handlePushUnregister()}>注销推送</button>}
            <button className="r42-btn subtle" disabled={pushBusy} onClick={()=>void handleReconcilePending()}>补查遗漏告警</button>
          </div>
          {pushFeedback && <p role="status">{pushFeedback}</p>}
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
            <p>连接状态 · {client?label(status):import.meta.env.DEV?'演示数据':'已断开'}</p>
            <p>运行状态 · {label(data.health.liveness)}　交易模式 · {label(mode)}</p>
            <p>认证方式 · {label(data.health.auth_mode)}</p>
            <p>流式游标 · {cursor || '暂无数据'}</p>
            <p>应用版本 · {version}</p><p>本机地址 · {nativePlatform && base?'已保存':'未保存'}</p>
            <button className="r42-btn subtle" disabled={!example} onClick={()=>{
              if (!example) return;
              const id = push.episodeFromUrl('quant://opportunity/'+encodeURIComponent(example));
              if (id) {openEpisode(id);close();}
            }}>测试应用深链</button>
          </section>}
        </details>
      </div>
    </div>
  </div>;
}
