import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { adaptApi, adaptBars, endpoints } from '../src/adapters/apiAdapter';
import { unavailable, type Snapshot, type Wire } from '../src/contracts';
import { ApiClient, probeApiHealth, type StreamCallbacks } from '../src/platform/apiClient';
import { MemorySecureStorage } from '../src/platform/secureStorage';
import { R42App } from '../src/r42/R42App';
import { keys, push, storage } from '../src/r42/session';

vi.mock('@capacitor/preferences',()=>({Preferences:{get:vi.fn(),set:vi.fn()}}));
vi.mock('../src/r42/Charts',()=>({ PortfolioChart:()=>null, MarketCandleChart:()=>null, TradeDetailChart:()=>null }));
afterEach(async()=>{
  cleanup();
  localStorage.clear();
  await storage.clear();
  vi.unstubAllGlobals();
});
const forbidden = /FIXTURE_MODE|LIVE_SSE|RECONNECTING|OFFLINE|TRADE_MODE|PREVIEW ONLY|PAPER SANDBOX|AVAILABLE|UNAVAILABLE|EXCHANGE_PROTECTED|OFF-UNIVERSE|LOCAL_LOOPBACK|CAPACITOR_NATIVE|Liveness|Build pin|Auth mode|Trade mode|API_BASE_URL|Bearer Token|Deep Link|ARM_KILL_SWITCH|DISARM_KILL_SWITCH|TRIGGER_RECONCILE|PROVIDER_ACK|DEVICE_RECEIPT|HUMAN_ACTION|B2_TREND_SETUP_V1|TREND_PULLBACK|Maker|Taker|ORD-|POS-|REDUCE_ONLY_REJECTED|Layer [23]|HOLD|LOCKED|INFRA20_V1|PARTIAL_PROTECTED|UNPROTECTED|UNKNOWN|ELIGIBLE|WATCH|NO_SETUP|EXECUTABLE|SHADOW|TAKER|POST_ONLY_TTL|HYBRID|STOP_ONLY|ATTEMPTED|SIMULATION|LIVE_PILOT|REVOKED|STALE|DISABLED|[A-Z]+_[A-Z]+/;
const pure = () => expect(document.body.textContent).not.toMatch(forbidden);
const click = (id:string) => fireEvent.click(screen.getByTestId(id));
function settings() {
  fireEvent.click(document.querySelector('.r42-topbar [aria-label="设置"]')!);
  return within(screen.getByRole('dialog',{name:'设置'}));
}
const base = 'http://127.0.0.1:8765';
const snap = (fields:Wire={}):Snapshot => ({...unavailable('AVAILABLE'),as_of_ms:1,...fields});
const health = snap({liveness:'OK',auth_mode:'LOCAL_LOOPBACK',trade_mode:'SIMULATION'});
const rules = {tick_size:'0.1',step_size:'0.01',min_qty:'0.01',max_qty:'10',min_price:'0',max_price:'0',
  min_notional:'5',taker_fee_rate:'0.0005',maker_fee_rate:'0.0002'};
const opportunity = {episode_id:'ep-test',revision:2,symbol:'BTCUSDT',strategy_id:'B2_TREND_SETUP_V1',family:'TREND_PULLBACK',
  direction:'LONG',market_status:'ELIGIBLE',geometry:{entry_price:'98001.00',hard_stop:'96500',targets:[]},
  execution_hint:{profile:'POST_ONLY_TTL',ttl_ms:45000},rules};
