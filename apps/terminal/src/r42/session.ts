import { useEffect, useMemo, useState } from 'react';
import { Preferences } from '@capacitor/preferences';
import '@capacitor/app';
import { adaptApi, endpoints, type Snapshots } from '../adapters/apiAdapter';
import { unavailable, type Connection, type Frame, type SymbolName } from '../contracts';
import { ApiClient, ApiError, validateBase } from '../platform/apiClient';
import { createSecureStorage, isNativeCapacitor, MemorySecureStorage } from '../platform/secureStorage';
import { createPushClient } from '../platform/pushClient';
import { createAppLifecycle } from '../platform/appLifecycle';
import { R42_POS_LAYOUT_KEY, R42_THEME_KEY } from './helpers';

export const storage = createSecureStorage();
export const push = createPushClient();
export const keys = { theme:R42_THEME_KEY, layout:R42_POS_LAYOUT_KEY, texture:'quant-r42-texture',
  hidden:'quant-r42-hidden', interval:'quant-r42-refresh' };
export function read(key: string) {
  try { return localStorage.getItem(key); } catch { return null; }
}
export function persist(key: string, value: string) {
  try { localStorage.setItem(key,value); } catch { /* private browsing */ }
  if (isNativeCapacitor()) void Preferences.set({key,value}).catch(() => {});
}
export async function restore() {
  if (!isNativeCapacitor()) return null;
  await Promise.all(Object.values(keys).map(async key => {
    try {
      const {value} = await Preferences.get({key});
      if (value !== null) localStorage.setItem(key,value);
    } catch { /* keep the local copy */ }
  }));
  const base = await storage.getApiBaseUrl();
  if (!base) return null;
  try {
    const url = validateBase(base);
    const credentials = new MemorySecureStorage();
    await credentials.setToken(await storage.getToken() ?? '');
    return {url,credentials};
  } catch { return null; }
}

// Each client keeps its own token so changing servers cannot leak new credentials to an old stream.
export async function connect(base:string | null, token:string) {
  if (!base) {
    await storage.setApiBaseUrl(null);
    await storage.setToken('');
    return null;
  }
  const url = validateBase(base);
  const session = new MemorySecureStorage();
  await session.setToken(token);
  if (!token.trim() && !['localhost','127.0.0.1','[::1]'].includes(new URL(url).hostname)) throw Error();
  await storage.setApiBaseUrl(null);
  await storage.setToken(token);
  await storage.setApiBaseUrl(url);
  return new ApiClient(url,session);
}

export function useService(initialBase:string|null, interval:number, symbol:SymbolName, frame:Frame, initialStorage = storage) {
  const [base,setBase] = useState(initialBase);
  const [client,setClient] = useState(() => base ? new ApiClient(base,initialStorage) : null);
  const [status,setStatus] = useState<Connection>('OFFLINE');
  const [cursor,setCursor] = useState('');
  const [receiptError,setReceiptError] = useState(false);
  const [snapshots,setSnapshots] = useState<Snapshots>({});
  const [nonce,setNonce] = useState(0);
  const data = useMemo(() => adaptApi(snapshots),[snapshots]);
  const refresh = () => setNonce(n => n+1);
  async function change(url:string|null, token:string) {
    const next = await connect(url,token);
    setClient(next);
    setBase(url ? validateBase(url) : null);
    setSnapshots({});
    setStatus('OFFLINE');
    setCursor('');
    setReceiptError(false);
  }
  useEffect(() => {
    if (!client) return;
    const controller = new AbortController();
    const {signal} = controller;
    let generation = 0;
    async function sync() {
      if (signal.aborted || !client) return;
      const current = ++generation;
      const entries = await Promise.all(endpoints.map(async name => {
        const result = await client.get('/v1/'+name,signal).catch(e =>
          e instanceof ApiError && [401,403].includes(e.status) ? unavailable('REVOKED') : unavailable());
        return [name,result] as const;
      }));
      if (signal.aborted || current !== generation) return;
      if (entries.some(([,s]) => s.freshness_status === 'REVOKED')) {
        setSnapshots({risk:unavailable('REVOKED')});
        return;
      }
      setSnapshots(prev => ({bars:prev.bars,...Object.fromEntries(entries)}));
    }
    void sync();
    const timer = interval ? window.setInterval(sync,interval*1000) : undefined;
    const resume = createAppLifecycle().onResume(refresh);
    const off = push.subscribeDeviceReceipts?.(receipt => {
      void client.ackReceipt(receipt,signal).then(() => {
        if (!signal.aborted) { setReceiptError(false); void sync(); }
      }).catch(() => { if (!signal.aborted) setReceiptError(true); });
    });
    void client.stream({
      status:setStatus,cursor:setCursor,snapshot:sync,changed:sync,
      auth:() => {
        ++generation;
        setStatus('OFFLINE');
        setSnapshots({risk:unavailable('REVOKED')});
        controller.abort();
      }
    },signal);
    return () => { controller.abort(); window.clearInterval(timer); resume(); off?.(); };
  },[client,interval,nonce]);
  useEffect(() => {
    if (!client) return;
    const controller = new AbortController();
    const {signal} = controller;
    async function load() {
      const bars = await client!.get(`/v1/bars?symbol=${symbol}&frame=${frame}&limit=200`,signal).catch(e =>
        e instanceof ApiError && [401,403].includes(e.status) ? unavailable('REVOKED') : unavailable());
      if (!signal.aborted) setSnapshots(prev => ({...prev,bars}));
    }
    void load();
    const timer = interval ? window.setInterval(load,interval*1000) : undefined;
    return () => {controller.abort(); window.clearInterval(timer);};
  },[client,symbol,frame,interval,nonce]);
  const health = data.health;
  const connected = health.liveness === 'OK' && health.freshness_status === 'AVAILABLE';
  return {client,base,status,cursor,receiptError,change,refresh,data,connected,
    bars: snapshots.bars?.symbol === symbol && snapshots.bars.frame === frame ? data.bars : [],
    mode: connected ? health.trade_mode : undefined};
}
export type Service = ReturnType<typeof useService>;
