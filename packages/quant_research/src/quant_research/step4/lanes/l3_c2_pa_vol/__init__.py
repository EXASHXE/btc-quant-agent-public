"""FAM-11 / L3-C2-MAJORS-PA-VOL — Standalone Majors Price-Action & Volatility L3 Candidate."""

from quant_research.step4.lanes.l3_c2_pa_vol.policy import (
    CONFIG_REF_CLOSED_Q40_DONCHIAN,
    CONFIG_T23,
    CONFIG_T24,
    CONFIG_T25,
    FROZEN_C2_CONFIG,
    SYMBOLS,
    TRIAL_CONFIGS,
    C2PolicyConfig,
    build_funding_ledgers,
    build_simulator_kwargs,
    build_symbol_panels,
    compute_pa_vol_features,
    generate_intents,
    make_t25_payoff_config,
    prepare_hourly_perp_bars,
    run_policy,
)

__all__ = [
    "CONFIG_REF_CLOSED_Q40_DONCHIAN",
    "CONFIG_T23",
    "CONFIG_T24",
    "CONFIG_T25",
    "FROZEN_C2_CONFIG",
    "SYMBOLS",
    "TRIAL_CONFIGS",
    "C2PolicyConfig",
    "build_funding_ledgers",
    "build_simulator_kwargs",
    "build_symbol_panels",
    "compute_pa_vol_features",
    "generate_intents",
    "make_t25_payoff_config",
    "prepare_hourly_perp_bars",
    "run_policy",
]