const risk = snap({account:{total_equity_usdt:'1000.0000000001'},positions:[
  {symbol:'BTCUSDT',position_qty:'0.123456789000001',side:'LONG',protection_status:'EXCHANGE_PROTECTED'},
  {symbol:'XRPUSDT',position_qty:'375',side:'SHORT',protection_status:'UNKNOWN',off_universe:true},
]});
function server(overrides:Record<string,Snapshot>={}) {
  const responses:Record<string,Snapshot> = { health,risk,opportunities:snap({opportunities:[opportunity]}),
    notifications:snap({notifications:[{dedupe_key:'d1',revision:2,latest_state:'PROVIDER_ACK'}]}),
    commands:snap({result:{accepted:true}}),'trade/preview':snap({valid:true,estimated_fee:'0.1234567890001'}),
    ...overrides };
  const events = vi.fn(async (input:string, init:RequestInit)=>{
    const path = input.split('/v1/')[1];
    if (path==='events') return new Promise<Response>((_,reject)=>init.signal?.addEventListener('abort',()=>reject(Error())));
    if (path==='ai/runs') return new Response('event: token\ndata: {"delta":"当前状态 EXCHANGE_PROTECTED"}\n\nevent: run_completed\ndata: '+JSON.stringify(snap())+'\n\n',
      {headers:{'content-type':'text/event-stream'}});
    if (path==='notifications/receipt') return Response.json(unavailable('UNAVAILABLE','RECEIPT_ORDER'),{status:409});
    return Response.json(responses[path] ?? unavailable());
  });
  vi.stubGlobal('fetch',events);
  return (path:string)=>events.mock.calls.filter(([url])=>url.includes('/v1/'+path)).map(([,init])=>init.body?JSON.parse(String(init.body)):true);
}

describe('Chinese rendering and preferences',()=>{
  it('checks every tab, demo details, action sheet, system diagnostics and collapsed settings',()=>{
    const fetcher = vi.fn();
    vi.stubGlobal('fetch',fetcher);
    render(<R42App/>);
    expect(document.documentElement.dataset.theme).toBe('ouroboros');
    pure();
    expect(screen.getByTestId('currency-USDT')).toBeTruthy();
    expect(screen.getByTestId('currency-CNY')).toBeTruthy();
    expect(screen.getByTestId('currency-BTC')).toBeTruthy();
    expect(screen.queryByTestId('currency-USD')).toBeNull();
    expect(document.body.textContent).toContain('XRP');
    expect(document.body.textContent).not.toContain('瑞波币');
    expect(document.body.textContent).toContain('1R');
    expect(document.body.textContent).toContain('4x');
    click('currency-CNY');
    expect(screen.getByTestId('total-equity-value').textContent).toContain('CNY');
    expect(screen.getByTestId('total-equity-value').textContent).toContain('180,238');
    click('currency-USDT');
    click('curve-tab-daily_realized');
    fireEvent.click(screen.getAllByTestId('calendar-value')[0]);
    expect(screen.getByTestId('calendar-selected-detail')).toBeTruthy();
    for (const [tab, prefix, close] of [
      ['open_orders','open-order-row-','关闭委托详情'],
      ['order_history','history-order-row-','关闭委托详情'],
      ['fills','fill-row-','关闭成交详情'],
    ]) {
      click('ledger-tab-'+tab);pure();
      const rows = document.querySelectorAll('[data-testid^="'+prefix+'"]');
      expect(rows.length).toBeGreaterThan(0);
      for (const row of rows) {
        fireEvent.click(row);pure();
        fireEvent.click(screen.getByLabelText(close));
      }
    }
    click('ledger-tab-positions');
    click('pos-row-BTCUSDT');pure();
    click('detail-close-btn');
    click('btn-close-BTCUSDT');pure();
    expect(screen.getByTestId('action-sheet')).toBeTruthy();
    fireEvent.click(screen.getByLabelText('关闭操作面板'));
    for (const tab of ['market','opportunities','system']) {click('nav-'+tab);pure();}
    click('sys-tab-diagnostics');pure();
    const sheet = settings();
    expect(sheet.queryByText(/流式游标/)).toBeNull();
    expect(sheet.getByRole('button',{name:'紧急停机'}).hasAttribute('disabled')).toBe(true);
    pure();
    expect(fetcher).not.toHaveBeenCalled();
  });
  it('persists theme, texture, hidden balances, position layout and refresh preference',()=>{
    const app = render(<R42App/>);
    const sheet = settings();
    const change = (name:string,value:string)=>fireEvent.change(sheet.getByLabelText(name),{target:{value}});
    change('主题','ancient-light');change('底纹浓度','vivid');change('持仓视图','table');change('自动刷新间隔','0');
    fireEvent.click(sheet.getByLabelText('默认隐藏金额'));
    expect(localStorage.getItem(keys.interval)).toBe('0');
    app.unmount();
    render(<R42App/>);
    expect(document.documentElement.dataset.theme).toBe('ancient-light');
    expect(document.documentElement.dataset.textureMode).toBe('vivid');
    expect(screen.getByTestId('positions-table')).toBeTruthy();
    expect(screen.getByTestId('total-equity-value').textContent).toContain('••');
    click('theme-ancient');
    expect(localStorage.getItem(keys.theme)).toBe('ancient');
  });
});

