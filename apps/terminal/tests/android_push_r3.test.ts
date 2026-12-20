import { createElement } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import {
  CapacitorPushClient,
  WebPushClient,
} from '../src/platform/pushClient';
import { SettingsSheet } from '../src/r42/SettingsSheet';
import { push, type Service } from '../src/r42/session';
import { adaptApi } from '../src/adapters/apiAdapter';

vi.mock('@capacitor/app', () => ({ App: { getInfo: vi.fn(async () => ({ version: '1.0.0' })) } }));
vi.mock('@capacitor/local-notifications', () => ({
  LocalNotifications: { checkPermissions: vi.fn(async () => ({ display: 'granted' })) },
}));

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  delete (globalThis as Record<string, unknown>).Capacitor;
});

const forbiddenEnglish =
  /UNREGISTERED|REGISTRATION_FAILED|NEW_ENDPOINT|DEVICE_RECEIPT|PROVIDER_ACK|NO_DISTRIBUTOR_FOUND|CAPACITOR_NATIVE|[A-Z]+_[A-Z]+/;

function makeService(overrides: Partial<Service> = {}): Service {
  return {
    client: null,
    base: null,
    status: 'OFFLINE',
    cursor: '',
    receiptError: false,
    change: vi.fn(async () => {}),
    refresh: vi.fn(),
    data: adaptApi({}),
    connected: false,
    bars: [],
    mode: undefined,
    ...overrides,
  };
}

describe('PKG-INFRA20-ANDROID-PUSH-R3 PushClient lifecycle', () => {
  it('provides graceful WebPushClient fallback and never fabricates DEVICE_RECEIPT', async () => {
    const web = new WebPushClient();
    expect(await web.getDistributors()).toEqual([]);
    expect(await web.register('io.heckel.ntfy')).toEqual({ status: 'UNSUPPORTED' });
    expect(await web.unregister()).toEqual({ unregistered: false });
    const st = await web.getRegistrationStatus();
    expect(st.registered).toBe(false);
    expect(st.status).toBe('UNSUPPORTED');
    expect(st.pending_reconcile_count).toBe(0);
    expect(await web.reconcilePendingReceipts()).toEqual({
      triggered: false,
      pending_reconcile_count: 0,
    });
    const off = web.subscribeLifecycle({});
    expect(() => off()).not.toThrow();
  });

  it('bridges all Capacitor UnifiedPush methods and lifecycle listeners cleanly', async () => {
    const listeners = new Map<string, (ev: Record<string, unknown>) => void>();
    const removeSpy = vi.fn(async () => {});
    const registerSpy = vi.fn(async (opts?: { distributor?: string }) => ({
      status: 'PENDING',
      installation_id: 'android-123',
      distributor: opts?.distributor ?? 'io.heckel.ntfy',
      token_prefix: 'up-abc12...',
    }));
    const unregisterSpy = vi.fn(async () => ({ unregistered: true }));
    const reconcileSpy = vi.fn(async () => ({
      triggered: true,
      installation_id: 'android-123',
      requeued_local_receipts: 1,
      pending_reconcile_count: 2,
    }));

    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
      Plugins: {
        UnifiedPush: {
          getDistributors: async () => ({
            distributors: [
              { packageName: 'io.heckel.ntfy', label: 'ntfy' },
              { packageName: 'org.unifiedpush.distributor.sunup', label: 'Sunup' },
            ],
          }),
          register: registerSpy,
          unregister: unregisterSpy,
          getRegistrationStatus: async () => ({
            registered: true,
            status: 'REGISTERED',
            installation_id: 'android-123',
            distributor: 'io.heckel.ntfy',
            endpoint_hash: 'a'.repeat(64),
            endpoint_redacted: 'https://ntfy.private.ts.net/***7890',
            token_prefix: 'up-abc12...',
            permission_granted: true,
            last_error: null,
            last_receipt_ms: 1766275200000,
            updated_ms: 1766275190000,
            pending_reconcile_count: 1,
          }),
          reconcilePendingReceipts: reconcileSpy,
          addListener: (name: string, fn: (ev: Record<string, unknown>) => void) => {
            listeners.set(name, fn);
            return Promise.resolve({ remove: removeSpy });
          },
        },
      },
    };

    const native = new CapacitorPushClient();
    const dists = await native.getDistributors();
    expect(dists).toEqual([
      { packageName: 'io.heckel.ntfy', label: 'ntfy' },
      { packageName: 'org.unifiedpush.distributor.sunup', label: 'Sunup' },
    ]);

    const regRes = await native.register('io.heckel.ntfy');
    expect(registerSpy).toHaveBeenCalledWith({ distributor: 'io.heckel.ntfy' });
    expect(regRes.status).toBe('PENDING');

    const status = await native.getRegistrationStatus();
    expect(status.registered).toBe(true);
    expect(status.endpoint_redacted).toBe('https://ntfy.private.ts.net/***7890');
    expect(status.permission_granted).toBe(true);
    expect(status.pending_reconcile_count).toBe(1);

    const rec = await native.reconcilePendingReceipts();
    expect(reconcileSpy).toHaveBeenCalledTimes(1);
    expect(rec.triggered).toBe(true);
    expect(rec.pending_reconcile_count).toBe(2);

    const updatedEvents: unknown[] = [];
    const failedEvents: unknown[] = [];
    const unregEvents: unknown[] = [];
    const off = native.subscribeLifecycle({
      onEndpointUpdated: (ev) => updatedEvents.push(ev),
      onRegistrationFailed: (ev) => failedEvents.push(ev),
      onUnregistered: (ev) => unregEvents.push(ev),
    });

    listeners.get('unifiedPushEndpointUpdated')?.({
      installation_id: 'android-123',
      distributor: 'io.heckel.ntfy',
      endpoint_hash: 'b'.repeat(64),
      endpoint_redacted: 'https://ntfy.private.ts.net/***9999',
      updated_ms: 1766275300000,
    });
    listeners.get('unifiedPushRegistrationFailed')?.({ reason: 'NETWORK_ERROR' });
    listeners.get('unifiedPushUnregistered')?.({ updated_ms: 1766275400000 });

    expect(updatedEvents).toHaveLength(1);
    expect(failedEvents).toEqual([{ reason: 'NETWORK_ERROR' }]);
    expect(unregEvents).toEqual([{ updated_ms: 1766275400000 }]);

    expect(await native.unregister()).toEqual({ unregistered: true });
    expect(unregisterSpy).toHaveBeenCalledTimes(1);

    off();
    await waitFor(() => expect(removeSpy).toHaveBeenCalledTimes(3));
  });
});

