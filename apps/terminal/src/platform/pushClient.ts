import { episodeId, type NotificationReceiptInput } from '../contracts';

export interface NativePushDelivery {
  dedupe_key: string;
  revision: number;
  evidence_id: string;
  episode_id?: string | null;
}

export interface UnifiedPushDistributor {
  packageName: string;
  label: string;
}

export interface UnifiedPushRegistrationStatus {
  registered: boolean;
  status: string;
  installation_id: string | null;
  distributor: string | null;
  endpoint_hash: string | null;
  endpoint_redacted: string | null;
  token_prefix: string | null;
  permission_granted: boolean;
  last_error: string | null;
  last_receipt_ms: number | null;
  updated_ms: number | null;
  pending_reconcile_count: number;
}

export interface UnifiedPushRegisterResult {
  status: string;
  installation_id?: string | null;
  distributor?: string | null;
  token_prefix?: string | null;
}

export interface UnifiedPushEndpointEvent {
  installation_id?: string | null;
  distributor?: string | null;
  endpoint_hash?: string | null;
  endpoint_redacted?: string | null;
  updated_ms?: number | null;
}

export interface UnifiedPushFailureEvent {
  reason: string;
}

export interface UnifiedPushUnregisteredEvent {
  updated_ms?: number | null;
}

export interface UnifiedPushReconcileResult {
  triggered: boolean;
  installation_id?: string | null;
  requeued_local_receipts?: number;
  pending_reconcile_count: number;
}

export interface UnifiedPushLifecycleHandlers {
  onEndpointUpdated?: (event: UnifiedPushEndpointEvent) => void;
  onRegistrationFailed?: (event: UnifiedPushFailureEvent) => void;
  onUnregistered?: (event: UnifiedPushUnregisteredEvent) => void;
}

const KEY_RE = /\bkey=([A-Za-z0-9_.:-]{1,128})\b/;
const REV_RE = /\brev=([1-9][0-9]{0,9})\b/;
const EP_RE = /\bepisode=([A-Za-z0-9_.:-]{1,128})\b/;

/** Parse opaque `key=<dedupe_key> rev=<revision>` metadata from an ntfy / UnifiedPush body. */
export function parseQuantPushMessage(
  message: string
): { dedupe_key: string; revision: number; episode_id: string | null } | null {
  if (!message) return null;
  const keyMatch = KEY_RE.exec(message);
  const revMatch = REV_RE.exec(message);
  if (!keyMatch || !revMatch) return null;
  const rev = Number(revMatch[1]);
  if (!Number.isSafeInteger(rev) || rev < 1) return null;
  const epMatch = EP_RE.exec(message);
  return {
    dedupe_key: keyMatch[1],
    revision: rev,
    episode_id: epMatch ? episodeId(epMatch[1]) : null,
  };
}

export interface PushClient {
  episodeFromUrl(url: string): string | null;
  permissionStatus(): string;
  subscribeLinks(handler: (episode: string) => void): () => void;
  subscribeDeviceReceipts?(handler: (receipt: NotificationReceiptInput) => void): () => void;
  getDistributors(): Promise<UnifiedPushDistributor[]>;
  register(distributor?: string, instance?: string): Promise<UnifiedPushRegisterResult>;
  unregister(instance?: string): Promise<{ unregistered: boolean }>;
  getRegistrationStatus(): Promise<UnifiedPushRegistrationStatus>;
  reconcilePendingReceipts(): Promise<UnifiedPushReconcileResult>;
  subscribeLifecycle?(handlers: UnifiedPushLifecycleHandlers): () => void;
}

type ListenerHandle = Promise<{ remove: () => Promise<void> }> | { remove: () => void };

interface CapacitorPushPlugin {
  addListener?(
    eventName: string,
    listenerFunc: (event: Record<string, unknown>) => void
  ): ListenerHandle;
  getDistributors?(): Promise<{ distributors?: unknown[] } | null | undefined>;
  register?(options?: { distributor?: string; instance?: string }): Promise<Record<string, unknown>>;
  unregister?(options?: { instance?: string }): Promise<Record<string, unknown>>;
  getRegistrationStatus?(): Promise<Record<string, unknown>>;
  reconcilePendingReceipts?(): Promise<Record<string, unknown>>;
}

interface CapacitorAppPlugin {
  addListener?(
    eventName: string,
    listenerFunc: (event: Record<string, unknown>) => void
  ): ListenerHandle;
  getLaunchUrl?(): Promise<{ url?: string } | null | undefined>;
}

interface CapacitorWindow {
  Capacitor?: {
    isNativePlatform?: () => boolean;
    Plugins?: {
      PushNotifications?: CapacitorPushPlugin;
      UnifiedPush?: CapacitorPushPlugin;
      App?: CapacitorAppPlugin;
    };
  };
}

function strOrNull(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function numOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function nonNegInt(value: unknown): number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : 0;
}