describe('service adapter',()=>{
  it('preserves exact decimals, protection, executions, market quotes, opportunities and heartbeats',()=>{
    const data = adaptApi({risk,execution:snap({worker_state:{open_orders:[{original_qty:'3.00'}]},fills:[{quantity:'1.01'}]}),
      market:snap({symbols:[{symbol:'ETHUSDT',mark:{markPrice:'2000.01'}}]}),
      opportunities:snap({opportunities:[opportunity]}),ops:snap({radar:snap({cycles:5})})});
    expect(data.account.total_equity_usdt).toBe('1000.0000000001');
    expect(data.positions[0].qty).toBe('0.123456789000001');
    expect(data.positions[1].off_universe).toBe(true);
    expect(data.orders[0].qty).toBe('3.00');expect(data.fills[0].qty).toBe('1.01');
    expect(data.market[0].mark_price).toBe('2000.01');expect(data.ops.radar.cycles).toBe(5);
    expect(data.opportunities[0].hard_stop).toBe('96500');
  });
  it.each(['UNAVAILABLE','REVOKED'] as const)('removes private values on %s',status=>{
    const data = adaptApi({risk:{...risk,freshness_status:status}});
    expect(data.positions).toEqual([]);expect(data.account.total_equity_usdt).toBe('—');
    expect(data.market).toEqual([]);expect(data.opportunities).toEqual([]);expect(data.ops.radar.cycles).toBeUndefined();
  });
  it('only charts complete unique bars inside the server cutoff',()=>{
    const b={open_ms:1000,end_ms:2000,open:'2',close:'3',high:'4',low:'1',volume:'2'};
    expect(adaptBars(snap({cutoff_ms:3000,bars:[b,b,{...b,open_ms:2000,end_ms:4000},
      {...b,open_ms:0,finality:'FORMING'},{...b,open_ms:0,low:'4'}]}))).toHaveLength(1);
  });
  it('uses a global fetch receiver and probes without changing the active session',async()=>{
    const active = new MemorySecureStorage();
    await active.setToken('original');
    vi.stubGlobal('fetch',function(this:unknown,url:string,init:RequestInit){
      expect(this).toBe(globalThis);
      expect(url).toBe(base+'/v1/health');
      expect(init.method).toBe('GET');
      return Promise.resolve(Response.json(health));
    });
    await new ApiClient(base,active).get('/v1/health');
    expect(await probeApiHealth(base,'test')).toMatchObject({ok:true,latency_ms:expect.any(Number),liveness:'OK',trade_mode:'SIMULATION',auth_mode:'LOCAL_LOOPBACK'});
    expect(await active.getToken()).toBe('original');
    expect((await probeApiHealth('http://external.invalid')).ok).toBe(false);
  });
});

