import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import capConfig from '../capacitor.config';
import { unavailable, type Snapshot } from '../src/contracts';
import { Account } from '../src/features/risk/Account';
import { TradeTicket } from '../src/features/trade/TradeTicket';
import { ApiClient } from '../src/platform/apiClient';
import { CapacitorLifecycle } from '../src/platform/appLifecycle';
import { verifyExplicitConfirmation } from '../src/platform/confirmAction';
import { FixtureClient } from '../src/platform/fixture';
import { CapacitorPushClient, parseQuantPushMessage } from '../src/platform/pushClient';
import {
  API_BASE_STORAGE_KEY,
  CapacitorSecureStorage,
  MemorySecureStorage,
  TOKEN_STORAGE_KEY,
} from '../src/platform/secureStorage';

afterEach(() => {
  cleanup();
  delete (globalThis as Record<string, unknown>).Capacitor;
});

describe('INFRA-2 lean personal auth & loopback ApiClient', () => {
  it('allows frictionless empty-token loopback requests and any non-whitespace personal token', async () => {
    const store = new MemorySecureStorage();
    await store.setToken('');
    expect(await store.getToken()).toBeNull();

    const fetcher = vi.fn(
      async () =>
        new Response(JSON.stringify({ ...unavailable('AVAILABLE'), as_of_ms: 1000, symbols: [] }))
    );
    const localApi = new ApiClient('http://127.0.0.1:8765', store, fetcher as unknown as typeof fetch);
    await localApi.get('/v1/market');
    const [, init1] = (fetcher.mock.calls as unknown as [string, RequestInit][])[0];
    expect(new Headers(init1.headers).has('Authorization')).toBe(false);

    await store.setToken('my-short-personal-token');
    await localApi.get('/v1/execution');
    const [url2, init2] = (fetcher.mock.calls as unknown as [string, RequestInit][])[1];
    expect(url2).toBe('http://127.0.0.1:8765/v1/execution');
    expect(new Headers(init2.headers).get('Authorization')).toBe('Bearer my-short-personal-token');
  });

  it('sends POST /v1/commands with X-Idempotency-Key header', async () => {
    const store = new MemorySecureStorage();
    const cmdResp: Snapshot = {
      ...unavailable('AVAILABLE'),
      as_of_ms: 1000,
      command_id: 'cmd-1',
      command_status: 'PROCESSED',
      result: { accepted: true, status: 'KILL_SWITCH_ARMED' },
    };
    const fetcher = vi.fn(async () => new Response(JSON.stringify(cmdResp)));
    const api = new ApiClient('http://127.0.0.1:8765', store, fetcher as unknown as typeof fetch);
    const res = await api.submitCommand({
      idempotency_key: 'ks-001',
      command_type: 'ARM_KILL_SWITCH',
      confirm: true,
      reason: 'test',
    });
    expect(res.command_id).toBe('cmd-1');
    const [url, init] = (fetcher.mock.calls as unknown as [string, RequestInit][])[0];
    expect(url).toBe('http://127.0.0.1:8765/v1/commands');
    expect(new Headers(init.headers).get('X-Idempotency-Key')).toBe('ks-001');
  });
});

