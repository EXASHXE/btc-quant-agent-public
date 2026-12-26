import type { CommandInput, CommandType } from '../contracts';

export const HIGH_IMPACT_COMMANDS: ReadonlySet<CommandType> = new Set<CommandType>([
  'CONFIRM',
  'STRATEGY_SET_ALLOCATIONS',
  'FLATTEN_REDUCE_ONLY',
  'ARM_KILL_SWITCH',
  'DISARM_KILL_SWITCH',
]);

export interface ConfirmActionRequest {
  commandType: CommandType;
  targetMode?: CommandInput['target_mode'];
  summary: string;
  explicitlyConfirmed: boolean;
}

export interface ConfirmActionResult {
  confirmed: boolean;
  idempotencyKey: string;
  reason?: string;
}

/** Generate a deterministic-safe unique idempotency key for POST /v1/commands. */
export function buildIdempotencyKey(commandType: CommandType, subject = 'owner'): string {
  const clean = subject.replace(/[^A-Za-z0-9_.:-]/g, '_').slice(0, 48) || 'owner';
  const rand =
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID().replace(/-/g, '').slice(0, 12)
      : Math.random().toString(36).slice(2, 14);
  return `cmd_${commandType.toLowerCase()}_${clean}_${Date.now()}_${rand}`.slice(0, 128);
}

/**
 * Lean explicit-confirmation guard replacing enterprise TOTP/hardware challenge ceremonies.
 * High-impact SIMULATION commands require explicit user confirmation (`confirm: true`).
 */
export function verifyExplicitConfirmation(req: ConfirmActionRequest): ConfirmActionResult {
  const idempotencyKey = buildIdempotencyKey(req.commandType);
  const flatten = req.commandType === 'STRATEGY_SET_MODE' && req.targetMode === 'FLATTEN_AND_PAUSE';
  if ((HIGH_IMPACT_COMMANDS.has(req.commandType) || flatten) && !req.explicitlyConfirmed) {
    return {
      confirmed: false,
      idempotencyKey,
      reason: 'EXPLICIT_CONFIRMATION_REQUIRED',
    };
  }
  return { confirmed: true, idempotencyKey };
}
