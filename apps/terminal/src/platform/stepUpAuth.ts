export {
  HIGH_IMPACT_COMMANDS,
  buildIdempotencyKey,
  verifyExplicitConfirmation,
  type ConfirmActionRequest,
  type ConfirmActionResult,
} from './confirmAction';

export interface StepUpChallenge {
  command_type: string;
  summary: string;
  explicitly_confirmed: boolean;
}

export interface StepUpAuth {
  respond(challenge: StepUpChallenge): Promise<{ status: 'CONFIRMED'; confirm: true } | { status: 'CANCELLED'; confirm: false }>;
}

/** Lean single-owner explicit confirmation adapter (no server TOTP or biometric challenge-response). */
export class ExplicitConfirmStepUpAuth implements StepUpAuth {
  async respond(challenge: StepUpChallenge) {
    if (challenge.explicitly_confirmed) {
      return { status: 'CONFIRMED' as const, confirm: true as const };
    }
    return { status: 'CANCELLED' as const, confirm: false as const };
  }
}

export class DisabledStepUpAuth {
  async respond(_challenge: unknown) {
    void _challenge;
    return { status: 'UNAVAILABLE' as const };
  }
}
