import type { ResolvedTheme } from '../r42/helpers';

export interface SystemBarStyle {
  color: string;
  isLight: boolean;
}

const THEME_SYSTEM_BAR_COLORS: Record<ResolvedTheme, SystemBarStyle> = {
  ouroboros: { color: '#080D0B', isLight: false },
  ancient: { color: '#090D0A', isLight: false },
  'ancient-light': { color: '#F3EFE4', isLight: true },
  light: { color: '#F8F7F3', isLight: true },
  dark: { color: '#171420', isLight: false },
  green: { color: '#111511', isLight: false },
};

interface QuantSystemUiPlugin {
  setSystemBars?: (options: SystemBarStyle) => Promise<unknown> | unknown;
}

interface CapacitorWindow {
  Capacitor?: {
    isNativePlatform?: () => boolean;
    Plugins?: {
      QuantSystemUi?: QuantSystemUiPlugin;
    };
  };
}

export function syncSystemBarsForTheme(theme: ResolvedTheme): void {
  const style = THEME_SYSTEM_BAR_COLORS[theme];

  if (typeof document !== 'undefined' && document.head) {
    let meta = document.head.querySelector('meta[name="theme-color"]') as HTMLMetaElement | null;
    if (!meta) {
      meta = document.createElement('meta');
      meta.setAttribute('name', 'theme-color');
      document.head.appendChild(meta);
    }
    meta.setAttribute('content', style.color);
  }

  const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
  const setSystemBars = cap?.Plugins?.QuantSystemUi?.setSystemBars;
  if (!cap?.isNativePlatform?.() || typeof setSystemBars !== 'function') {
    return;
  }

  try {
    const result = setSystemBars(style);
    if (result && typeof (result as Promise<unknown>).catch === 'function') {
      (result as Promise<unknown>).catch(() => undefined);
    }
  } catch {
    // Ignore native bridge failures outside supported Android WebView contexts.
  }
}
