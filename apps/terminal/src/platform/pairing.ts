export type Pairing =
  | { mode: 'online'; base_url: string; code: string }
  | { mode: 'single-owner'; base_url: string; token_env: string };

function invalid(): never {
  throw Error('INVALID_PAIRING_URI');
}

// Match the CLI's literal authority before URL can normalize numeric IPv4 aliases,
// dot segments, userinfo, default ports, or backslashes.
export function pairingBase(raw: string): string {
  const parts = /^(https?):\/\/([a-z0-9.-]+|\[::1\])(?::([1-9]\d{0,4}))?\/?$/i.exec(raw);
  if (!parts || (parts[3] && Number(parts[3]) > 65535)) invalid();
  const host = parts[2].toLowerCase();
  const local = ['127.0.0.1', 'localhost', '[::1]'].includes(host);
  if (!local && !(parts[1].toLowerCase() === 'https' && /^[a-z0-9.-]+\.ts\.net$/.test(host))) invalid();
  return raw.replace(/\/$/, '');
}

export function parsePairingUri(raw: string): Pairing {
  const uri = raw.trim();
  const query = new URLSearchParams(uri.slice(uri.indexOf('?') + 1));
  const keys = [...query.keys()];
  if (keys.some(key => /^(token|bearer|secret)$/i.test(key))) throw Error('RAW_TOKEN_IN_URI_FORBIDDEN');
  if (!uri.startsWith('quant-pair://v1?') || /[#\s]/.test(uri) || new Set(keys).size !== keys.length) invalid();
  const base_url = pairingBase(query.get('base_url') ?? '');
  const code = query.get('code') ?? '';
  if (keys.length === 2 && /^[A-Za-z0-9_-]{4,256}$/.test(code)) return { mode: 'online', base_url, code };
  const token_env = query.get('token_env') ?? '';
  if (keys.length === 3 && query.get('mode') === 'single-owner' && /^[a-zA-Z_][a-zA-Z0-9_]*$/.test(token_env)) {
    return { mode: 'single-owner', base_url, token_env };
  }
  return invalid();
}
