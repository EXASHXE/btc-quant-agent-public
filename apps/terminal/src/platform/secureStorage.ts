export const TOKEN_STORAGE_KEY = 'quant_personal_api_token';
export const API_BASE_STORAGE_KEY = 'quant_api_base_url';

export interface SecureStorage {
  getToken(): Promise<string | null>;
  setToken(value: string): Promise<void>;
  getApiBaseUrl(): Promise<string | null>;
  setApiBaseUrl(url: string | null): Promise<void>;
  clear(): Promise<void>;
}

interface CapacitorPreferencesPlugin {
  get(opts: { key: string }): Promise<{ value: string | null }>;
  set(opts: { key: string; value: string }): Promise<void>;
  remove(opts: { key: string }): Promise<void>;
}

interface CapacitorWindow {
  Capacitor?: {
    isNativePlatform?: () => boolean;
    Plugins?: {
      Preferences?: CapacitorPreferencesPlugin;
      SecureStoragePlugin?: CapacitorPreferencesPlugin;
    };
  };
}

export function isNativeCapacitor(): boolean {
  const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
  return Boolean(cap?.isNativePlatform?.());
}

function validatePersonalToken(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  if (/\s/.test(trimmed) || trimmed.length > 512) {
    throw Error('INVALID_TOKEN_FORMAT');
  }
  return trimmed;
}

/** Per-instance volatile storage for Web; supports optional empty token for LOCAL_LOOPBACK. */
export class MemorySecureStorage implements SecureStorage {
  #token: string | null = null;
  #apiBaseUrl: string | null = null;

  async getToken(): Promise<string | null> {
    return this.#token;
  }

  async setToken(value: string): Promise<void> {
    this.#token = validatePersonalToken(value);
  }

  async getApiBaseUrl(): Promise<string | null> {
    return this.#apiBaseUrl;
  }

  async setApiBaseUrl(url: string | null): Promise<void> {
    this.#apiBaseUrl = url ? url.trim() || null : null;
  }

  async clear(): Promise<void> {
    this.#token = null;
    this.#apiBaseUrl = null;
  }
}

/**
 * Capacitor Android native Preferences/Keystore adapter with memory fallback.
 * Persists `quant_api_base_url` and `quant_personal_api_token` in `CapacitorStorage`
 * so native background UnifiedPush/ntfy receipt workers can post DEVICE_RECEIPT even when
 * the WebView is killed or after device reboot.
 */
export class CapacitorSecureStorage implements SecureStorage {
  private readonly key = TOKEN_STORAGE_KEY;
  private readonly apiBaseKey = API_BASE_STORAGE_KEY;
  private fallback = new MemorySecureStorage();

  private plugin(): CapacitorPreferencesPlugin | null {
    const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
    if (!cap?.isNativePlatform?.()) return null;
    return cap.Plugins?.SecureStoragePlugin ?? cap.Plugins?.Preferences ?? null;
  }

  async getToken(): Promise<string | null> {
    const p = this.plugin();
    if (!p) return this.fallback.getToken();
    try {
      const res = await p.get({ key: this.key });
      return res.value || null;
    } catch {
      return this.fallback.getToken();
    }
  }

  async setToken(value: string): Promise<void> {
    const clean = validatePersonalToken(value);
    const p = this.plugin();
    if (!p) {
      await this.fallback.setToken(clean ?? '');
      return;
    }
    if (clean === null) {
      await p.remove({ key: this.key });
    } else {
      await p.set({ key: this.key, value: clean });
    }
  }

  async getApiBaseUrl(): Promise<string | null> {
    const p = this.plugin();
    if (!p) return this.fallback.getApiBaseUrl();
    try {
      const res = await p.get({ key: this.apiBaseKey });
      return res.value || null;
    } catch {
      return this.fallback.getApiBaseUrl();
    }
  }

  async setApiBaseUrl(url: string | null): Promise<void> {
    const clean = url ? url.trim() || null : null;
    const p = this.plugin();
    if (!p) {
      await this.fallback.setApiBaseUrl(clean);
      return;
    }
    if (clean === null) {
      await p.remove({ key: this.apiBaseKey });
    } else {
      await p.set({ key: this.apiBaseKey, value: clean });
    }
  }

  async clear(): Promise<void> {
    const p = this.plugin();
    await this.fallback.clear();
    if (p) {
      await p.remove({ key: this.key }).catch(() => {});
      await p.remove({ key: this.apiBaseKey }).catch(() => {});
    }
  }
}

export function createSecureStorage(): SecureStorage {
  return isNativeCapacitor() ? new CapacitorSecureStorage() : new MemorySecureStorage();
}
