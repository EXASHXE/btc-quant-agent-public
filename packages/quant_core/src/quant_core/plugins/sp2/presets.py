"""Canonical unit specs, portfolio presets, HOLD guards, and parameter builders for SP2 (ABI-V4).

100% pure Python stdlib + quant_core internal imports ONLY:
- Zero third-party imports (no numpy, pandas, pyarrow).
- Zero quant_research imports.
- Zero filesystem, network, or wall-clock I/O.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from ...portfolio_v2 import CatastropheStopSpecV2
from ...strategy_contracts import StrategyContractError, freeze_value
from ...strategy_v2 import format_canonical_decimal, parse_strict_decimal

MAJORS_3: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
ETH_SOL: tuple[str, ...] = ("ETHUSDT", "SOLUSDT")
TA2_3M_UNIT_ID: str = "SP1_B3_R2N201_3M_H42"
TA2_ES_UNIT_ID: str = "SP1_B3_R2N201_ES_REG"

# Immutable frozen 5-unit ES pool (preserved untouched for ES comparators).
FROZEN_UNIT_SPECS_V4: Mapping[str, Mapping[str, Any]] = freeze_value(
    {
        "PK_B1_SYSA1_N301": {
            "bucket": "B1",
            "strategy": "SWARM_R1_SYS_A1_N3_01",
            "symbols": MAJORS_3,
            "uses_exogenous": True,
            "cap": None,
            "params": {
                "macro_lookback_days": 21,
                "riskoff_long_scale": Decimal("0.25"),
                "use_etf": True,
                "qqq_only": False,
                "neutral": False,
                "constant_long_scale": None,
            },
        },
        "PK_B1_S2503_VETO": {
            "bucket": "B1",
            "strategy": "S25-03",
            "symbols": MAJORS_3,
            "uses_exogenous": True,
            "cap": None,
            "params": {
                "n1_05_mode": "VETO",
                "prem_floor_bps": Decimal("-5"),
                "short_exit_ratio": Decimal("0.65"),
                "macro_lookback_days": 21,
                "riskoff_long_scale": Decimal("0.25"),
                "use_etf": True,
                "qqq_only": False,
                "constant_long_scale": None,
            },
        },
        "SP1_B2_R2N101_MFE": {
            "bucket": "B2",
            "strategy": "SPACK1-B2-R2N101-MFE",
            "symbols": ETH_SOL,
            "uses_exogenous": False,
            "cap": Decimal("0.30"),
            "params": {
                "rsj_min": Decimal("0.25"),
                "dn_rat_min": Decimal("0.75"),
                "hold_hours": 72,
                "trail_vol_mult": Decimal("2.2"),
                "mfe_arm_vol": Decimal("1.5"),
                "lock_trail_vol": Decimal("0.9"),
                "exit_mode": "mfe_ratchet",
                "flow_mode": "none",
                "use_prem_veto": True,
                "prem_floor_bps": Decimal("-5"),
                "max_leg_lev": Decimal("0.50"),
            },
        },
        "SP1_B3_R2N202_ES_LIQ": {
            "bucket": "B3a",
            "strategy": "SPACK1-B3-N202-LIQ",
            "symbols": ETH_SOL,
            "uses_exogenous": False,
            "cap": Decimal("0.25"),
            "params": {
                "amihud_rel_max": Decimal("0.70"),
                "qflow_shock_min": Decimal("0.85"),
                "hold_hours": 48,
                "use_liq_floor": True,
                "liq_168_min": Decimal("10000000"),
                "liq_24_min": Decimal("8000000"),
                "liq_1h_min": Decimal("5000000"),
                "use_prem_veto": False,
                "prem_floor_bps": Decimal("-5"),
                "max_leg_lev": Decimal("0.45"),
                "min_leg_lev": Decimal("0.25"),
                "symbols_subset": ETH_SOL,
            },
        },
        TA2_ES_UNIT_ID: {
            "bucket": "B3b",
            "strategy": "SPACK1-B3-N201-REG",
            "symbols": ETH_SOL,
            "uses_exogenous": False,
            "cap": Decimal("0.30"),
            "params": {
                "rv_rel_min": Decimal("1.40"),
                "rv_burst_max": Decimal("3.50"),
                "p_imb_min": Decimal("0.035"),
                "hold_hours": 42,
                "require_trending_regime": True,
                "use_liq_floor": True,
                "liq_168_min": Decimal("10000000"),
                "liq_24_min": Decimal("8000000"),
                "liq_1h_min": Decimal("5000000"),
                "use_prem_veto": False,
                "max_leg_lev": Decimal("0.45"),
                "min_leg_lev": Decimal("0.25"),
                "symbols_subset": ETH_SOL,
            },
        },
    }
)

# First-class declarative 3M unit (replaces Global V1 _swap_n201_to_3m monkey-patch).
TA2_3M_UNIT_SPEC_V4: Mapping[str, Any] = freeze_value(
    {
        "bucket": "B3b",
        "strategy": "SPACK1-B3-N201-REG",
        "symbols": MAJORS_3,
        "uses_exogenous": False,
        "cap": Decimal("0.30"),
        "params": {
            "rv_rel_min": Decimal("1.40"),
            "rv_burst_max": Decimal("3.50"),
            "p_imb_min": Decimal("0.035"),
            "hold_hours": 42,
            "require_trending_regime": True,
            "use_liq_floor": True,
            "liq_168_min": Decimal("10000000"),
            "liq_24_min": Decimal("8000000"),
            "liq_1h_min": Decimal("5000000"),
            "use_prem_veto": False,
            "prem_floor_bps": Decimal("-5"),
            "max_leg_lev": Decimal("0.45"),
            "min_leg_lev": Decimal("0.25"),
            "flow_rev_thresh": None,
            "mfe_arm_vol": None,
            "lock_trail_vol": None,
            "symbols_subset": MAJORS_3,
        },
    }
)

CANONICAL_UNIT_SPECS: Mapping[str, Mapping[str, Any]] = MappingProxyType(
    {**dict(FROZEN_UNIT_SPECS_V4), TA2_3M_UNIT_ID: TA2_3M_UNIT_SPEC_V4}
)

CANONICAL_SATELLITE_CAPS: Mapping[str, Decimal] = MappingProxyType(
    {uid: spec["cap"] for uid, spec in CANONICAL_UNIT_SPECS.items() if spec["cap"] is not None}
)

DEFAULT_FILTER_SPECS: Mapping[str, Mapping[str, Decimal]] = MappingProxyType(
    {
        "BTCUSDT": MappingProxyType(
            {"step_size": Decimal("0.001"), "min_notional": Decimal("100")}
        ),
        "ETHUSDT": MappingProxyType(
            {"step_size": Decimal("0.001"), "min_notional": Decimal("20")}
        ),
        "SOLUSDT": MappingProxyType(
            {"step_size": Decimal("0.01"), "min_notional": Decimal("5")}
        ),
    }
)

# Calibrated emergency Algo-SL: 0 triggers across 2022-01-01..2026-04-01 DEV replay (F1 reconciled).
DEFAULT_CATASTROPHE_STOP_V4 = CatastropheStopSpecV2(
    floor_pct=Decimal("0.35"),
    atr_24h_mult=Decimal("5"),
    max_distance_pct=Decimal("0.35"),
    liquidation_safety_fraction=Decimal("0.70"),
)

UNITS_3M_5SLEEVE: tuple[str, ...] = (
    "PK_B1_SYSA1_N301",
    "PK_B1_S2503_VETO",
    "SP1_B2_R2N101_MFE",
    "SP1_B3_R2N202_ES_LIQ",
    TA2_3M_UNIT_ID,
)

# ONLY Wave-0 approved finalists may be exported; Alpha stays strictly on HOLD.
HOLD_PORTFOLIO_IDS: frozenset[str] = frozenset({"SP2_ALPHA_SC4", "SP2_ALPHA_SC4_R1B_3M"})

EXPORTABLE_PORTFOLIO_PRESETS: Mapping[str, Mapping[str, Any]] = freeze_value(
    {
        "SP2_DEFENSIVE_RB5_R1B_3M": {
            "strategy_id": "SP2_DEFENSIVE_RB5_R1B_3M",
            "role": "Defensive 3M 5-Sleeve Risk-Budget",
            "architecture": "risk_budget",
            "base_architecture": "risk_budget",
            "units": UNITS_3M_5SLEEVE,
            "allocations": None,
            "risk_budgets": {
                "PK_B1_SYSA1_N301": Decimal("0.20"),
                "PK_B1_S2503_VETO": Decimal("0.20"),
                "SP1_B2_R2N101_MFE": Decimal("0.20"),
                "SP1_B3_R2N202_ES_LIQ": Decimal("0.20"),
                TA2_3M_UNIT_ID: Decimal("0.20"),
            },
            "gross_scale": Decimal("1.05"),
            "vol_lookback_hours": 1440,
            "vol_min_periods": 168,
            "vol_floor": Decimal("0.0005"),
            "vol_default": Decimal("0.002"),
            "derisk_vol_ratio": Decimal("1.80"),
            "derisk_scale": Decimal("0.65"),
            "derisk_short_hours": 168,
            "derisk_long_hours": 1440,
            "derisk_hysteresis": Decimal("0.15"),
            "enforce_satellite_caps": True,
            "default_profile_id": "def_3m_v4",
            "default_min_notional_buffer": Decimal("1.12"),
        },
        "SP2_BALANCED_RB5_R1B_3M": {
            "strategy_id": "SP2_BALANCED_RB5_R1B_3M",
            "role": "Balanced 3M 5-Sleeve Risk-Budget",
            "architecture": "risk_budget",
            "base_architecture": "risk_budget",
            "units": UNITS_3M_5SLEEVE,
            "allocations": None,
            "risk_budgets": {
                "PK_B1_SYSA1_N301": Decimal("0.32"),
                "PK_B1_S2503_VETO": Decimal("0.23"),
                "SP1_B2_R2N101_MFE": Decimal("0.15"),
                "SP1_B3_R2N202_ES_LIQ": Decimal("0.15"),
                TA2_3M_UNIT_ID: Decimal("0.15"),
            },
            "gross_scale": Decimal("1.35"),
            "vol_lookback_hours": 1440,
            "vol_min_periods": 168,
            "vol_floor": Decimal("0.0005"),
            "vol_default": Decimal("0.002"),
            "derisk_vol_ratio": Decimal("1.80"),
            "derisk_scale": Decimal("0.65"),
            "derisk_short_hours": 168,
            "derisk_long_hours": 1440,
            "derisk_hysteresis": Decimal("0.15"),
            "enforce_satellite_caps": True,
            "default_profile_id": "bal_3m_v4",
            "default_min_notional_buffer": Decimal("1.12"),
        },
        "SP2_BALANCED_GS175_R1B_3M": {
            "strategy_id": "SP2_BALANCED_GS175_R1B_3M",
            "role": "Balanced GS175 3M 5-Sleeve Risk-Budget (Live 1.02 Buffer)",
            "architecture": "risk_budget",
            "base_architecture": "risk_budget",
            "units": UNITS_3M_5SLEEVE,
            "allocations": None,
            "risk_budgets": {
                "PK_B1_SYSA1_N301": Decimal("0.32"),
                "PK_B1_S2503_VETO": Decimal("0.23"),
                "SP1_B2_R2N101_MFE": Decimal("0.15"),
                "SP1_B3_R2N202_ES_LIQ": Decimal("0.15"),
                TA2_3M_UNIT_ID: Decimal("0.15"),
            },
            "gross_scale": Decimal("1.75"),
            "vol_lookback_hours": 1440,
            "vol_min_periods": 168,
            "vol_floor": Decimal("0.0005"),
            "vol_default": Decimal("0.002"),
            "derisk_vol_ratio": Decimal("1.80"),
            "derisk_scale": Decimal("0.65"),
            "derisk_short_hours": 168,
            "derisk_long_hours": 1440,
            "derisk_hysteresis": Decimal("0.15"),
            "enforce_satellite_caps": True,
            "default_profile_id": "bal_gs175_3m_v4",
            "default_min_notional_buffer": Decimal("1.02"),
        },
    }
)


def _to_json_canonical(value: Any) -> Any:
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, Decimal):
        return format_canonical_decimal(value)
    if isinstance(value, Mapping):
        return {str(k): _to_json_canonical(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_to_json_canonical(v) for v in value]
    raise StrategyContractError("UNSUPPORTED_PARAM_TYPE", type(value).__name__)


def _to_float_tree(value: Any) -> Any:
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Mapping):
        return MappingProxyType({k: _to_float_tree(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_to_float_tree(v) for v in value)
    return value


def canonical_unit_specs_as_float(include_3m: bool = True) -> Mapping[str, Mapping[str, Any]]:
    """Return deeply immutable float-converted unit specs for legacy Research numpy consumers."""
    src = CANONICAL_UNIT_SPECS if include_3m else FROZEN_UNIT_SPECS_V4
    return _to_float_tree(src)


def build_preset_parameters(
    strategy_id: str,
    *,
    reference_capital_usdt: Decimal | str | int | None = None,
) -> dict[str, Any]:
    """Build float-free canonical manifest parameters for an exportable 3M portfolio preset."""
    if strategy_id in HOLD_PORTFOLIO_IDS:
        raise StrategyContractError(
            "STRATEGY_ON_HOLD",
            f"{strategy_id} is on HOLD and must not be exported in Wave 0",
        )
    if strategy_id not in EXPORTABLE_PORTFOLIO_PRESETS:
        raise StrategyContractError(
            "UNSUPPORTED_PORTFOLIO_PRESET",
            f"{strategy_id!r} not in {sorted(EXPORTABLE_PORTFOLIO_PRESETS)}",
        )
    preset = EXPORTABLE_PORTFOLIO_PRESETS[strategy_id]
    units = tuple(preset["units"])
    params: dict[str, Any] = {
        "architecture": preset["architecture"],
        "base_architecture": preset["base_architecture"],
        "units": list(units),
        "allocations": _to_json_canonical(preset["allocations"]),
        "risk_budgets": _to_json_canonical(preset["risk_budgets"]),
        "gross_scale": format_canonical_decimal(preset["gross_scale"]),
        "vol_lookback_hours": int(preset["vol_lookback_hours"]),
        "vol_min_periods": int(preset["vol_min_periods"]),
        "vol_floor": format_canonical_decimal(preset["vol_floor"]),
        "vol_default": format_canonical_decimal(preset["vol_default"]),
        "derisk_vol_ratio": format_canonical_decimal(preset["derisk_vol_ratio"]),
        "derisk_scale": format_canonical_decimal(preset["derisk_scale"]),
        "derisk_short_hours": int(preset["derisk_short_hours"]),
        "derisk_long_hours": int(preset["derisk_long_hours"]),
        "derisk_hysteresis": format_canonical_decimal(preset["derisk_hysteresis"]),
        "enforce_satellite_caps": bool(preset["enforce_satellite_caps"]),
        "ta2_unit_id": TA2_3M_UNIT_ID,
        "unit_specs": {uid: _to_json_canonical(CANONICAL_UNIT_SPECS[uid]) for uid in units},
    }
    if reference_capital_usdt is not None:
        cap = parse_strict_decimal(reference_capital_usdt, "reference_capital_usdt", positive=True)
        assert cap is not None
        params["reference_capital_usdt"] = format_canonical_decimal(cap)
    return params


__all__ = [
    "CANONICAL_SATELLITE_CAPS",
    "CANONICAL_UNIT_SPECS",
    "DEFAULT_CATASTROPHE_STOP_V4",
    "DEFAULT_FILTER_SPECS",
    "ETH_SOL",
    "EXPORTABLE_PORTFOLIO_PRESETS",
    "FROZEN_UNIT_SPECS_V4",
    "HOLD_PORTFOLIO_IDS",
    "MAJORS_3",
    "TA2_3M_UNIT_ID",
    "TA2_3M_UNIT_SPEC_V4",
    "TA2_ES_UNIT_ID",
    "UNITS_3M_5SLEEVE",
    "build_preset_parameters",
    "canonical_unit_specs_as_float",
]
