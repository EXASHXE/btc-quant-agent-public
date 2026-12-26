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

type Endpoint = typeof endpoints[number];
const affected: Record<string, readonly Endpoint[]> = {
  market_changed: ['market'],
  opportunities_changed: ['opportunities','attribution','ops'],
  ops_changed: ['ops','health'],
  incidents_changed: ['incidents','notifications'],
  execution_changed: ['execution','ops','attribution','notifications'],
  risk_changed: ['risk'],
};

export function useService(initialBase:string|null, interval:number, symbol:SymbolName, frame:Frame, initialStorage = storage, marketActive = false) {
  const [base,setBase] = useState(initialBase);
  const [client,setClient] = useState(() => base ? new ApiClient(base,initialStorage) : null);
  const [status,setStatus] = useState<Connection>('OFFLINE');
  const [cursor,setCursor] = useState('');
  const [receiptError,setReceiptError] = useState(false);
  const [snapshots,setSnapshots] = useState<Snapshots>({});
  const [active,setActive] = useState(() => !document.hidden);
  const [revoked,setRevoked] = useState(false);
  const [marketRevision,setMarketRevision] = useState(0);
  const [nonce,setNonce] = useState(0);
  const data = useMemo(() => adaptApi(snapshots),[snapshots]);
  const refresh = () => setNonce(n => n+1);
  async function change(url:string|null, token:string) {
    const next = await connect(url,token);
    setRevoked(false);
    setClient(next);
    setBase(url ? validateBase(url) : null);
    setSnapshots({});
    setStatus('OFFLINE');
    setCursor('');
    setReceiptError(false);
  }
  useEffect(() => createAppLifecycle().onActivity(setActive), []);
  useEffect(() => {
    if (!active) return;
    window.addEventListener('online',refresh);
    return () => window.removeEventListener('online',refresh);
  }, [active]);

  useEffect(() => {
    if (!client || revoked) return;
    if (!active) {
      setStatus('OFFLINE');
      setSnapshots({});
    }
    const controller = new AbortController();
    const {signal} = controller;
    const revoke = () => {
      if (signal.aborted) return;
      controller.abort();
      setRevoked(true);
      setCursor('');
      setStatus('OFFLINE');
      setSnapshots({risk:unavailable('REVOKED')});
    };
    client.onUnauthorized = revoke;
    const versions = new Map<Endpoint,number>();
    async function sync(names: readonly Endpoint[] = endpoints) {
      if (!client || signal.aborted || !active || document.hidden) return;
      const entries = await Promise.all(names.map(async name => {
        const version = (versions.get(name) ?? 0) + 1;
        versions.set(name,version);
        const result = await client.get('/v1/'+name,signal).catch(e =>
          e instanceof ApiError && [401,403].includes(e.status) ? unavailable('REVOKED') : unavailable());
        if (result.freshness_status === 'REVOKED') revoke();
        return {name,result,version};
      }));
      if (signal.aborted) return;
      const patch: Snapshots = {};
      for (const {name,result,version} of entries) {
        if (versions.get(name) === version) patch[name] = result;
      }
      setSnapshots(prev => ({...prev,...patch}));
    }

    const off = push.subscribeDeviceReceipts?.(receipt => {
      if (signal.aborted) return;
      void client.ackReceipt(receipt,signal).then(() => {
        if (!signal.aborted) { setReceiptError(false); void sync(['notifications']); }
      }).catch(() => { if (!signal.aborted) setReceiptError(true); });
    });
    // The first SSE pin precedes the snapshot. Fall back to REST if streaming stalls.
    let pinned = false;
    const fallback = active ? window.setTimeout(() => void sync(),450) : undefined;
    const timer = active && interval ? window.setInterval(() => void sync(),interval*1000) : undefined;
    if (active) void client.stream({
      status:setStatus, cursor:setCursor,
      snapshot:() => {
        window.clearTimeout(fallback);
        if (pinned) setMarketRevision(n => n+1);
        pinned = true;
        return sync();
      },
      changed:event => {
        if (event === 'market_changed') setMarketRevision(n => n+1);
        return sync(affected[event]);
      },
      auth:revoke,
    },signal);
    return () => {
      controller.abort();
      client.onUnauthorized = undefined;
      window.clearTimeout(fallback);
      window.clearInterval(timer);
      off?.();
    };
  },[client,interval,nonce,active,revoked]);

  useEffect(() => {
    if (!client || !active || revoked || !marketActive) return;
    const controller = new AbortController();
    const {signal} = controller;
    let loading = false;
    async function load() {
      if (loading || signal.aborted || document.hidden) return;
      loading = true;
      const bars = await client!.get(`/v1/bars?symbol=${symbol}&frame=${frame}&limit=200`,signal).catch(e =>
        e instanceof ApiError && [401,403].includes(e.status) ? unavailable('REVOKED') : unavailable());
      loading = false;
      if (signal.aborted) return;
      if (bars.freshness_status === 'REVOKED') client!.onUnauthorized?.();
      else setSnapshots(prev => prev.risk?.freshness_status === 'REVOKED' ? prev : {...prev,bars});
    }
    void load();
    const timer = interval ? window.setInterval(load,interval*1000) : undefined;
    return () => {controller.abort(); window.clearInterval(timer);};
  },[client,symbol,frame,interval,nonce,active,revoked,marketActive,marketRevision]);
  const health = data.health;
  const connected = health.liveness === 'OK' && health.freshness_status === 'AVAILABLE';
  return {client,base,status,cursor,receiptError,change,refresh,data,connected,
    bars: snapshots.bars?.symbol === symbol && snapshots.bars.frame === frame ? data.bars : [],
    mode: connected ? health.trade_mode : undefined};
}
export type Service = ReturnType<typeof useService>;
