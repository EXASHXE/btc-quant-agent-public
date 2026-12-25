"""Step 4 shared causal L2 evaluation harness.

Backward-compatible public façade over ``step4.lanes.common._harness``.

Conventions:
- All returns (`net_pct`, `gross_pct`, `cost_pct`, `funding_pct`, `max_dd_pct`) are expressed
  as decimal fractions of fixed 1.0x unlevered notional (e.g., 0.01 == 100 bp == 1%), with zero
  compounding. Under this convention, `breakeven_bp_per_side = gross_pct / (2 * trades) * 1e4`
  (or divided by `2 * leg_weight` for 2-leg pairs).
- Vol-normalized `1R` divides each trade's return by its causal entry `unit_risk_pct`.
- Funding uses exact `mark_klines` joined causally (never `funding.mark_price`, which is 100%
  null) and preserves SOL's variable 2h/4h/8h settlement cadence.
  Sign: long (+1) pays positive funding; short (-1) receives positive funding.
- Execution: signal at `decision_ms` (bar k close) fills at bar k+1 open (`open_ms >= decision_ms`).
  Same-bar k0 Maker fills are forbidden.
"""

from __future__ import annotations

from ._harness import (
    ASOF_MARK_PROXY_LABEL,
    DAY_MS,
    DEFAULT_COST_BP_PER_SIDE,
    DISCOVERY_YEARS,
    FIVE_MIN_MS,
    HOUR_MS,
    MAX_HOLD_MS,
    V2_BAR_FRAMES_MS,
    V2_BOUNDARY_SENSITIVITY_MS,
    V2_DEFAULT_JITTER_TOL_MS,
    V2_FLOW_COLUMNS,
    V2_MAX_FUNDING_MARK_AGE_MS,
    WEEK_MS,
    FundingAuditSummary,
    FundingCoverageSpec,
    FundingLedger,
    FundingLedgerV2,
    SimulationResult,
    _assert_strict_lt_wall_array,
    _build_equity_curve,
    _compute_causal_daily_vol,
    _empty_metrics,
    _find_cap_exit,
    _max_drawdown,
    _prepare_bars,
    _prepare_signals,
    assert_causal_alignment,
    build_causal_bars_v2,
    build_funding_ledger,
    build_funding_ledger_v2,
    build_multiclock_asof_panel,
    causal_asof_join,
    causal_asof_join_v2,
    circular_block_permutation_pvalue,
    compute_trade_metrics,
    resolve_asof_versions,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
    simulate_pair_rv_trades,
)

__all__ = [
    "ASOF_MARK_PROXY_LABEL",
    "DAY_MS",
    "DEFAULT_COST_BP_PER_SIDE",
    "DISCOVERY_YEARS",
    "FIVE_MIN_MS",
    "HOUR_MS",
    "MAX_HOLD_MS",
    "V2_BAR_FRAMES_MS",
    "V2_BOUNDARY_SENSITIVITY_MS",
    "V2_DEFAULT_JITTER_TOL_MS",
    "V2_FLOW_COLUMNS",
    "V2_MAX_FUNDING_MARK_AGE_MS",
    "WEEK_MS",
    "FundingAuditSummary",
    "FundingCoverageSpec",
    "FundingLedger",
    "FundingLedgerV2",
    "SimulationResult",
    "_assert_strict_lt_wall_array",
    "_build_equity_curve",
    "_compute_causal_daily_vol",
    "_empty_metrics",
    "_find_cap_exit",
    "_max_drawdown",
    "_prepare_bars",
    "_prepare_signals",
    "assert_causal_alignment",
    "build_causal_bars_v2",
    "build_funding_ledger",
    "build_funding_ledger_v2",
    "build_multiclock_asof_panel",
    "causal_asof_join",
    "causal_asof_join_v2",
    "circular_block_permutation_pvalue",
    "compute_trade_metrics",
    "resolve_asof_versions",
    "run_delay_sweep",
    "run_inversion_probe",
    "run_permutation_pvalue",
    "simulate_l2_trades",
    "simulate_pair_rv_trades",
]
