"""Pure-stdlib ABI-V4 portfolio plugins for quant_core.

Zero third-party imports, zero quant_research imports, zero filesystem/network/clock I/O.
"""

from __future__ import annotations

from .composite import (
    COMPOSITE_STRATEGY_ID,
    ActiveChildSpec,
    CompositePortfolioPlugin,
    build_active_plugin,
)
from .sp2_portfolio_core import (
    CANONICAL_SATELLITE_CAPS,
    CANONICAL_UNIT_SPECS,
    DEFAULT_CATASTROPHE_STOP_V4,
    DEFAULT_FILTER_SPECS,
    EXPORTABLE_PORTFOLIO_PRESETS,
    FROZEN_UNIT_SPECS_V4,
    HOLD_PORTFOLIO_IDS,
    MAJORS_3,
    TA2_3M_UNIT_ID,
    SP2PortfolioEngine,
    apply_execution_profile_step,
    build_preset_parameters,
    canonical_unit_specs_as_float,
    compute_risk_budget_allocation_row,
    enforce_row_leverage_caps,
    format_feature_decimal_lossless,
    quantize_row_down_zero_tolerance,
)
from .sp2_portfolio_plugin import SP2PortfolioPlugin

__all__ = [
    "CANONICAL_SATELLITE_CAPS",
    "CANONICAL_UNIT_SPECS",
    "COMPOSITE_STRATEGY_ID",
    "DEFAULT_CATASTROPHE_STOP_V4",
    "DEFAULT_FILTER_SPECS",
    "EXPORTABLE_PORTFOLIO_PRESETS",
    "FROZEN_UNIT_SPECS_V4",
    "HOLD_PORTFOLIO_IDS",
    "MAJORS_3",
    "TA2_3M_UNIT_ID",
    "ActiveChildSpec",
    "CompositePortfolioPlugin",
    "SP2PortfolioEngine",
    "SP2PortfolioPlugin",
    "apply_execution_profile_step",
    "build_active_plugin",
    "build_preset_parameters",
    "canonical_unit_specs_as_float",
    "compute_risk_budget_allocation_row",
    "enforce_row_leverage_caps",
    "format_feature_decimal_lossless",
    "quantize_row_down_zero_tolerance",
]