describe('INFRA-2 Simulation TradeTicket, Kill Switch, Daily-Loss Meter & Shadow isolation', () => {
  it('requires explicit confirmation checkbox for SIMULATION CONFIRM and blocks SHADOW_OBSERVATION', async () => {
    const f = new FixtureClient();
    const submitSpy = vi.spyOn(f, 'submitCommand');
    const eligibleOpp = {
      episode_id: 'ep-sim-1',
      revision: 1,
      symbol: 'BTCUSDT',
      direction: 'LONG',
      market_status: 'EXECUTABLE',
      observation_mode: 'ELIGIBLE',
      strategy_id: 'B2_TREND_SETUP_V1',
      freshness_status: 'AVAILABLE',
      expired: false,
      geometry: { entry_price: '65000', hard_stop: '63000', targets: [] },
    };

    const { rerender } = render(
      <TradeTicket client={f} opportunity={eligibleOpp} risk={unavailable()} fixture tradeMode="SIMULATION" />
    );
    expect(screen.getByTestId('sim-command-panel')).toBeTruthy();
    const confirmBtn = screen.getByRole('button', { name: /模拟确认执行/ }) as HTMLButtonElement;
    expect(confirmBtn.disabled).toBe(true);

    fireEvent.click(screen.getByLabelText('显式确认模拟执行'));
    expect(confirmBtn.disabled).toBe(false);
    fireEvent.click(confirmBtn);
    await waitFor(() => expect(submitSpy).toHaveBeenCalledTimes(1));
    expect(submitSpy.mock.calls[0][0].command_type).toBe('CONFIRM');
    expect(submitSpy.mock.calls[0][0].confirm).toBe(true);

    // SHADOW_OBSERVATION never renders the simulation command panel
    rerender(
      <TradeTicket
        client={f}
        opportunity={{ ...eligibleOpp, observation_mode: 'SHADOW_OBSERVATION' }}
        risk={unavailable()}
        fixture
        tradeMode="SIMULATION"
      />
    );
    expect(screen.queryByTestId('sim-command-panel')).toBeNull();
  });

  it('renders UTC daily-loss meter and explicit-confirm Kill Switch & Reconcile controls', async () => {
    const f = new FixtureClient();
    const submitSpy = vi.spyOn(f, 'submitCommand');
    const risk = await f.get('/v1/risk');
    const exec = await f.get('/v1/execution');
    render(
      <Account
        risk={risk}
        execution={exec}
        incidents={unavailable()}
        fixture={false}
        hide={false}
        tradeMode="SIMULATION"
        client={f}
      />
    );
    expect(screen.getByTestId('daily-loss-meter').textContent).toContain('D0');
    const armBtn = screen.getByRole('button', { name: /触发 Kill Switch/ }) as HTMLButtonElement;
    expect(armBtn.disabled).toBe(true);
    fireEvent.click(screen.getByLabelText('显式确认高危风控操作'));
    expect(armBtn.disabled).toBe(false);
    fireEvent.click(armBtn);
    await waitFor(() => expect(submitSpy).toHaveBeenCalledTimes(1));
    expect(submitSpy.mock.calls[0][0].command_type).toBe('ARM_KILL_SWITCH');
    expect(submitSpy.mock.calls[0][0].confirm).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: /触发 EXEC-08 对账/ }));
    await waitFor(() => expect(submitSpy).toHaveBeenCalledTimes(2));
    expect(submitSpy.mock.calls[1][0].command_type).toBe('TRIGGER_RECONCILE');
  });
});

