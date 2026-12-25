"""Cohesive pure-stdlib SPACK2 portfolio engine subpackage (ABI-V4).

100% pure Python stdlib + quant_core internal imports ONLY:
- Zero third-party imports (no numpy, pandas, pyarrow).
- Zero quant_research imports.
- Zero filesystem, network, or wall-clock I/O.
"""

from __future__ import annotations

from .allocator import (
    apply_execution_profile_step,
    apply_regime_derisk_step,
    combine_sleeves_row,
    compute_risk_budget_allocation_row,
    evaluate_s2_gate,
)
from .engine import BarFeaturesInput, SP2PortfolioEngine
from .math_primitives import (
    EPS,
    aggregate_5m_bars_for_hour,
    compute_gk_from_ohlc,
    enforce_row_leverage_caps,
    format_feature_decimal_lossless,
    quantize_row_down_zero_tolerance,
)
from .presets import (
    CANONICAL_SATELLITE_CAPS,
    CANONICAL_UNIT_SPECS,
    DEFAULT_CATASTROPHE_STOP_V4,
    DEFAULT_FILTER_SPECS,
    ETH_SOL,
    EXPORTABLE_PORTFOLIO_PRESETS,
    FROZEN_UNIT_SPECS_V4,
    HOLD_PORTFOLIO_IDS,
    MAJORS_3,
    TA2_3M_UNIT_ID,
    TA2_3M_UNIT_SPEC_V4,
    TA2_ES_UNIT_ID,
    UNITS_3M_5SLEEVE,
    build_preset_parameters,
    canonical_unit_specs_as_float,
)
from .sleeves import (
    SLEEVE_REGISTRY,
    SleeveContext,
    SleeveHandler,
    SleeveStepFn,
    build_sleeve_registry,
    get_sleeve_handler,
    make_b1_sleeve_handler,
    make_plugin_sleeve_handler,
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
    "SLEEVE_REGISTRY",
    "TA2_3M_UNIT_ID",
    "TA2_3M_UNIT_SPEC_V4",
    "TA2_ES_UNIT_ID",
    "UNITS_3M_5SLEEVE",
    "BarFeaturesInput",
    "SP2PortfolioEngine",
    "SleeveContext",
    "SleeveHandler",
    "SleeveStepFn",
    "aggregate_5m_bars_for_hour",
    "apply_execution_profile_step",
    "apply_regime_derisk_step",
    "build_preset_parameters",
    "build_sleeve_registry",
    "canonical_unit_specs_as_float",
    "combine_sleeves_row",
    "compute_gk_from_ohlc",
    "compute_risk_budget_allocation_row",
    "enforce_row_leverage_caps",
    "evaluate_s2_gate",
    "format_feature_decimal_lossless",
    "get_sleeve_handler",
    "make_b1_sleeve_handler",
    "make_plugin_sleeve_handler",
    "quantize_row_down_zero_tolerance",
]
