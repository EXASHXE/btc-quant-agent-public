import { episodeId, type NotificationReceiptInput } from '../contracts';

export interface NativePushDelivery {
  dedupe_key: string;
  revision: number;
  evidence_id: string;
  episode_id?: string | null;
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

interface CapacitorWindow {
  Capacitor?: {
    isNativePlatform?: () => boolean;
    Plugins?: {
      PushNotifications?: CapacitorPushPlugin;
      UnifiedPush?: CapacitorPushPlugin;
    };
  };
}

export class WebPushClient implements PushClient {
  episodeFromUrl(url: string): string | null {
    try {
      return episodeId(new URL(url).searchParams.get('episode'));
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

  subscribeDeviceReceipts(handler: (receipt: NotificationReceiptInput) => void): () => void {
    const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
    const plugin = cap?.Plugins?.UnifiedPush ?? cap?.Plugins?.PushNotifications;
    if (!cap?.isNativePlatform?.() || !plugin?.addListener) {
      return () => {};
    }
    const handleEvent = (ev: Record<string, unknown>) => {
      const data = (ev.data && typeof ev.data === 'object' ? ev.data : ev) as Record<string, unknown>;
      const dkey = typeof data.dedupe_key === 'string' ? data.dedupe_key : '';
      const rev = typeof data.revision === 'number' ? data.revision : Number(data.revision);
      const evId =
        typeof data.evidence_id === 'string' && data.evidence_id
          ? data.evidence_id
          : `android-rcpt-${Date.now()}`;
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
