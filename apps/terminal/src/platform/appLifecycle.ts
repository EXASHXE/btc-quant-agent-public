export interface AppLifecycle {
  onResume(callback: () => void): () => void;
}

interface CapacitorAppPlugin {
  addListener?(
    eventName: 'appStateChange',
    listenerFunc: (state: { isActive: boolean }) => void
  ): Promise<{ remove: () => Promise<void> }> | { remove: () => void };
}

interface CapacitorWindow {
  Capacitor?: {
    isNativePlatform?: () => boolean;
    Plugins?: {
      App?: CapacitorAppPlugin;
    };
  };
}

export class WebLifecycle implements AppLifecycle {
  onResume(callback: () => void): () => void {
    const f = () => {
      if (document.visibilityState === 'visible') callback();
    };
    document.addEventListener('visibilitychange', f);
    window.addEventListener('pageshow', f);
    window.addEventListener('online', f);
    return () => {
      document.removeEventListener('visibilitychange', f);
      window.removeEventListener('pageshow', f);
      window.removeEventListener('online', f);
    };
  }
}

/** Capacitor Android native lifecycle hook triggering REST/SSE resync on app resume. */
export class CapacitorLifecycle extends WebLifecycle {
  override onResume(callback: () => void): () => void {
    const offWeb = super.onResume(callback);
    const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
    const appPlugin = cap?.Plugins?.App;
    if (!cap?.isNativePlatform?.() || !appPlugin?.addListener) {
      return offWeb;
    }
    const sub = appPlugin.addListener('appStateChange', (state) => {
      if (state.isActive) callback();
    });
    return () => {
      offWeb();
      void Promise.resolve(sub).then((handle) => handle?.remove?.());
    };
  }
}

export function createAppLifecycle(): AppLifecycle {
  const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
  return cap?.isNativePlatform?.() ? new CapacitorLifecycle() : new WebLifecycle();
}
