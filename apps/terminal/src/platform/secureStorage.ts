export interface SecureStorage {
  getToken(): Promise<string | null>;
  setToken(value: string): Promise<void>;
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

  async getToken(): Promise<string | null> {
    return this.#token;
  }

  async setToken(value: string): Promise<void> {
    this.#token = validatePersonalToken(value);
  }

  async clear(): Promise<void> {
    this.#token = null;
  }
}

/** Capacitor Android native Keystore/Preferences adapter with memory fallback. */
export class CapacitorSecureStorage implements SecureStorage {
  private readonly key = 'quant_personal_api_token';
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

  async clear(): Promise<void> {
    const p = this.plugin();
    await this.fallback.clear();
    if (p) {
      await p.remove({ key: this.key }).catch(() => {});
    }
  }
}

export function createSecureStorage(): SecureStorage {
  const cap = (globalThis as unknown as CapacitorWindow).Capacitor;
  return cap?.isNativePlatform?.() ? new CapacitorSecureStorage() : new MemorySecureStorage();
}