describe('live interaction',()=>{
  it('loads all service routes, keeps simulated data out, and checks every live tab',async()=>{
    const calls=server();
    render(<R42App initialBase={base}/>);
    await screen.findByText('1000.0000000001');
    expect(screen.getByText('尚未接入历史流水')).toBeTruthy();
    expect(calls('bars?')).toHaveLength(0);
    for (const name of [...endpoints,'events']) expect(calls(name).length).toBeGreaterThan(0);
    pure();
    click('nav-market');pure();
    await waitFor(()=>expect(calls('bars?symbol=BTCUSDT&frame=1h')).toHaveLength(1));
    fireEvent.click(screen.getByText('5m'));
    await waitFor(()=>expect(calls('bars?symbol=BTCUSDT&frame=5m')).toHaveLength(1));
    expect(screen.getAllByTestId(/^nav-/)).toHaveLength(4);
    click('nav-opportunities');
    expect(screen.getByText('策略中心')).toBeTruthy();
    click('nav-system');pure();
    fireEvent.change(screen.getByLabelText('提问'),{target:{value:'核查风险'}});
    fireEvent.click(screen.getByText('发送'));
    await screen.findByText('当前状态 已设止损');
    expect(calls('ai/runs')[0].prompt).toBe('核查风险');
    expect(calls('notifications/receipt')).toHaveLength(0);
    fireEvent.click(screen.getByText('人工确认'));
    await screen.findByText(/未能确认，请稍后重试/);
    expect(calls('notifications/receipt')[0].state).toBe('HUMAN_ACTION');
    settings();pure();
  });
  it('opens the strategy portfolio on the third tab and submits through the command client', async()=>{
    const calls = server({ops:snap({strategy_catalog:[{strategy_id:'DEF',strategy_version:'1',qualification:'QUALIFIED'}],
      active_allocations:{DEF:'1.00'},strategy_states:{DEF:'ACTIVE'}})});
    render(<R42App initialBase={base}/>);
    await screen.findByText('模拟盘');
    expect(screen.getAllByTestId(/^nav-/).map(el=>el.textContent)).toEqual(['账户','行情','策略','系统']);
    click('nav-opportunities');
    const apply = await screen.findByText('应用组合权重');
    fireEvent.click(screen.getByLabelText('确认应用模拟盘权重'));
    fireEvent.click(apply);
    await screen.findByText(/已受理/);
    expect(calls('commands')).toEqual([expect.objectContaining({command_type:'STRATEGY_SET_ALLOCATIONS',
      allocations:{DEF:'1.00'},confirm:true,idempotency_key:expect.any(String)})]);
  });
  it.each(['ARM_KILL_SWITCH','DISARM_KILL_SWITCH','TRIGGER_RECONCILE'])('guards %s behind a fresh confirmation',async command=>{
    const calls=server();
    render(<R42App initialBase={base}/>);
    await screen.findByText('模拟盘');
    const sheet=settings();
    fireEvent.change(sheet.getByLabelText('风控操作'),{target:{value:command}});
    const submit=sheet.getByRole('button',{name:/紧急停机|解除停机|立即对账/});
    fireEvent.click(submit);
    expect(calls('commands')).toHaveLength(0);
    fireEvent.click(sheet.getByLabelText(/确认在模拟盘/));fireEvent.click(submit);
    await sheet.findByText('指令已受理');
    expect(calls('commands')).toEqual([expect.objectContaining({confirm:true,idempotency_key:expect.any(String),command_type:command})]);
    expect(submit.hasAttribute('disabled')).toBe(true);
  });
  it.each(['LIVE_PILOT','DISABLED'])('keeps commands disabled in %s',async trade_mode=>{
    const calls=server({health:{...health,trade_mode}});
    render(<R42App initialBase={base}/>);
    await screen.findByText('1000.0000000001');
    const sheet=settings();
    expect(sheet.queryByLabelText(/确认在模拟盘/)).toBeNull();
    expect(calls('commands')).toHaveLength(0);
    pure();
  });
  it('sends a real dynamic-exit preview and renders exact returned fees',async()=>{
    const calls=server();
    render(<R42App initialBase={base}/>);
    click('nav-opportunities');fireEvent.click(screen.getByText('交易机会'));
    fireEvent.change(await screen.findByLabelText('数量'),{target:{value:'0.1'}});
    fireEvent.change(screen.getByLabelText('杠杆倍数'),{target:{value:'3'}});
    fireEvent.click(screen.getByText('预览方案'));
    await screen.findByText('0.1234567890001');
    expect(calls('trade/preview')[0]).toMatchObject({order_type:'POST_ONLY_TTL',tp_targets:[],ttl_ms:45000,rules});
    expect(calls('commands')).toHaveLength(0);
  });
  it('catches rejected native receipts without claiming a delivery',async()=>{
    const calls=server();
    push.subscribeDeviceReceipts=fn=>{
      fn({dedupe_key:'d1',revision:2,state:'DEVICE_RECEIPT',evidence_id:'receipt-1'});return ()=>{};
    };
    render(<R42App initialBase={base}/>);
    const sheet=settings();
    await sheet.findByText('设备回执未获确认');
    expect(calls('notifications/receipt')).toHaveLength(1);
    expect(sheet.queryByText('设备已达')).toBeNull();
    delete push.subscribeDeviceReceipts;
  });
});