export class WebPushClient implements PushClient {
  episodeFromUrl(url: string): string | null {
    try {
      const u = new URL(url);
      const fromQuery = episodeId(u.searchParams.get('episode'));
      if (fromQuery) return fromQuery;
      if (u.protocol === 'quant:' && u.hostname === 'opportunity') {
        const segment = u.pathname.split('/').find((part) => part.length > 0);
        if (!segment) return null;
        return episodeId(decodeURIComponent(segment));
      }
      return null;
    } catch {
      return null;
    }
  }

  permissionStatus(): string {
    return typeof Notification === 'undefined' ? 'UNSUPPORTED' : Notification.permission;
  }

  subscribeLinks(handler: (episode: string) => void): () => void {
    const listener = () => {
      const id = this.episodeFromUrl(location.href);
      if (id) handler(id);
    };
    window.addEventListener('popstate', listener);
    return () => window.removeEventListener('popstate', listener);
  }

  async getDistributors(): Promise<UnifiedPushDistributor[]> {
    return [];
  }

  async register(distributor?: string, instance?: string): Promise<UnifiedPushRegisterResult> {
    void distributor;
    void instance;
    return { status: 'UNSUPPORTED' };
  }

  async unregister(instance?: string): Promise<{ unregistered: boolean }> {
    void instance;
    return { unregistered: false };
  }

  async getRegistrationStatus(): Promise<UnifiedPushRegistrationStatus> {
    return {
      registered: false,
      status: 'UNSUPPORTED',
      installation_id: null,
      distributor: null,
      endpoint_hash: null,
      endpoint_redacted: null,
      token_prefix: null,
      permission_granted: this.permissionStatus() === 'granted',
      last_error: null,
      last_receipt_ms: null,
      updated_ms: null,
      pending_reconcile_count: 0,
    };
  }

  async reconcilePendingReceipts(): Promise<UnifiedPushReconcileResult> {
    return { triggered: false, pending_reconcile_count: 0 };
  }

  subscribeLifecycle(handlers: UnifiedPushLifecycleHandlers): () => void {
    void handlers;
    return () => {};
  }
}

/**
 * Capacitor Android / UnifiedPush bridge.
 * Exposes distributor discovery, registration lifecycle, registration status, and post-force-stop
 * reconciliation; emits authentic DEVICE_RECEIPT events only when native Android push reception
 * fires — never fabricates DEVICE_RECEIPT from web browser clicks or reconciliation checks.
 */
export class CapacitorPushClient extends WebPushClient {
  private nativePlugin(): CapacitorPushPlugin | null {
    const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
    if (!cap?.isNativePlatform?.()) return null;
    return cap.Plugins?.UnifiedPush ?? cap.Plugins?.PushNotifications ?? null;
  }

  override permissionStatus(): string {
    const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
    if (cap?.isNativePlatform?.()) return 'CAPACITOR_NATIVE';
    return super.permissionStatus();
  }

  override subscribeLinks(handler: (episode: string) => void): () => void {
    const offWeb = super.subscribeLinks(handler);
    const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
    const app = cap?.Plugins?.App;
    if (!cap?.isNativePlatform?.() || !app) {
      return offWeb;
    }
    let disposed = false;
    const sub = app.addListener?.('appUrlOpen', (ev) => {
      if (disposed) return;
      const id = this.episodeFromUrl(String(ev?.url ?? ''));
      if (id) handler(id);
    });
    if (app.getLaunchUrl) {
      void Promise.resolve(app.getLaunchUrl())
        .then((res) => {
          if (disposed || !res?.url) return;
          const id = this.episodeFromUrl(String(res.url));
          if (id) handler(id);
        })
        .catch(() => {});
    }
    return () => {
      disposed = true;
      offWeb();
      if (sub) {
        void Promise.resolve(sub).then((handle) => handle?.remove?.());
      }
    };
  }

  override async getDistributors(): Promise<UnifiedPushDistributor[]> {
    const plugin = this.nativePlugin();
    if (!plugin?.getDistributors) return [];
    const res = await plugin.getDistributors();
    const raw = Array.isArray(res?.distributors) ? res.distributors : [];
    const out: UnifiedPushDistributor[] = [];
    for (const item of raw) {
      if (!item || typeof item !== 'object') continue;
      const rec = item as Record<string, unknown>;
      const packageName = strOrNull(rec.packageName);
      if (!packageName) continue;
      out.push({ packageName, label: strOrNull(rec.label) ?? packageName });
    }
    return out;
  }

  override async register(distributor?: string, instance?: string): Promise<UnifiedPushRegisterResult> {
    const plugin = this.nativePlugin();
    if (!plugin?.register) return super.register();
    const opts: { distributor?: string; instance?: string } = {};
    if (distributor) opts.distributor = distributor;
    if (instance) opts.instance = instance;
    const res = await plugin.register(opts);
    return {
      status: strOrNull(res?.status) ?? 'PENDING',
      installation_id: strOrNull(res?.installation_id),
      distributor: strOrNull(res?.distributor),
      token_prefix: strOrNull(res?.token_prefix),
    };
  }

