import { episodeId, type NotificationReceiptInput } from '../contracts';

export interface NativePushDelivery {
  dedupe_key: string;
  revision: number;
  evidence_id: string;
  episode_id?: string | null;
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
}

interface CapacitorPushPlugin {
  addListener?(
    eventName: string,
    listenerFunc: (event: Record<string, unknown>) => void
  ): Promise<{ remove: () => Promise<void> }> | { remove: () => void };
}

interface CapacitorAppPlugin {
  addListener?(
    eventName: string,
    listenerFunc: (event: Record<string, unknown>) => void
  ): Promise<{ remove: () => Promise<void> }> | { remove: () => void };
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
}

/**
 * Capacitor Android / UnifiedPush bridge.
 * Emits authentic DEVICE_RECEIPT events only when native Android push reception fires;
 * never fabricates DEVICE_RECEIPT from web browser clicks.
 */
export class CapacitorPushClient extends WebPushClient {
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

  subscribeDeviceReceipts(handler: (receipt: NotificationReceiptInput) => void): () => void {
    const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
    const plugin = cap?.Plugins?.UnifiedPush ?? cap?.Plugins?.PushNotifications;
    if (!cap?.isNativePlatform?.() || !plugin?.addListener) {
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
