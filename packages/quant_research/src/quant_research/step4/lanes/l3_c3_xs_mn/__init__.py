"""Step 4 L3 Payoff Engineering for Finalist Candidate C3 (FAM-12 / L3-C3-XS-24SYM-MN).

24-Symbol PIT-Masked Market-Neutral 4-Leg Sparse Top-K Diversifier (`DEV_24_SYMBOLS`).
Reserved L3 Trials: T26, T27, T28.
"""

from __future__ import annotations

from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    BAR_HOURS,
    BAR_MS,
    COOLDOWN_HOURS,
    HARD_MAX_HOLD_HOURS,
    REBALANCE_HOURS,
    TRIAL_CONFIGS,
    PolicyConfig,
    audit_policy_invariants,
    build_xs_mn_intents,
    compute_max_continuous_leg_hold_h,
    compute_xs_scores,
    extract_panel_matrices,
)

__all__ = [
    "BAR_HOURS",
    "BAR_MS",
    "COOLDOWN_HOURS",
    "HARD_MAX_HOLD_HOURS",
    "REBALANCE_HOURS",
    "TRIAL_CONFIGS",
    "PolicyConfig",
    "audit_policy_invariants",
    "build_xs_mn_intents",
    "compute_max_continuous_leg_hold_h",
    "compute_xs_scores",
    "extract_panel_matrices",
]