it('tests a draft endpoint before connecting and switches back to demo on disconnect',async()=>{
  const calls=server();
  render(<R42App/>);
  const sheet=settings();
  fireEvent.click(sheet.getByText('实时服务'));
  fireEvent.click(sheet.getByText('测试连接'));
  await sheet.findByText(/服务正常 · \d+ ms · 模拟盘 · 本机直连/);
  expect(calls('risk')).toHaveLength(0);
  fireEvent.click(sheet.getByText('连接服务'));
  await screen.findByText('1000.0000000001');
  expect(await storage.getApiBaseUrl()).toBe(base);
  fireEvent.click(sheet.getByText('断开'));
  await screen.findByText('演示');
  expect(await storage.getApiBaseUrl()).toBeNull();
});

it.each([{rules:{}},{freshness_status:'STALE'},{expired:true}])('blocks previews without current inputs %o',async patch=>{
  const calls=server({opportunities:snap({opportunities:[{...opportunity,...patch}]})});
  render(<R42App initialBase={base}/>);
  click('nav-opportunities');fireEvent.click(screen.getByText('交易机会'));
  fireEvent.change(await screen.findByLabelText('数量'),{target:{value:'0.1'}});
  fireEvent.change(screen.getByLabelText('杠杆倍数'),{target:{value:'3'}});
  fireEvent.click(screen.getByText('预览方案'));
  expect(calls('trade/preview')).toHaveLength(0);
});

it('restores a native service address and saved preferences without storing the token in localStorage',async()=>{
  const { Preferences } = await import('@capacitor/preferences');
  const { restore,persist } = await import('../src/r42/session');
  vi.stubGlobal('Capacitor',{isNativePlatform:()=>true});
  vi.mocked(Preferences.get).mockImplementation(async ({key})=>({value:key===keys.theme?'ancient':null}));
  const write=vi.mocked(Preferences.set).mockResolvedValue();
  await storage.setApiBaseUrl(base);
  await storage.setToken('local-personal-token');
  const session = await restore();
  expect(session?.url).toBe(base);
  expect(await session?.credentials.getToken()).toBe('local-personal-token');
  expect(localStorage.getItem(keys.theme)).toBe('ancient');
  persist(keys.texture,'off');
  expect(write).toHaveBeenCalledWith({key:keys.texture,value:'off'});
  expect(JSON.stringify(localStorage)).not.toContain('local-personal-token');
});

