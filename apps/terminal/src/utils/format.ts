import type { DisplayCurrency, PositionRecord } from '../types/terminal';

const BTC_DISPLAY_REF = 98426.8;
const CNY_DISPLAY_REF = 7.25;

export function isValidDecimal(v: string | null | undefined): v is string {
  return typeof v === 'string' && /^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(v.trim());
}

/** Exact BigInt decimal-string sum (mirrors INFRA-2.0 terminal decimal contract). */
export function sumDecimalStrings(values: string[]): string | null {
  if (values.length === 0) return '0.00';
  if (values.some((v) => !isValidDecimal(v))) return null;
  const scale = Math.max(2, ...values.map((v) => (v.split('.')[1] || '').length));
  const sum = values.reduce((acc, v) => {
    const neg = v.startsWith('-');
    const [whole, frac = ''] = v.replace('-', '').split('.');
    return acc + (neg ? -1n : 1n) * BigInt(whole + frac.padEnd(scale, '0'));
  }, 0n);
  const abs = (sum < 0n ? -sum : sum).toString().padStart(scale + 1, '0');
  const raw = (sum < 0n ? '-' : '') + (scale ? `${abs.slice(0, -scale)}.${abs.slice(-scale)}` : abs);
  return raw;
}

export function formatMoney(
  val: string | null | undefined,
  opts: {
    hide?: boolean;
    currency?: DisplayCurrency;
    signed?: boolean;
    decimals?: number;
  } = {}
): string {
  const { hide = false, currency = 'USDT', signed = false, decimals = 2 } = opts;
  if (val === null || val === undefined || !isValidDecimal(val)) return '未知';
  if (hide) return '••••••';
  const num = Number(val);
  if (!Number.isFinite(num)) return '未知';
  const converted =
    currency === 'BTC' ? num / BTC_DISPLAY_REF : currency === 'CNY' ? num * CNY_DISPLAY_REF : num;
  const dp = currency === 'BTC' ? 5 : decimals;
  const abs = Math.abs(converted).toLocaleString('en-US', {
    minimumFractionDigits: dp,
    maximumFractionDigits: dp,
  });
  const prefix = converted < 0 ? '-' : signed && converted > 0 ? '+' : '';
  return `${prefix}${abs}`;
}

export function formatPrice(val: string | null | undefined, hide = false): string {
  if (val === null || val === undefined || !isValidDecimal(val)) return '—';
  if (hide) return '••••';
  const [whole, frac] = val.split('.');
  const formattedWhole = Number(whole).toLocaleString('en-US');
  return frac !== undefined ? `${formattedWhole}.${frac}` : formattedWhole;
}

export function formatPct(val: string | null | undefined, hide = false, signed = true): string {
  if (val === null || val === undefined || !isValidDecimal(val)) return '未知';
  if (hide) return '••••';
  const num = Number(val);
  const prefix = num > 0 && signed ? '+' : '';
  return `${prefix}${val}%`;
}

export function signedTone(val: string | null | undefined): 'positive' | 'negative' | 'neutral' {
  if (!isValidDecimal(val)) return 'neutral';
  const n = Number(val);
  if (n > 0) return 'positive';
  if (n < 0) return 'negative';
  return 'neutral';
}

export function formatUtcStamp(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms)) return '—';
  return new Date(ms).toISOString().replace('T', ' ').slice(0, 19) + ' UTC';
}

export function formatShortTime(ms: number): string {
  return new Date(ms).toISOString().slice(5, 16).replace('T', ' ');
}

