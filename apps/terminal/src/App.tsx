import {useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {type Snapshot,type Freshness,type Connection,type SymbolName,type Frame,unavailable,episodeId,safeSymbol} from './contracts';
import {ApiClient,ApiError,validateBase,type DataClient} from './platform/apiClient';
import {MemorySecureStorage} from './platform/secureStorage';
import {FixtureClient} from './platform/fixture';
import {WebPushClient} from './platform/pushClient';
import {WebLifecycle} from './platform/appLifecycle';
import {Icon,Status} from './components/Primitives';
import {Panorama} from './features/panorama/Panorama';
import {Opportunities} from './features/trade/Opportunities';
import {Account} from './features/risk/Account';
import {Ops} from './features/ops/Ops';
type Tab='market'|'opps'|'risk'|'ops';
const tabs:{id:Tab;label:string;en:string}[]=[{id:'market',label:'市场',en:'Market'},{id:'opps',label:'机会',en:'Signals'},{id:'risk',label:'账户',en:'Portfolio'},{id:'ops',label:'系统',en:'System'}];
type State={health:Snapshot;market:Snapshot;bars:Snapshot;opps:Snapshot;detail:Snapshot;risk:Snapshot;incidents:Snapshot;ops:Snapshot};
const empty=(s:Freshness='UNAVAILABLE'):State=>({health:unavailable(s),market:unavailable(s),bars:unavailable(s),opps:unavailable(s),detail:unavailable(s),risk:unavailable(s),incidents:unavailable(s),ops:unavailable(s)});
const push=new WebPushClient();
interface Session {client:DataClient;fixture:boolean;storage:MemorySecureStorage;id:number}
const createFixture=(id=0):Session=>({client:new FixtureClient(),fixture:true,storage:new MemorySecureStorage(),id});
const errorSnapshot=(e:unknown)=>e instanceof ApiError?e.snapshot:unavailable('UNAVAILABLE','CONNECTION_OR_SCHEMA_ERROR');
function stale(s:Snapshot):Snapshot{return s.freshness_status==='AVAILABLE'?{...s,freshness_status:'STALE'}:s}
export function TerminalSession({session,onSettings,settings}:{session:Session;onSettings:()=>void;settings?:React.ReactNode}){const {client,fixture,storage}=session;
 const initial=useMemo(()=>push.episodeFromUrl(location.href),[]);const [tab,setTab]=useState<Tab>(initial?'opps':'market');const [symbol,setSymbol]=useState<SymbolName>('BTCUSDT');const [frame,setFrame]=useState<Frame>('1h');const [episode,setEpisode]=useState<string|null>(initial);const [hide,setHide]=useState(false);const [data,setData]=useState<State>(()=>empty());const [connection,setConnection]=useState<Connection>('OFFLINE');const [blocked,setBlocked]=useState(false);
 const selection=useRef({symbol,frame,episode});selection.current={symbol,frame,episode};
 const abort=useRef<AbortController|null>(null);const dead=useRef(false);const revoked=useRef(false);const serial=useRef(0);const latest=useRef<Promise<void>|null>(null);const streamAbort=useRef<AbortController|null>(null);
 const clearAuth=useCallback((s:Freshness)=>{revoked.current=true;abort.current?.abort();streamAbort.current?.abort();void storage.clear();setBlocked(true);setConnection('OFFLINE');setData(empty(s==='REVOKED'?'REVOKED':'UNAVAILABLE'))},[storage]);
 const refresh=useCallback(async()=>{if(dead.current||revoked.current)return;abort.current?.abort();const ctrl=new AbortController();abort.current=ctrl;const n=++serial.current;const current=selection.current;
 const paths:Record<keyof State,string|null>={health:'/v1/health',market:'/v1/market',bars:'/v1/bars?symbol='+encodeURIComponent(current.symbol)+'&frame='+current.frame+'&limit=160',opps:'/v1/opportunities',detail:current.episode?'/v1/opportunities/'+encodeURIComponent(current.episode):null,risk:'/v1/risk',incidents:'/v1/incidents',ops:'/v1/ops'};
 const run=async()=>{const entries=await Promise.all(Object.entries(paths).map(async([k,path])=>{try{return [k,path?await client.get(path,ctrl.signal):unavailable()] as const}catch(e){if(!ctrl.signal.aborted&&e instanceof ApiError&&e.status===401&&e.snapshot.freshness_status==='REVOKED')clearAuth('REVOKED');return [k,errorSnapshot(e)] as const}}));
 if(!ctrl.signal.aborted&&!dead.current&&!revoked.current&&n===serial.current){const next=Object.fromEntries(entries) as State;setData(next);if(!fixture&&next.health.trade_mode!==undefined&&next.health.trade_mode!=='DISABLED')clearAuth('UNAVAILABLE')}else if(!dead.current&&!revoked.current&&n!==serial.current)await latest.current;};const work=run();latest.current=work;await work
 },[client,fixture,clearAuth]);
 useEffect(()=>{dead.current=false;revoked.current=false;void refresh();const c=new AbortController();streamAbort.current=c;
 const onStatus=(s:Connection)=>{if(c.signal.aborted)return;setConnection(s);if(s==='OFFLINE')setData(old=>Object.fromEntries(Object.entries(old).map(([k,v])=>[k,stale(v)])) as State)};
 if(client instanceof ApiClient)void client.stream({status:onStatus,snapshot:refresh,changed:refresh,auth:s=>{if(!c.signal.aborted)clearAuth(s)}},c.signal).catch(()=>{if(!c.signal.aborted)onStatus('OFFLINE')});
 const lifecycle=new WebLifecycle();const off=lifecycle.onResume(()=>{void refresh()});const interval=setInterval(()=>{if(document.visibilityState==='visible')void refresh()},30000);
 return()=>{dead.current=true;c.abort();abort.current?.abort();clearInterval(interval);off()}
 },[client,refresh,clearAuth]);
 useEffect(()=>{void refresh()},[symbol,frame,episode,refresh]);
 useEffect(()=>push.subscribeLinks(id=>{setEpisode(id);setTab('opps')}),[]);
 const openEpisode=(id:string)=>{if(episodeId(id)){setEpisode(id);setTab('opps')}};
 const bars=data.bars.symbol===symbol&&data.bars.frame===frame?data.bars:unavailable(data.bars.freshness_status==='REVOKED'?'REVOKED':'UNAVAILABLE');
 const pick=(s:SymbolName)=>{if(safeSymbol(s))setSymbol(s)};
 const relevant=tab==='market'?data.market:tab==='opps'?data.opps:tab==='risk'?data.risk:data.ops;
 return <div className="terminal"><aside className="sidebar"><div className="brand"><div className="brandmark">Q<span>.</span></div><div><b>QUANT</b><small>TERMINAL / 02</small></div></div><div className="sidebar-label">WORKSPACE</div>{tabs.map(t=><button key={t.id} className={'nav-item '+(tab===t.id?'active':'')} onClick={()=>setTab(t.id)} aria-current={tab===t.id?'page':undefined}><Icon name={t.id}/><span>{t.label}<small>{t.en}</small></span></button>)}<div className="sidebar-bottom"><button className="nav-item" onClick={onSettings}><Icon name="settings"/>连接设置</button><small>LOCAL DECISION SUPPORT</small></div></aside>
 <main className="main"><header className="topbar"><div className="mobile-brand"><div className="brandmark">Q<span>.</span></div><b>QUANT</b></div><div className="desktop-title">WORKSPACE / {tabs.find(t=>t.id===tab)?.en}</div><div className="top-status"><span className={'status '+(connection==='LIVE_SSE'?'available':'stale')}>{fixture?'FIXTURE_MODE':connection}</span><Status value={relevant.freshness_status}/><button className="icon-btn" aria-label={hide?'显示金额':'隐藏金额'} onClick={()=>setHide(!hide)}><Icon name="eye"/></button><button className="icon-btn" aria-label="连接设置" onClick={onSettings}><Icon name="settings"/></button></div></header>
 <div className="modebar"><span>TRADE_MODE: DISABLED (PREVIEW ONLY)</span>{fixture?<span>示例数据 · 非实时</span>:<span>{blocked?'授权失效 · 请重新连接':connection}</span>}</div>{settings}<div className="content">
 {tab==='market'?<Panorama market={data.market} bars={bars} opps={data.opps} risk={data.risk} symbol={symbol} frame={frame} onSymbol={pick} onFrame={setFrame} onEpisode={openEpisode} onAccount={()=>setTab('risk')} hide={hide}/>:tab==='opps'?<Opportunities client={client} data={data.opps} detail={data.detail} risk={data.risk} episode={episode} onEpisode={openEpisode} fixture={fixture}/>:tab==='risk'?<Account risk={data.risk} incidents={data.incidents} fixture={fixture} hide={hide}/>:<Ops health={data.health} ops={data.ops} incidents={data.incidents} pushPermission={push.permissionStatus()}/>}
 </div><footer>QUANT 2.0 · {fixture?'FIXTURE':'READ ONLY'} · TRADE DISABLED</footer></main>
 <nav className="bottom-nav" aria-label="移动导航">{tabs.map(t=><button key={t.id} className={tab===t.id?'active':''} onClick={()=>setTab(t.id)} aria-current={tab===t.id?'page':undefined}><Icon name={t.id}/><span>{t.label}</span></button>)}</nav></div>
}
export function App(){const [session,setSession]=useState<Session>(()=>createFixture());const [open,setOpen]=useState(false);const [base,setBase]=useState(import.meta.env.VITE_API_BASE_URL||'http://127.0.0.1:8765');const [token,setToken]=useState('');const [error,setError]=useState('');const count=useRef(0);
 const fixture=()=>{void session.storage.clear();setToken('');setSession(createFixture(++count.current));setOpen(false);setError('')};
 const connect=async()=>{try{const url=validateBase(base);const storage=new MemorySecureStorage();await storage.setToken(token);const client=new ApiClient(url,storage);await session.storage.clear();setSession({client,storage,fixture:false,id:++count.current});setToken('');setOpen(false);setError('')}catch(e){setError(e instanceof Error?e.message:'CONFIG_INVALID')}};
 const disconnect=()=>{void session.storage.clear();const storage=new MemorySecureStorage();const client:DataClient={get:async()=>unavailable('UNAVAILABLE','DISCONNECTED'),preview:async()=>unavailable('UNAVAILABLE','DISCONNECTED')};setSession({client,storage,fixture:false,id:++count.current});setToken('');setOpen(false)};
 return <TerminalSession key={session.id} session={session} onSettings={()=>setOpen(!open)} settings={open?<section className="settings panel" aria-label="连接设置"><div className="split"><h2>连接设置</h2><button className="secondary" onClick={()=>{setOpen(false);setToken('')}}>关闭</button></div><p className="note">Bearer 仅存在本次页面内存。请通过私有 HTTPS 或本机 loopback 访问 API。</p><label>API_BASE_URL<input value={base} onChange={e=>setBase(e.target.value)} autoComplete="off"/></label><label>Bearer Token<input type="password" autoComplete="off" value={token} onChange={e=>setToken(e.target.value)} spellCheck={false}/></label>{error&&<p className="alert" role="alert">{error}</p>}<div className="split"><button className="primary" onClick={()=>void connect()}>连接 API</button><button className="secondary" onClick={fixture}>FIXTURE_MODE</button><button className="secondary" onClick={disconnect}>断开</button></div></section>:undefined}/>}
