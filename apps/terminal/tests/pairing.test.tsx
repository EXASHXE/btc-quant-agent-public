import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { unavailable } from '../src/contracts';
import { parsePairingUri } from '../src/platform/pairing';
import { R42App } from '../src/r42/R42App';
import { storage } from '../src/r42/session';

vi.mock('@capacitor/preferences',()=>({Preferences:{get:vi.fn(),set:vi.fn()}}));
vi.mock('../src/r42/Charts',()=>({PortfolioChart:()=>null,MarketCandleChart:()=>null,TradeDetailChart:()=>null}));
afterEach(async () => {
  cleanup();
  vi.unstubAllGlobals();
  localStorage.clear();
  await storage.clear();
});
const base = 'https://quant.owner.ts.net';
const code = 'one-time_code';
const uri = (url: string, params = 'code='+code) => 'quant-pair://v1?base_url='+encodeURIComponent(url)+'&'+params;
const secret = 'synthetic-only-credential';

it('matches CLI loopback and tailnet authority rules without URL normalization tricks', () => {
  for (const url of [base,'http://127.0.0.1:8765','https://[::1]','http://localhost:8000']) {
    expect(parsePairingUri(uri(url))).toEqual({mode:'online',base_url:url,code});
  }
  for (const url of ['http://0.0.0.0','https://example.com','http://127.1','http://2130706433','https://host.ts.net.evil',
    'http://host.ts.net','https://u@quant.ts.net','http://localhost:0','https://localhost/path','https://localhost?x=1']) {
    expect(()=>parsePairingUri(uri(url))).toThrow('INVALID_PAIRING_URI');
  }
  for (const raw of [uri(base,'code=a'),uri(base,'code=abcd&code=efgh'),uri(base).replace('v1','v2'),
    uri(base).replace('quant-pair','https'),uri(base)+'#fragment',uri(base,'mode=single-owner&token_env=1bad')]) {
    expect(()=>parsePairingUri(raw)).toThrow('INVALID_PAIRING_URI');
  }
  for (const key of ['token','BEARER','secret','%74oken']) {
    expect(()=>parsePairingUri(uri(base)+'&'+key+'='+secret)).toThrow('RAW_TOKEN_IN_URI_FORBIDDEN');
  }
});

function paste(raw:string) {
  render(<R42App/>);
  fireEvent.click(screen.getByLabelText('设置'));
  const field = screen.getByLabelText('配对码快速连接') as HTMLInputElement;
  fireEvent.change(field,{target:{value:raw}});
  fireEvent.click(screen.getByText('解析并连接'));
  expect(field.value).toBe('');
}

it('exchanges without prior credentials, probes before storing, then connects', async () => {
  const fetcher = vi.fn(async (url:string, init:RequestInit) => {
    if (url.endsWith('/exchange')) return Response.json({token:secret});
    if (url.endsWith('/events')) return new Promise<Response>((_,reject)=>init.signal?.addEventListener('abort',()=>reject(Error())));
    return Response.json({...unavailable('AVAILABLE'),liveness:'OK',auth_mode:'BEARER_TOKEN',trade_mode:'DISABLED'});
  });
  vi.stubGlobal('fetch',fetcher);
  paste(uri(base));
  await screen.findByText('配对成功，已连接实时服务');
  const [[exchange,post],[health,probe]] = fetcher.mock.calls;
  expect(exchange).toBe(base+'/v1/auth/pair/exchange');
  expect(post).toMatchObject({method:'POST',body:JSON.stringify({code}),credentials:'omit',redirect:'error'});
  expect(new Headers(post.headers).has('Authorization')).toBe(false);
  expect(health).toBe(base+'/v1/health');
  expect(new Headers(probe.headers).get('Authorization')).toBe('Bearer '+secret);
  expect(await storage.getApiBaseUrl()).toBe(base);
  expect(await storage.getToken()).toBe(secret);
  expect(JSON.stringify(localStorage)+document.body.innerHTML).not.toContain(secret);
});

it('handles single-owner URI without any network request', async () => {
  const fetcher = vi.fn();
  vi.stubGlobal('fetch',fetcher);
  paste(uri(base,'mode=single-owner&token_env=QUANT_API_TOKEN'));
  expect(screen.getByText(/可信渠道/)).toBeTruthy();
  expect((screen.getByLabelText('服务地址') as HTMLInputElement).value).toBe(base);
  expect(fetcher).not.toHaveBeenCalled();
  expect(await storage.getToken()).toBeNull();
});

it.each([[404,'服务端尚未启用短码配对，请手动输入访问口令'],[401,'配对码无效或已过期'],[410,'配对码无效或已过期'],
  [200,'配对响应无效，请重新获取配对码'],[0,'无法连接配对服务，请检查网络']] as const)('redacts pairing failures %i',async (status,message)=>{
  vi.stubGlobal('fetch',vi.fn(async ()=>{
    if (!status) throw Error(secret);
    return Response.json({token:' ',error:secret},{status});
  }));
  paste(uri(base));
  await screen.findByText(message);
  expect(document.body.innerHTML).not.toContain(secret);
  expect(await storage.getApiBaseUrl()).toBeNull();
});

it('does not replace saved credentials on failed health probe', async ()=>{
  await storage.setToken('existing');
  vi.stubGlobal('fetch',vi.fn().mockResolvedValueOnce(Response.json({token:secret}))
    .mockResolvedValueOnce(Response.json({},{status:503})));
  paste(uri(base));
  await screen.findByText('服务暂不可用');
  expect(await storage.getToken()).toBe('existing');
});
