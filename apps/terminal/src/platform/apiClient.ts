import { pairingBase } from './pairing';
import {
  envelope,
  obj,
  unavailable,
  type AiRunInput,
  type AiStreamEvent,
  type CommandInput,
  type Connection,
  type Freshness,
  type NotificationReceiptInput,
  type PreviewInput,
  type Snapshot,
} from '../contracts';
import type { SecureStorage } from './secureStorage';

export interface DataClient {
  get(path: string, signal?: AbortSignal): Promise<Snapshot>;
  preview(input: PreviewInput, signal?: AbortSignal): Promise<Snapshot>;
  submitCommand?(input: CommandInput, signal?: AbortSignal): Promise<Snapshot>;
  ackReceipt?(input: NotificationReceiptInput, signal?: AbortSignal): Promise<Snapshot>;
  runAi?(
    input: AiRunInput,
    onEvent?: (ev: AiStreamEvent) => void,
    signal?: AbortSignal
  ): Promise<Snapshot>;
}

export class ApiError extends Error {
  constructor(
    readonly snapshot: Snapshot,
    readonly status: number
  ) {
    super(snapshot.reason || 'REQUEST_FAILED');
  }
}

export function validateBase(value: string) {
  const u = new URL(value);
  if (
    u.username ||
    u.password ||
    u.search ||
    u.hash ||
    !(u.protocol === 'https:' || (u.protocol === 'http:' && ['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname)))
  ) {
    throw Error('API_BASE_REQUIRES_HTTPS_OR_LOOPBACK');
  }
  return u.href.replace(/\/$/, '');
}

export interface SseFrame {
  id?: string;
  event: string;
  data: unknown;
}

export class SseParser {
  private buffer = '';
  private data: string[] = [];
  private id?: string;
  private event = 'message';

  push(chunk: string, finish = false): SseFrame[] {
    this.buffer += chunk;
    const out: SseFrame[] = [];
    for (;;) {
      const n = this.buffer.search(/[\r\n]/);
      if (n < 0) break;
      if (this.buffer[n] === '\r' && n === this.buffer.length - 1 && !finish) break;
      const line = this.buffer.slice(0, n);
      const skip = this.buffer[n] === '\r' && this.buffer[n + 1] === '\n' ? 2 : 1;
      this.buffer = this.buffer.slice(n + skip);
      if (!line) {
        if (this.data.length) {
          out.push({ id: this.id, event: this.event, data: JSON.parse(this.data.join('\n')) });
        }
        this.data = [];
        this.id = undefined;
        this.event = 'message';
        continue;
      }
      if (line.startsWith(':')) continue;
      const i = line.indexOf(':');
      const key = i < 0 ? line : line.slice(0, i);
      const val = i < 0 ? '' : line.slice(i + 1).replace(/^ /, '');
      if (key === 'data') this.data.push(val);
      else if (key === 'id' && !val.includes('\0')) this.id = val;
      else if (key === 'event') this.event = val;
      if (this.data.join('').length > 65536) throw Error('SSE_FRAME_TOO_LARGE');
    }
    if (this.buffer.length > 65536) throw Error('SSE_LINE_TOO_LARGE');
    return out;
  }
}

const validGet =
  /^\/v1\/(health|market|bars\?[^#]+|opportunities(?:\/[A-Za-z0-9_.%:-]+)?|risk|execution|incidents|ops|notifications(?:\?unacknowledged_critical=(?:true|false))?|attribution(?:\?[^#]+)?|ai\/memory(?:\?[^#]+)?)$/;

function isValidQueryRoute(path: string): boolean {
  if (!path.includes('?')) return true;
  if (path.startsWith('/v1/bars?')) {
    return /^\/v1\/bars\?symbol=(BTCUSDT|ETHUSDT|SOLUSDT|HYPEUSDT|LINKUSDT)&frame=(5m|15m|1h|4h|1d)&limit=([1-9]\d{0,2})$/.test(
      path
    );
  }
  if (path.startsWith('/v1/notifications?')) {
    return /^\/v1\/notifications\?unacknowledged_critical=(true|false)$/.test(path);
  }
  if (path.startsWith('/v1/attribution?')) {
    return /^\/v1\/attribution\?(symbol=(BTCUSDT|ETHUSDT|SOLUSDT|HYPEUSDT|LINKUSDT)|episode_id=[A-Za-z0-9_.%:-]{1,128})(&(?:symbol=(BTCUSDT|ETHUSDT|SOLUSDT|HYPEUSDT|LINKUSDT)|episode_id=[A-Za-z0-9_.%:-]{1,128}))?$/.test(
      path
    );
  }
  if (path.startsWith('/v1/ai/memory?')) {
    return /^\/v1\/ai\/memory\?[A-Za-z0-9_=&.%:-]{1,256}$/.test(path);
  }
  return false;
}

function gap(previous: string | undefined, next: string) {
  if (!previous) return false;
  const a = previous.match(/^([a-f0-9]+):([01]):(\d+)$/);
  const b = next.match(/^([a-f0-9]+):([01]):(\d+)$/);
  if (!a || !b) return true;
  return a[1] !== b[1] || a[2] !== b[2] || BigInt(b[3]) !== BigInt(a[3]) + 1n;
}

function delay(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal.addEventListener('abort', done, { once: true });
  });
}

export interface StreamCallbacks {
  cursor?: (value: string) => void;
  status: (s: Connection) => void;
  snapshot: () => Promise<void>;
  changed: (event: string) => Promise<void>;
  auth: (state: Freshness) => void;
}

export class ApiClient implements DataClient {
  private base: string;
  onUnauthorized?: () => void;

  constructor(
    base: string,
    private storage: SecureStorage,
    private fetcher: typeof fetch = (input, init) => globalThis.fetch(input, init)
  ) {
    this.base = validateBase(base);
  }

  private isLoopback(): boolean {
    const u = new URL(this.base);
    return ['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname);
  }

  private async headers(auth: boolean) {
    const h = new Headers({ Accept: 'application/json' });
    if (auth) {
      const token = await this.storage.getToken();
      if (token) {
        h.set('Authorization', 'Bearer ' + token);
      } else if (!this.isLoopback()) {
        throw new ApiError(unavailable('UNAVAILABLE', 'BEARER_REQUIRED'), 401);
      }
    }
    return h;
  }

  private async json(
    path: string,
    signal?: AbortSignal,
    body?: unknown,
    extraHeaders?: Record<string, string>
  ): Promise<Snapshot> {
    const headers = await this.headers(path !== '/v1/health');
    if (body !== undefined) headers.set('Content-Type', 'application/json');
    if (extraHeaders) {
      for (const [k, v] of Object.entries(extraHeaders)) headers.set(k, v);
    }
    const timeout = AbortSignal.timeout(15000);
    const fn = this.fetcher;
    const r = await fn(this.base + path, {
      method: body !== undefined ? 'POST' : 'GET',
      headers,
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'error',
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    if (r.status === 401 || r.status === 403) this.onUnauthorized?.();
    let s: Snapshot;
    try {
      s = envelope(await r.json());
    } catch {
      throw new ApiError(unavailable('UNAVAILABLE', 'INVALID_RESPONSE'), r.status);
    }
    if (!r.ok) {
      if (body !== undefined && r.status === 422 && Array.isArray(s.rejection_reasons)) return s;
      throw new ApiError(s, r.status);
    }
    return s;
  }

  get(path: string, signal?: AbortSignal) {
    if (!validGet.test(path) || !isValidQueryRoute(path)) {
      return Promise.reject(Error('ROUTE_NOT_ALLOWED'));
    }
    return this.json(path, signal);
  }

  preview(input: PreviewInput, signal?: AbortSignal) {
    return this.json('/v1/trade/preview', signal, input);
  }

  submitCommand(input: CommandInput, signal?: AbortSignal) {
    return this.json(
      '/v1/commands',
      signal,
      { command_version: 'INFRA20_CMD_V1', ...input },
      { 'X-Idempotency-Key': input.idempotency_key }
    );
  }

  ackReceipt(input: NotificationReceiptInput, signal?: AbortSignal) {
    return this.json('/v1/notifications/receipt', signal, input);
  }

  async runAi(
    input: AiRunInput,
    onEvent?: (ev: AiStreamEvent) => void,
    signal?: AbortSignal
  ): Promise<Snapshot> {
    const useStream = input.stream !== false;
    if (!useStream) {
      return this.json('/v1/ai/runs', signal, { ...input, stream: false });
    }
    const headers = await this.headers(true);
    headers.set('Content-Type', 'application/json');
    headers.set('Accept', 'text/event-stream');
    const timeout = AbortSignal.timeout(30000);
    const fn = this.fetcher;
    const r = await fn(this.base + '/v1/ai/runs', {
      method: 'POST',
      headers,
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      credentials: 'omit',
      cache: 'no-store',
      redirect: 'error',
      body: JSON.stringify({ ...input, stream: true }),
    });
    if (!r.ok) {
      if (r.status === 401 || r.status === 403) this.onUnauthorized?.();
      let s = unavailable('UNAVAILABLE', 'AI_RUN_FAILED');
      try {
        s = envelope(await r.json());
      } catch {
        /* sanitized */
      }
      throw new ApiError(s, r.status);
    }
    if (!r.body || !r.headers.get('content-type')?.includes('text/event-stream')) {
      return envelope(await r.json());
    }
    const reader = r.body.getReader();
    const decoder = new TextDecoder();
    const parser = new SseParser();
    let finalSnapshot: Snapshot | null = null;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        const frames = done
          ? parser.push(decoder.decode(), true)
          : parser.push(decoder.decode(value, { stream: true }));
        for (const f of frames) {
          const evData = obj(f.data);
          onEvent?.({ id: f.id, event: f.event, data: evData });
          if (f.event === 'run_completed') {
            finalSnapshot = envelope(evData);
          }
        }
        if (done) break;
      }
    } finally {
      await reader.cancel().catch(() => {});
      reader.releaseLock();
    }
    return finalSnapshot || unavailable('UNAVAILABLE', 'AI_STREAM_INCOMPLETE');
  }

  async stream(cb: StreamCallbacks, signal: AbortSignal, backoff = 500) {
    let cursor: string | undefined;
    let wait = backoff;
    while (!signal.aborted) {
      cb.status('RECONNECTING');
      try {
        const headers = await this.headers(true);
        headers.set('Accept', 'text/event-stream');
        if (cursor) headers.set('Last-Event-ID', cursor);
        const fn = this.fetcher;
        const r = await fn(this.base + '/v1/events', {
          headers,
          signal,
          credentials: 'omit',
          cache: 'no-store',
          redirect: 'error',
        });
        if (signal.aborted) return;
        if (!r.ok) {
          if (r.status === 401 || r.status === 403) {
            let s = unavailable();
            try {
              s = envelope(await r.json());
            } catch {
              /* sanitized */
            }
            if (!signal.aborted) cb.auth(s.freshness_status);
            break;
          }
          throw Error('SSE_HTTP');
        }
        if (!r.body || !r.headers.get('content-type')?.includes('text/event-stream')) {
          throw Error('SSE_BODY');
        }
        if (cursor) cb.status('LIVE_SSE');
        const reader = r.body.getReader();
        const decoder = new TextDecoder();
        const parser = new SseParser();
        try {
          for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            for (const f of parser.push(decoder.decode(value, { stream: true }))) {
              if (signal.aborted) return;
              if (f.event === 'auth_required') {
                let s = unavailable();
                try {
                  s = envelope(f.data);
                } catch {
                  /* fail closed */
                }
                cb.auth(s.freshness_status);
                return;
              }
              if (f.id === cursor && f.event !== 'snapshot_required') continue;
              if (f.event === 'snapshot_required' || (f.id && gap(cursor, f.id))) {
                await cb.snapshot();
              } else if (f.event.endsWith('_changed')) {
                if (f.id === cursor) continue;
                await cb.changed(f.event);
              } else {
                continue;
              }
              if (signal.aborted) return;
              if (f.id && /^[a-f0-9]+:[01]:\d+$/.test(f.id)) { cursor = f.id; cb.cursor?.(cursor); }
              cb.status('LIVE_SSE');
              wait = backoff;
            }
          }
        } finally {
          await reader.cancel().catch(() => {});
          reader.releaseLock();
        }
      } catch (e) {
        if (signal.aborted) break;
        if (e instanceof ApiError && e.status === 401) {
          cb.auth(e.snapshot.freshness_status);
          break;
        }
      }
      if (!signal.aborted) {
        cb.status('OFFLINE');
        await delay(wait, signal);
        wait = Math.min(wait * 2, 15000);
      }
    }
  }
}

/** Probe a draft connection without changing saved credentials or the active stream. */
export async function probeApiHealth(base: string, token = '') {
  const start = performance.now();
  try {
    const headers = new Headers({ Accept: 'application/json' });
    if (token.trim()) headers.set('Authorization', 'Bearer ' + token.trim());
    const response = await globalThis.fetch(validateBase(base) + '/v1/health', {
      method: 'GET', headers, credentials: 'omit', redirect: 'error', cache: 'no-store',
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) return { ok: false, reason: [401,403].includes(response.status) ? '访问口令无效' : '服务暂不可用' } as const;
    const data = envelope(await response.json());
    if (data.liveness !== 'OK' || data.freshness_status !== 'AVAILABLE')
      return { ok: false, reason: '服务状态异常' } as const;
    return { ok: true, latency_ms: Math.round(performance.now() - start), liveness: data.liveness,
      trade_mode: data.trade_mode, auth_mode: data.auth_mode } as const;
  } catch {
    return { ok: false, reason: '无法连接，请检查服务地址与网络' } as const;
  }
}

/** An exchange never carries credentials from the previously connected server. */
export async function exchangePairingCode(base: string, code: string) {
  try {
    if (!/^[A-Za-z0-9_-]{4,256}$/.test(code)) throw Error();
    const response = await globalThis.fetch(pairingBase(base) + '/v1/auth/pair/exchange', {
      method: 'POST', body: JSON.stringify({ code }), headers: { 'Content-Type': 'application/json' },
      redirect: 'error', cache: 'no-store', credentials: 'omit', signal: AbortSignal.timeout(10000),
    });
    if (response.status === 404) return { ok: false, reason: '服务端尚未启用短码配对，请手动输入访问口令' } as const;
    if ([401, 410].includes(response.status)) return { ok: false, reason: '配对码无效或已过期' } as const;
    if (!response.ok) return { ok: false, reason: '配对服务暂不可用' } as const;
    const { token } = obj(await response.json());
    if (typeof token !== 'string' || !/^[!-~]+$/.test(token)) {
      return { ok: false, reason: '配对响应无效，请重新获取配对码' } as const;
    }
    return { ok: true, token } as const;
  } catch {
    return { ok: false, reason: '无法连接配对服务，请检查网络' } as const;
  }
}
