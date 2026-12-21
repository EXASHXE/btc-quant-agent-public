export interface AppLifecycle {
  onResume(callback: () => void): () => void;
  onBackButton(callback: () => boolean): () => void;
}

interface ListenerHandle {
  remove: () => Promise<void> | void;
}

interface CapacitorAppPlugin {
  addListener?(
    eventName: 'appStateChange',
    listenerFunc: (state: { isActive: boolean }) => void
  ): Promise<ListenerHandle> | ListenerHandle;
  addListener?(
    eventName: 'backButton',
    listenerFunc: (state: { canGoBack: boolean }) => void
  ): Promise<ListenerHandle> | ListenerHandle;
  minimizeApp?: () => Promise<void> | void;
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

  onBackButton(callback: () => boolean): () => void {
    void callback;
    return () => {};
  }
}

/** Capacitor Android native lifecycle hook triggering REST/SSE resync on app resume and back gesture routing. */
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

  override onBackButton(callback: () => boolean): () => void {
    const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
    const appPlugin = cap?.Plugins?.App;
    if (!cap?.isNativePlatform?.() || !appPlugin?.addListener) {
      return () => {};
    }
    const sub = appPlugin.addListener('backButton', () => {
      const handled = callback();
      if (!handled) {
        void appPlugin.minimizeApp?.();
      }
    });
    return () => {
      void Promise.resolve(sub).then((handle) => handle?.remove?.());
    };
  }
}

export function createAppLifecycle(): AppLifecycle {
  const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
  return cap?.isNativePlatform?.() ? new CapacitorLifecycle() : new WebLifecycle();
}