describe('SettingsSheet pure-Chinese UnifiedPush controls', () => {
  it('renders distributor selector, registration/unregistration, redacted endpoint, and manual reconciliation in pure Chinese', async () => {
    (globalThis as Record<string, unknown>).Capacitor = {
      isNativePlatform: () => true,
    };

    let registered = false;
    vi.spyOn(push, 'getDistributors').mockResolvedValue([
      { packageName: 'io.heckel.ntfy', label: 'ntfy 分发器' },
    ]);
    vi.spyOn(push, 'getRegistrationStatus').mockImplementation(async () => ({
      registered,
      status: registered ? 'REGISTERED' : 'UNREGISTERED',
      installation_id: 'android-ui-1',
      distributor: registered ? 'io.heckel.ntfy' : null,
      endpoint_hash: registered ? 'c'.repeat(64) : null,
      endpoint_redacted: registered ? 'https://ntfy.private.ts.net/***4321' : null,
      token_prefix: registered ? 'up-12345...' : null,
      permission_granted: true,
      last_error: null,
      last_receipt_ms: null,
      updated_ms: null,
      pending_reconcile_count: registered ? 1 : 0,
    }));
    const regSpy = vi.spyOn(push, 'register').mockImplementation(async () => {
      registered = true;
      return { status: 'PENDING', distributor: 'io.heckel.ntfy' };
    });
    const unregSpy = vi.spyOn(push, 'unregister').mockImplementation(async () => {
      registered = false;
      return { unregistered: true };
    });
    const recSpy = vi.spyOn(push, 'reconcilePendingReceipts').mockResolvedValue({
      triggered: true,
      pending_reconcile_count: 1,
    });
    vi.spyOn(push, 'subscribeLifecycle').mockReturnValue(() => {});

    render(
      createElement(SettingsSheet, {
        service: makeService(),
        mobile: true,
        close: () => {},
        theme: 'ouroboros',
        setTheme: () => {},
        texture: 'standard',
        setTexture: () => {},
        hidden: false,
        setHidden: () => {},
        layout: 'cards',
        setLayout: () => {},
        interval: 30,
        setInterval: () => {},
        openEpisode: () => {},
      })
    );

    const dialog = within(screen.getByRole('dialog', { name: '设置' }));
    await dialog.findByText(/推送通道 · 未注册/);
    expect(dialog.getByLabelText('推送分发器')).toBeTruthy();
    expect(document.body.textContent).not.toMatch(forbiddenEnglish);

    fireEvent.click(dialog.getByRole('button', { name: '注册推送' }));
    await waitFor(() => expect(regSpy).toHaveBeenCalledWith('io.heckel.ntfy'));
    await dialog.findByText(/推送通道 · 已注册/);
    expect(dialog.getByText(/推送端点 · https:\/\/ntfy\.private\.ts\.net\/\*\*\*4321/)).toBeTruthy();
    expect(dialog.getByText(/待补核对 · 1 条/)).toBeTruthy();
    expect(document.body.textContent).not.toMatch(forbiddenEnglish);

    fireEvent.click(dialog.getByRole('button', { name: '补查遗漏告警' }));
    await waitFor(() => expect(recSpy).toHaveBeenCalledTimes(1));
    await dialog.findByText(/已触发重启补查，仍有 1 条待核对记录/);
    expect(document.body.textContent).not.toMatch(forbiddenEnglish);

    fireEvent.click(dialog.getByRole('button', { name: '注销推送' }));
    await waitFor(() => expect(unregSpy).toHaveBeenCalledTimes(1));
    await dialog.findByText(/推送通道 · 未注册/);
    expect(document.body.textContent).not.toMatch(forbiddenEnglish);
  });
});
