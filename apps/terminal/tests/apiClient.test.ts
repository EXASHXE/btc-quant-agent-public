import {describe,it,expect,vi} from 'vitest';
import {ApiClient,SseParser,validateBase} from '../src/platform/apiClient';
import {MemorySecureStorage} from '../src/platform/secureStorage';
import {unavailable} from '../src/contracts';
const token='A'.repeat(43);
const s=()=>({...unavailable('AVAILABLE'),as_of_ms:1});
const streamResponse=(chunks:string[])=>new Response(new ReadableStream({start(c){for(const x of chunks)c.enqueue(new TextEncoder().encode(x));c.close()}}),{headers:{'Content-Type':'text/event-stream'}});
const frame=(event:string,id:string,data='{}')=>'id: '+id+'\r\nevent: '+event+'\r\ndata: '+data+'\r\n\r\n';
describe('bearer and routing',()=>{
 it('injects header only and omits credentials, keeps health unauthenticated',async()=>{const store=new MemorySecureStorage();await store.setToken(token);const fetcher=vi.fn(async()=>new Response(JSON.stringify(s())));const api=new ApiClient('https://quant.test',store,fetcher as unknown as typeof fetch);await api.get('/v1/market');await api.get('/v1/health');const calls=fetcher.mock.calls as unknown as [string,RequestInit][];expect(calls[0][0]).toBe('https://quant.test/v1/market');expect(new Headers(calls[0][1].headers).get('Authorization')).toBe('Bearer '+token);expect(calls[0][1].credentials).toBe('omit');expect(new Headers(calls[1][1].headers).has('Authorization')).toBe(false);expect(localStorage.length).toBe(0);await store.clear();await expect(api.get('/v1/market')).rejects.toThrow('BEARER_REQUIRED');expect(fetcher).toHaveBeenCalledTimes(2)});
 it('rejects insecure or credential-bearing endpoints and non-read routes',async()=>{expect(()=>validateBase('http://remote.test')).toThrow();expect(()=>validateBase('https://a.test?token=secret')).toThrow();expect(()=>validateBase('https://user:pass@a.test')).toThrow();expect(validateBase('http://127.0.0.1:8765')).toBe('http://127.0.0.1:8765');const api=new ApiClient('https://quant.test',new MemorySecureStorage());await expect(api.get('/v1/commands')).rejects.toThrow('ROUTE_NOT_ALLOWED')});
});
describe('SSE',()=>{
 it('parses CRLF split across chunks, multiline JSON and heartbeats',()=>{const p=new SseParser();expect(p.push(': heartbeat\r')).toEqual([]);expect(p.push('\n\r\nid: abc:0:1\r\nevent: market_')).toEqual([]);expect(p.push('changed\r\ndata: {"a":\r\ndata: 1}\r\n\r')).toEqual([]);expect(p.push('\n')).toEqual([{id:'abc:0:1',event:'market_changed',data:{a:1}}])});
 it('reconnects with Last-Event-ID, resyncs initial snapshot and later cursor gap',async()=>{const store=new MemorySecureStorage();await store.setToken(token);const calls:RequestInit[]=[];const controller=new AbortController();const snap=vi.fn(async()=>{if(snap.mock.calls.length===2)controller.abort()});const changed=vi.fn(async()=>{});const fetcher=vi.fn(async(_u:unknown,init?:RequestInit)=>{calls.push(init!);return calls.length===1?streamResponse([frame('snapshot_required','abc:0:0').slice(0,20),frame('snapshot_required','abc:0:0').slice(20),frame('market_changed','abc:0:1')]):streamResponse([frame('ops_changed','abc:0:4')])});await new ApiClient('https://quant.test',store,fetcher as unknown as typeof fetch).stream({status:vi.fn(),snapshot:snap,changed,auth:vi.fn()},controller.signal,1);expect(snap).toHaveBeenCalledTimes(2);expect(changed).toHaveBeenCalledWith('market_changed');expect(new Headers(calls[1].headers).get('Last-Event-ID')).toBe('abc:0:1');expect(new Headers(calls[1].headers).get('Authorization')).toBe('Bearer '+token)});
 it('honors explicit snapshot_required even on a contiguous cursor',async()=>{const store=new MemorySecureStorage();await store.setToken(token);const controller=new AbortController();const snapshot=vi.fn(async()=>{if(snapshot.mock.calls.length===2)controller.abort()});const changed=vi.fn(async()=>{});const fetcher=async()=>streamResponse([frame('snapshot_required','abc:0:0'),frame('snapshot_required','abc:0:1')]);await new ApiClient('https://quant.test',store,fetcher as typeof fetch).stream({status:vi.fn(),snapshot,changed,auth:vi.fn()},controller.signal,1);expect(snapshot).toHaveBeenCalledTimes(2);expect(changed).not.toHaveBeenCalled()});
 it('terminates on auth_required and reports REVOKED',async()=>{const store=new MemorySecureStorage();await store.setToken(token);const auth=vi.fn();const fetcher=vi.fn(async()=>streamResponse(['event: auth_required\ndata: '+JSON.stringify(unavailable('REVOKED'))+'\n\n']));await new ApiClient('https://quant.test',store,fetcher as unknown as typeof fetch).stream({status:vi.fn(),snapshot:vi.fn(),changed:vi.fn(),auth},new AbortController().signal,1);expect(auth).toHaveBeenCalledWith('REVOKED');expect(fetcher).toHaveBeenCalledTimes(1)});
});
describe('unbound fetch invocation',()=>{
 it('invokes fetcher unbound in get(), preview(), ackReceipt(), runAi(), and stream()',async()=>{
  const store=new MemorySecureStorage();
  await store.setToken(token);
  const seenUrls:string[]=[];
  let client:ApiClient|null=null;
  const strictFetcher=function(this:unknown,input:RequestInfo|URL){
   if(this===client||(this!==undefined&&this!==globalThis)){
    throw new TypeError("Failed to execute 'fetch' on 'Window': Illegal invocation");
   }
   const url=typeof input==='string'?input:input instanceof URL?input.href:input.url;
   seenUrls.push(url);
   if(url.endsWith('/v1/events')){
    return Promise.resolve(streamResponse([frame('snapshot_required','abc:0:0')]));
   }
   if(url.endsWith('/v1/ai/runs')){
    return Promise.resolve(streamResponse([frame('run_completed','ai:0:1',JSON.stringify(s()))]));
   }
   return Promise.resolve(new Response(JSON.stringify(s())));
  } as unknown as typeof fetch;
  client=new ApiClient('https://quant.test',store,strictFetcher);

  await client.get('/v1/health');
  await client.preview({
   intent_id:'intent-1',
   revision:1,
   symbol:'BTCUSDT',
   side:'BUY',
   order_type:'LIMIT',
   quantity:'0.01',
   limit_price:'65000',
   reference_price:'65000',
   sl_price:'63000',
   tp_targets:[{price:'70000',fraction:'1'}],
   rules:{
    tick_size:'0.1',
    step_size:'0.001',
    min_qty:'0.001',
    max_qty:'100',
    min_notional:'10',
    min_price:'1',
    max_price:'1000000',
    taker_fee_rate:'0.0005',
    maker_fee_rate:'0.0002',
   },
   risk_pct:'0.01',
   leverage:'3',
   maintenance_margin_rate:'0.004',
   use_account:false,
  });
  await client.ackReceipt({
   dedupe_key:'crit-unbound-1',
   revision:1,
   state:'DEVICE_RECEIPT',
   evidence_id:'ev-unbound-1',
  });
  await client.runAi({prompt:'status check',stream:true});

  const controller=new AbortController();
  await client.stream(
   {
    status:vi.fn(),
    snapshot:async()=>{controller.abort()},
    changed:async()=>{},
    auth:vi.fn(),
   },
   controller.signal,
   1
  );

  expect(seenUrls).toEqual([
   'https://quant.test/v1/health',
   'https://quant.test/v1/trade/preview',
   'https://quant.test/v1/notifications/receipt',
   'https://quant.test/v1/ai/runs',
   'https://quant.test/v1/events',
  ]);
 });
});
