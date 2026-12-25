"""Backward-compatible façade for the pure-stdlib SP2 5-sleeve portfolio engine (ABI-V4).

All implementation lives in cohesive submodules under ``quant_core.plugins.sp2``:
- ``math_primitives``: causal rolling stats, 5m->1h Kahan/GK aggregation, lossless codec,
  zero-tolerance quantization and leverage caps.
- ``presets``: canonical unit specs, portfolio presets, HOLD guards, parameter builders.
- ``sleeves``: the 5 isolated causal sleeve engines + declarative ``SLEEVE_REGISTRY``.
- ``allocator``: risk-budget allocation, S2 risk-off gate, regime derisk, execution-profile latch.
- ``engine``: ``SP2PortfolioEngine``, ``BarFeaturesInput``, lossless state serialization.

100% pure Python stdlib + quant_core internal imports ONLY.
"""

from __future__ import annotations

from .sp2 import (
    CANONICAL_SATELLITE_CAPS,
    CANONICAL_UNIT_SPECS,
    DEFAULT_CATASTROPHE_STOP_V4,
    DEFAULT_FILTER_SPECS,
    EPS,
    ETH_SOL,
    EXPORTABLE_PORTFOLIO_PRESETS,
    FROZEN_UNIT_SPECS_V4,
    HOLD_PORTFOLIO_IDS,
    MAJORS_3,
    TA2_3M_UNIT_ID,
    TA2_3M_UNIT_SPEC_V4,
    TA2_ES_UNIT_ID,
    UNITS_3M_5SLEEVE,
    BarFeaturesInput,
    SP2PortfolioEngine,
    aggregate_5m_bars_for_hour,
    apply_execution_profile_step,
    build_preset_parameters,
    canonical_unit_specs_as_float,
    compute_gk_from_ohlc,
    compute_risk_budget_allocation_row,
    enforce_row_leverage_caps,
    format_feature_decimal_lossless,
    quantize_row_down_zero_tolerance,
)

__all__ = [
    "CANONICAL_SATELLITE_CAPS",
    "CANONICAL_UNIT_SPECS",
    "DEFAULT_CATASTROPHE_STOP_V4",
    "DEFAULT_FILTER_SPECS",
    "EPS",
    "ETH_SOL",
    "EXPORTABLE_PORTFOLIO_PRESETS",
    "FROZEN_UNIT_SPECS_V4",
    "HOLD_PORTFOLIO_IDS",
    "MAJORS_3",
    "TA2_3M_UNIT_ID",
    "TA2_3M_UNIT_SPEC_V4",
    "TA2_ES_UNIT_ID",
    "UNITS_3M_5SLEEVE",
    "BarFeaturesInput",
    "SP2PortfolioEngine",
    "aggregate_5m_bars_for_hour",
    "apply_execution_profile_step",
    "build_preset_parameters",
    "canonical_unit_specs_as_float",
    "compute_gk_from_ohlc",
    "compute_risk_budget_allocation_row",
    "enforce_row_leverage_caps",
    "format_feature_decimal_lossless",
    "quantize_row_down_zero_tolerance",
]