it('targets SSE invalidations and opens linked episodes in the Strategy Center', async () => {
  const calls = server();
  let stream!: StreamCallbacks;
  const mock = vi.spyOn(ApiClient.prototype,'stream').mockImplementation(async cb => {
    stream = cb;
    await cb.snapshot();
  });
  let open!: (id:string) => void;
  const links = vi.spyOn(push,'subscribeLinks').mockImplementation(fn => { open = fn; return () => {}; });
  render(<R42App initialBase={base}/>);
  await screen.findByText('1000.0000000001');
  await act(() => stream.changed('incidents_changed'));
  await act(() => stream.changed('market_changed'));
  for (const name of endpoints) {
    expect(calls(name)).toHaveLength(['incidents','notifications','market'].includes(name) ? 2 : 1);
  }
  expect(calls('bars?')).toHaveLength(0);
  act(() => open(push.episodeFromUrl('quant://opportunity/ep-test')!));
  expect(screen.getByTestId('nav-opportunities').getAttribute('aria-current')).toBe('page');
  expect(screen.getByText('96500')).toBeTruthy();
  links.mockRestore();
  mock.mockRestore();
});

it('pauses the stream and bars while hidden and resyncs once on resume', async () => {
  const calls = server();
  const mock = vi.spyOn(ApiClient.prototype,'stream').mockImplementation(async cb => cb.snapshot());
  const hidden = vi.spyOn(document,'hidden','get').mockReturnValue(false);
  render(<R42App initialBase={base}/>);
  await screen.findByText('1000.0000000001');
  click('nav-market');
  await waitFor(()=>expect(calls('bars?')).toHaveLength(1));
  const signal = mock.mock.calls[0][1];
  hidden.mockReturnValue(true);
  fireEvent(document,new Event('visibilitychange'));
  expect(signal.aborted).toBe(true);
  fireEvent.click(screen.getByText('刷新'));
  expect(mock).toHaveBeenCalledTimes(1);
  expect(calls('bars?')).toHaveLength(1);
  hidden.mockReturnValue(false);
  fireEvent(document,new Event('visibilitychange'));
  await waitFor(()=>expect(calls('bars?')).toHaveLength(2));
  expect(mock).toHaveBeenCalledTimes(2);
  expect(calls('risk')).toHaveLength(2);
  hidden.mockRestore();
  mock.mockRestore();
});

it('clears the account immediately on a bars 401 and rejects a late successful risk read', async () => {
  server();
  let stream!: StreamCallbacks;
  const mock = vi.spyOn(ApiClient.prototype,'stream').mockImplementation(async cb => {
    stream = cb;
    await cb.snapshot();
  });
  render(<R42App initialBase={base}/>);
  await screen.findByText('1000.0000000001');
  let complete!: (res:Response) => void;
  const pending = new Promise<Response>(resolve => { complete = resolve; });
  vi.stubGlobal('fetch',vi.fn(async (path:string) => path.endsWith('/risk')
    ? pending : Response.json(unavailable(),{status:401})));
  const delayed = stream.changed('risk_changed');
  click('nav-market');
  await screen.findByText('授权失效');
  await act(async () => { complete(Response.json(risk)); await delayed; });
  click('nav-account');
  expect(screen.queryByText('1000.0000000001')).toBeNull();
  expect(screen.getAllByText(/授权失效/).length).toBeGreaterThan(0);
  mock.mockRestore();
});

it('keeps web visibility and native foreground state independent', async () => {
  const calls = server();
  let native!: (state:{isActive:boolean}) => void;
  vi.stubGlobal('Capacitor',{isNativePlatform:()=>true, Plugins:{App:{
    addListener:(name:string, fn:typeof native) => {
      if (name === 'appStateChange') native = fn;
      return {remove:vi.fn()};
    },
  }}});
  const mock = vi.spyOn(ApiClient.prototype,'stream').mockImplementation(async cb => cb.snapshot());
  render(<R42App initialBase={base}/>);
  await screen.findByText('1000.0000000001');
  act(() => native({isActive:false}));
  fireEvent(document,new Event('visibilitychange'));
  click('nav-market');
  expect(calls('bars?')).toHaveLength(0);
  expect(mock.mock.calls[0][1].aborted).toBe(true);
  expect(mock).toHaveBeenCalledTimes(1);
  act(() => native({isActive:true}));
  await waitFor(()=>expect(calls('bars?')).toHaveLength(1));
  expect(mock).toHaveBeenCalledTimes(2);
  mock.mockRestore();
});
