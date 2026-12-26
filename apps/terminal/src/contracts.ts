export type Freshness = 'AVAILABLE' | 'STALE' | 'UNAVAILABLE' | 'REVOKED';
export type Connection = 'LIVE_SSE' | 'RECONNECTING' | 'OFFLINE';
export type ThemeName = 'ouroboros' | 'ancient-light';
export type TradeMode = 'DISABLED' | 'SIMULATION' | 'LIVE_PILOT';
export type Frame = '5m' | '15m' | '1h' | '4h' | '1d';
export const frames: Frame[] = ['5m', '15m', '1h', '4h', '1d'];
export const symbols = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'HYPEUSDT', 'LINKUSDT'] as const;
export type SymbolName = (typeof symbols)[number];

export interface Envelope {
  schema_version: 'INFRA20_V1';
  as_of_ms: number | null;
  freshness_status: Freshness;
  provenance: unknown;
  reason?: string;
}

export type Wire = Record<string, unknown>;
export type Snapshot = Envelope & Wire;

export interface ExitPolicyInput {
  policy_kind: string;
  has_fixed_tp: boolean;
  hard_stop_required: boolean;
  max_hold_bars?: number | null;
  summary?: string | null;
}

export interface PreviewInput {
  intent_id: string;
  revision: number;
  symbol: string;
  side: 'BUY' | 'SELL';
  order_type: 'LIMIT' | 'MARKET' | 'POST_ONLY_TTL';
  quantity: string | null;
  limit_price: string | null;
  reference_price: string | null;
  sl_price: string;
  tp_targets: { price: string; fraction: string }[];
  rules: {
    tick_size: string;
    step_size: string;
    min_qty: string;
    max_qty: string;
    min_notional: string;
    min_price: string;
    max_price: string;
    taker_fee_rate: string;
    maker_fee_rate: string;
  };
  risk_pct: string | null;
  leverage: string;
  maintenance_margin_rate: string | null;
  use_account: boolean;
  exit_policy?: ExitPolicyInput;
  strategy_id?: string;
  ttl_ms?: number;
  fallback_to_taker?: boolean;
}

export type StrategyMode = 'INACTIVE' | 'SHADOW' | 'ACTIVE' | 'PAUSE_NEW_ENTRIES';
export type Qualification = 'QUALIFIED' | 'CANDIDATE' | 'HOLD' | 'RETIRED';

export type CommandType =
  | 'STRATEGY_SET_MODE'
  | 'STRATEGY_SET_ALLOCATIONS'
  | 'CONFIRM'
  | 'TWEAK'
  | 'CANCEL'
  | 'SNOOZE'
  | 'FLATTEN_REDUCE_ONLY'
  | 'ARM_KILL_SWITCH'
  | 'DISARM_KILL_SWITCH'
  | 'TRIGGER_RECONCILE';

export interface CommandInput {
  command_version?: 'INFRA20_CMD_V1';
  idempotency_key: string;
  command_type: CommandType;
  target_mode?: StrategyMode | 'FLATTEN_AND_PAUSE';
  allocations?: Record<string, string>;
  confirm?: boolean;
  reason?: string;
  intent_id?: string;
  episode_id?: string;
  revision?: number;
  plan_sha256?: string;
  client_order_id?: string;
  symbol?: string;
  side?: 'BUY' | 'SELL';
  order_type?: 'LIMIT' | 'MARKET' | 'POST_ONLY_TTL';
  quantity?: string;
  entry_price?: string;
  stop_price?: string;
  current_price?: string;
  leverage?: string;
  margin_mode?: 'ISOLATED' | 'CROSS';
  strategy_id?: string;
  observation_mode?: 'ELIGIBLE' | 'SHADOW_OBSERVATION';
  governance_ceiling?: 'ELIGIBLE' | 'SHADOW_ONLY';
  requested_risk_fraction?: string;
  ttl_ms?: number;
  fallback_to_taker?: boolean;
  snooze_until_ms?: number;
  simulate_fill?: boolean;
}

export interface NotificationReceiptInput {
  dedupe_key: string;
  revision: number;
  state: 'DEVICE_RECEIPT' | 'HUMAN_ACTION';
  evidence_id: string;
}