export function deterministicDigest(seed: string): string {
  // Deterministic non-cryptographic preview digest clearly labeled as FIXTURE_SHA256
  let h1 = 0xdeadbeef ^ seed.length;
  let h2 = 0x41c6ce57 ^ seed.length;
  for (let i = 0; i < seed.length; i++) {
    const ch = seed.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  const hex =
    ((h2 >>> 0).toString(16).padStart(8, '0') + (h1 >>> 0).toString(16).padStart(8, '0')).repeat(4);
  return `sim_${hex.slice(0, 32)}`;
}

export function validateSlTp(
  position: PositionRecord,
  slInput: string,
  tpInput: string
): { errors: string[]; warnings: string[] } {
  const errors: string[] = [];
  const warnings: string[] = [];
  const mark = Number(position.mark_price);
  const hasSl = slInput.trim().length > 0;
  const hasTp = tpInput.trim().length > 0;

  if (!hasSl && !hasTp) {
    errors.push('至少填写止损 (SL) 或止盈 (TP) 之一。');
    return { errors, warnings };
  }

  let slNum: number | null = null;
  let tpNum: number | null = null;

  if (hasSl) {
    if (!isValidDecimal(slInput) || Number(slInput) <= 0) {
      errors.push('止损价必须为大于 0 的有效十进制数。');
    } else {
      slNum = Number(slInput);
    }
  } else {
    warnings.push('未设置保护性止损 (SL)：违反 B10 SL-First 保护原则，仓位将处于裸露风险窗口。');
  }

  if (hasTp) {
    if (!isValidDecimal(tpInput) || Number(tpInput) <= 0) {
      errors.push('止盈价必须为大于 0 的有效十进制数。');
    } else {
      tpNum = Number(tpInput);
    }
  }

  if (position.side === 'LONG') {
    if (slNum !== null && slNum >= mark) {
      errors.push(`多仓止损价 (${slInput}) 必须严格低于当前标记价 (${position.mark_price})。`);
    }
    if (tpNum !== null && tpNum <= mark) {
      errors.push(`多仓止盈价 (${tpInput}) 必须严格高于当前标记价 (${position.mark_price})。`);
    }
    if (slNum !== null && tpNum !== null && slNum >= tpNum) {
      errors.push('多仓止损价不得高于或等于止盈价。');
    }
  } else {
    if (slNum !== null && slNum <= mark) {
      errors.push(`空仓止损价 (${slInput}) 必须严格高于当前标记价 (${position.mark_price})。`);
    }
    if (tpNum !== null && tpNum >= mark) {
      errors.push(`空仓止盈价 (${tpInput}) 必须严格低于当前标记价 (${position.mark_price})。`);
    }
    if (slNum !== null && tpNum !== null && slNum <= tpNum) {
      errors.push('空仓止损价不得低于或等于止盈价。');
    }
  }

  if (position.sl_price && hasSl && slInput.trim() !== position.sl_price) {
    warnings.push(
      '遵循 TRADE-01 规则 #9 (REPLACE_TP_SL)：新保护单确认前不会静默撤销旧止损，若交易所不支持原子替换则显式提示无保护窗口。'
    );
  }

  return { errors, warnings };
}

export function validateCloseDraft(
  position: PositionRecord,
  qtyInput: string,
  orderType: 'MARKET' | 'LIMIT',
  limitPriceInput: string
): { errors: string[]; warnings: string[] } {
  const errors: string[] = [];
  const warnings: string[] = [];
  const maxQty = Number(position.qty);

  if (!isValidDecimal(qtyInput) || Number(qtyInput) <= 0) {
    errors.push('平仓数量必须为大于 0 的十进制数。');
  } else if (Number(qtyInput) > maxQty + 1e-12) {
    errors.push(
      `平仓数量 (${qtyInput}) 超出当前持仓 (${position.qty})：Reduce-Only 仅允许减仓或全平，禁止反手开仓。`
    );
  }

  if (orderType === 'LIMIT') {
    if (!isValidDecimal(limitPriceInput) || Number(limitPriceInput) <= 0) {
      errors.push('限价平仓必须填写大于 0 的限价价格。');
    }
  } else {
    warnings.push('市价平仓存在滑点不确定性；精确费用与成交价待后端 TradePlanner 与交易所回执确认。');
  }

  return { errors, warnings };
}