  override async unregister(instance?: string): Promise<{ unregistered: boolean }> {
    const plugin = this.nativePlugin();
    if (!plugin?.unregister) return super.unregister();
    const opts: { instance?: string } = {};
    if (instance) opts.instance = instance;
    const res = await plugin.unregister(opts);
    return { unregistered: res?.unregistered === true };
  }

  override async getRegistrationStatus(): Promise<UnifiedPushRegistrationStatus> {
    const plugin = this.nativePlugin();
    if (!plugin?.getRegistrationStatus) return super.getRegistrationStatus();
    const res = await plugin.getRegistrationStatus();
    return {
      registered: res?.registered === true,
      status: strOrNull(res?.status) ?? (res?.registered === true ? 'REGISTERED' : 'UNREGISTERED'),
      installation_id: strOrNull(res?.installation_id),
      distributor: strOrNull(res?.distributor),
      endpoint_hash: strOrNull(res?.endpoint_hash),
      endpoint_redacted: strOrNull(res?.endpoint_redacted),
      token_prefix: strOrNull(res?.token_prefix),
      permission_granted: res?.permission_granted === true,
      last_error: strOrNull(res?.last_error),
      last_receipt_ms: numOrNull(res?.last_receipt_ms),
      updated_ms: numOrNull(res?.updated_ms),
      pending_reconcile_count: nonNegInt(res?.pending_reconcile_count),
    };
  }

  override async reconcilePendingReceipts(): Promise<UnifiedPushReconcileResult> {
    const plugin = this.nativePlugin();
    if (!plugin?.reconcilePendingReceipts) return super.reconcilePendingReceipts();
    const res = await plugin.reconcilePendingReceipts();
    return {
      triggered: res?.triggered === true,
      installation_id: strOrNull(res?.installation_id),
      requeued_local_receipts: nonNegInt(res?.requeued_local_receipts),
      pending_reconcile_count: nonNegInt(res?.pending_reconcile_count),
    };
  }

  override subscribeLifecycle(handlers: UnifiedPushLifecycleHandlers): () => void {
    const plugin = this.nativePlugin();
    if (!plugin?.addListener) return () => {};
    const subs: ListenerHandle[] = [];
    if (handlers.onEndpointUpdated) {
      const fn = handlers.onEndpointUpdated;
      subs.push(
        plugin.addListener('unifiedPushEndpointUpdated', (ev) => {
          fn({
            installation_id: strOrNull(ev?.installation_id),
            distributor: strOrNull(ev?.distributor),
            endpoint_hash: strOrNull(ev?.endpoint_hash),
            endpoint_redacted: strOrNull(ev?.endpoint_redacted),
            updated_ms: numOrNull(ev?.updated_ms),
          });
        })
      );
    }
    if (handlers.onRegistrationFailed) {
      const fn = handlers.onRegistrationFailed;
      subs.push(
        plugin.addListener('unifiedPushRegistrationFailed', (ev) => {
          fn({ reason: strOrNull(ev?.reason) ?? 'REGISTRATION_FAILED' });
        })
      );
    }
    if (handlers.onUnregistered) {
      const fn = handlers.onUnregistered;
      subs.push(
        plugin.addListener('unifiedPushUnregistered', (ev) => {
          fn({ updated_ms: numOrNull(ev?.updated_ms) });
        })
      );
    }
    return () => {
      for (const sub of subs) {
        void Promise.resolve(sub).then((handle) => handle?.remove?.());
      }
    };
  }

  subscribeDeviceReceipts(handler: (receipt: NotificationReceiptInput) => void): () => void {
    const plugin = this.nativePlugin();
    if (!plugin?.addListener) {
      return () => {};
    }
    const handleEvent = (ev: Record<string, unknown>) => {
      const data = (ev.data && typeof ev.data === 'object' ? ev.data : ev) as Record<string, unknown>;
      let dkey = typeof data.dedupe_key === 'string' ? data.dedupe_key : '';
      let rev = typeof data.revision === 'number' ? data.revision : Number(data.revision);
      if ((!dkey || !Number.isSafeInteger(rev) || rev < 1) && typeof data.message === 'string') {
        const parsed = parseQuantPushMessage(data.message);
        if (parsed) {
          dkey = parsed.dedupe_key;
          rev = parsed.revision;
        }
      }
      const rawId = typeof data.id === 'string' && data.id ? `up-${data.id}` : '';
      const evId =
        typeof data.evidence_id === 'string' && data.evidence_id
          ? data.evidence_id
          : rawId || `android-rcpt-${Date.now()}`;
      if (dkey && Number.isSafeInteger(rev) && rev >= 1) {
        handler({
          dedupe_key: dkey,
          revision: rev,
          state: 'DEVICE_RECEIPT',
          evidence_id: evId,
        });
      }
    };
    const sub = plugin.addListener('pushNotificationReceived', handleEvent);
    return () => {
      void Promise.resolve(sub).then((handle) => handle?.remove?.());
    };
  }
}

export function createPushClient(): PushClient {
  const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
  return cap?.isNativePlatform?.() ? new CapacitorPushClient() : new WebPushClient();
}