describe('INFRA-2 Capacitor Android configuration & native adapter bridges', () => {
  it('exports valid Capacitor Android config and bridges native push/storage/lifecycle hooks', async () => {
    expect(capConfig.appId).toBe('com.quant.terminal');
    expect(capConfig.webDir).toBe('dist');
    expect(capConfig.server?.androidScheme).toBe('https');
    expect(verifyExplicitConfirmation({ commandType: 'ARM_KILL_SWITCH', summary: 'test', explicitlyConfirmed: false }).confirmed).toBe(false);

    let pushListener: ((ev: Record<string, unknown>) => void) | null = null;
    let appListener: ((st: { isActive: boolean }) => void) | null = null;
    const kv = new Map<string, string>();
    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {
        UnifiedPush: {
          addListener: (_ev: string, fn: (ev: Record<string, unknown>) => void) => {
            pushListener = fn;
            return { remove: () => {} };
          },
        },
        Preferences: {
          get: async ({ key }: { key: string }) => ({ value: kv.get(key) ?? null }),
          set: async ({ key, value }: { key: string; value: string }) => {
            kv.set(key, value);
          },
          remove: async ({ key }: { key: string }) => {
            kv.delete(key);
          },
        },
        App: {
          addListener: (_ev: string, fn: (st: { isActive: boolean }) => void) => {
            appListener = fn;
            return { remove: () => {} };
          },
        },
      },
    };

    const nativePush = new CapacitorPushClient();
    expect(nativePush.permissionStatus()).toBe('CAPACITOR_NATIVE');
    const received: unknown[] = [];
    const offPush = nativePush.subscribeDeviceReceipts((r) => received.push(r));
    pushListener!({ dedupe_key: 'crit-android-1', revision: 1, evidence_id: 'up-ev-99' });
    // Gap 1/2: also parses raw ntfy/UnifiedPush message containing key=... rev=...
    pushListener!({
      id: 'ntfy77',
      message: 'CRITICAL KILL_SWITCH key=ks-native-2 rev=4',
    });
    expect(received).toEqual([
      { dedupe_key: 'crit-android-1', revision: 1, state: 'DEVICE_RECEIPT', evidence_id: 'up-ev-99' },
      { dedupe_key: 'ks-native-2', revision: 4, state: 'DEVICE_RECEIPT', evidence_id: 'up-ntfy77' },
    ]);
    expect(
      parseQuantPushMessage('OPPORTUNITY OPPORTUNITY key=opp-1 rev=2 episode=ep-42 symbol=BTCUSDT direction=LONG')
    ).toEqual({ dedupe_key: 'opp-1', revision: 2, episode_id: 'ep-42' });
    offPush();

    const nativeStore = new CapacitorSecureStorage();
    await nativeStore.setApiBaseUrl('https://quant.fixture.invalid');
    await nativeStore.setToken('android-owner-token');
    expect(kv.get(API_BASE_STORAGE_KEY)).toBe('https://quant.fixture.invalid');
    expect(kv.get(TOKEN_STORAGE_KEY)).toBe('android-owner-token');
    expect(await nativeStore.getApiBaseUrl()).toBe('https://quant.fixture.invalid');
    expect(await nativeStore.getToken()).toBe('android-owner-token');
    await nativeStore.clear();
    expect(await nativeStore.getApiBaseUrl()).toBeNull();
    expect(await nativeStore.getToken()).toBeNull();

    const resumed = vi.fn();
    const offLife = new CapacitorLifecycle().onResume(resumed);
    appListener!({ isActive: true });
    expect(resumed).toHaveBeenCalledTimes(1);
    offLife();
  });

  it('parses quant://opportunity/<id> deep links and routes appUrlOpen + getLaunchUrl()', async () => {
    let urlOpenListener: ((ev: Record<string, unknown>) => void) | null = null;
    const removeSpy = vi.fn(async () => {});
    let resolveLaunch!: (val: { url?: string } | null) => void;
    const launchPromise = new Promise<{ url?: string } | null>((resolve) => {
      resolveLaunch = resolve;
    });

    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {
        App: {
          addListener: (eventName: string, fn: (ev: Record<string, unknown>) => void) => {
            if (eventName === 'appUrlOpen') urlOpenListener = fn;
            return Promise.resolve({ remove: removeSpy });
          },
          getLaunchUrl: () => launchPromise,
        },
      },
    };

    const nativePush = new CapacitorPushClient();
    expect(nativePush.episodeFromUrl('quant://opportunity/EP-20261220-BTC')).toBe('EP-20261220-BTC');
    expect(nativePush.episodeFromUrl('quant://opportunity/EP%2D20261220%3AETH/detail')).toBe('EP-20261220:ETH');
    expect(nativePush.episodeFromUrl('https://quant.local/?episode=EP-WEB-1')).toBe('EP-WEB-1');
    expect(nativePush.episodeFromUrl('quant://other/EP-20261220-BTC')).toBeNull();
    expect(nativePush.episodeFromUrl('quant://opportunity/..')).toBeNull();
    expect(nativePush.episodeFromUrl('quant://opportunity/')).toBeNull();

    const routed: string[] = [];
    const unsubscribe = nativePush.subscribeLinks((id) => routed.push(id));

    expect(urlOpenListener).not.toBeNull();
    urlOpenListener!({ url: 'quant://opportunity/EP-20261220-BTC' });
    urlOpenListener!({ url: 'quant://opportunity/' });
    expect(routed).toEqual(['EP-20261220-BTC']);

    resolveLaunch({ url: 'quant://opportunity/EP-20261220-COLD' });
    await waitFor(() => expect(routed).toEqual(['EP-20261220-BTC', 'EP-20261220-COLD']));

    unsubscribe();
    await waitFor(() => expect(removeSpy).toHaveBeenCalledTimes(1));

    // Late cold-start resolution after dispose must not invoke handler
    let resolveLate!: (val: { url?: string } | null) => void;
    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {
        App: {
          addListener: () => ({ remove: () => {} }),
          getLaunchUrl: () =>
            new Promise<{ url?: string } | null>((resolve) => {
              resolveLate = resolve;
            }),
        },
      },
    };
    const lateRouted: string[] = [];
    const offLate = nativePush.subscribeLinks((id) => lateRouted.push(id));
    offLate();
    resolveLate({ url: 'quant://opportunity/EP-LATE-IGNORED' });
    await Promise.resolve();
    expect(lateRouted).toEqual([]);
  });
});