export interface AiRunInput {
  prompt: string;
  episode_id?: string | null;
  symbol?: string | null;
  stream?: boolean;
}

export interface AiStreamEvent {
  id?: string;
  event: string;
  data: Wire;
}

export const states: Freshness[] = ['AVAILABLE', 'STALE', 'UNAVAILABLE', 'REVOKED'];
export const obj = (v: unknown): Wire =>
  v !== null && typeof v === 'object' && !Array.isArray(v) ? (v as Wire) : {};
export const list = (v: unknown): Wire[] =>
  Array.isArray(v) ? v.filter((x) => x && typeof x === 'object' && !Array.isArray(x)).map(obj) : [];
export const text = (v: unknown): string =>
  typeof v === 'string' ? v : typeof v === 'number' && Number.isSafeInteger(v) ? String(v) : '—';
export const decimal = (v: unknown): string =>
  typeof v === 'string' && /^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(v) ? v : '—';

export function sumDecimals(values: unknown[]): string | null {
  if (values.some((v) => decimal(v) === '—')) return null;
  const strings = values as string[];
  const scale = Math.max(0, ...strings.map((v) => (v.split('.')[1] || '').length));
  if (scale > 128 || strings.some((v) => v.length > 256)) return null;
  const sum = strings.reduce((a, v) => {
    const neg = v.startsWith('-');
    const [whole, frac = ''] = v.replace('-', '').split('.');
    return a + (neg ? -1n : 1n) * BigInt(whole + frac.padEnd(scale, '0'));
  }, 0n);
  const abs = (sum < 0n ? -sum : sum).toString().padStart(scale + 1, '0');
  return (sum < 0n ? '-' : '') + (scale ? abs.slice(0, -scale) + '.' + abs.slice(-scale) : abs);
}

/** Compare fixed-point weights without converting any submitted value to a float. */
export function allocationTotal(weights: unknown[]): string | null {
  if (weights.some(v => typeof v !== 'string' || !/^(?:0(?:\.\d+)?|1(?:\.0+)?)$/.test(v))) return null;
  return sumDecimals(weights);
}

export const withinBudget = (total: string | null) =>
  total !== null && /^(?:0(?:\.\d+)?|1(?:\.0+)?)$/.test(total);

export const freshness = (v: unknown): Freshness =>
  states.includes(v as Freshness) ? (v as Freshness) : 'UNAVAILABLE';
export const stamp = (v: unknown): string =>
  typeof v === 'number' && Number.isSafeInteger(v) && v >= 0 && v < 8640000000000000
    ? new Date(v).toISOString().replace('T', ' ').slice(0, 19) + ' UTC'
    : '—';
export const unavailable = (status: Freshness = 'UNAVAILABLE', reason?: string): Snapshot => ({
  schema_version: 'INFRA20_V1',
  as_of_ms: null,
  freshness_status: status,
  provenance: null,
  reason,
});

export function envelope(v: unknown): Snapshot {
  const x = obj(v);
  if (
    x.schema_version !== 'INFRA20_V1' ||
    !states.includes(x.freshness_status as Freshness) ||
    !(x.as_of_ms === null || (typeof x.as_of_ms === 'number' && Number.isSafeInteger(x.as_of_ms) && x.as_of_ms >= 0)) ||
    !('provenance' in x)
  ) {
    throw Error('INVALID_ENVELOPE');
  }
  return x as Snapshot;
}

export const visible = (s: Snapshot) =>
  s.freshness_status === 'AVAILABLE' || s.freshness_status === 'STALE';
export const sign = (v: unknown) =>
  decimal(v) === '—' ? '' : String(v).startsWith('-') ? 'negative' : /^0(?:\.0+)?$/.test(String(v)) ? '' : 'positive';
export const episodeId = (v: unknown): string | null =>
  typeof v === 'string' && /^[A-Za-z0-9_.:-]{1,128}$/.test(v) && !v.includes('..') ? v : null;
export const safeSymbol = (v: unknown): v is SymbolName => symbols.includes(v as SymbolName);
export const resolveTradeMode = (v: unknown): TradeMode =>
  v === 'SIMULATION' || v === 'LIVE_PILOT' ? v : 'DISABLED';
