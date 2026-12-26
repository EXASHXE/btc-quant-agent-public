"""S-PACK-2 unified portfolio, netting, and declarative execution-profile plugin (self-registering).

Composes ONLY the 5 frozen S-PACK-1 single-strategy units using their immutable
canonical parameters (one-way freeze: zero edits to any single-strategy unit):
- ``PK_B1_SYSA1_N301`` (``SWARM_R1_SYS_A1_N3_01``, BTC/ETH/SOL)
- ``PK_B1_S2503_VETO`` (``S25-03``, BTC/ETH/SOL)
- ``SP1_B2_R2N101_MFE`` (``SPACK1-B2-R2N101-MFE``, ETH/SOL; Astra cap <= 0.30)
- ``SP1_B3_R2N202_ES_LIQ`` (``SPACK1-B3-N202-LIQ``, ETH/SOL; Astra cap <= 0.25)
- ``SP1_B3_R2N201_ES_REG`` (``SPACK1-B3-N201-REG``, ETH/SOL; Astra cap <= 0.30)

Supports 4 lean portfolio architectures:
1. ``static_ew``: equal-weight baseline across selected frozen units.
2. ``risk_budget``: causal trailing inverse-vol / risk-budget weighting with
   satellite cap clamping and excess redistribution to uncapped core sleeves.
3. ``barbell``: explicit Core + Satellite / Trend-Crisis Barbell (Single-Core or
   Dual-Core) supporting LOO satellite pruning.
4. ``regime_derisk``: minimal causal portfolio-level realized-vol shock de-risk
   scaler layered on a base architecture (uniform scaling; never sleeve on/off).

Closes Astra ``P1.2`` via a declarative ``execution_profile`` applied AFTER
unified per-symbol netting: rebalance deadband (abs/rel), causal ``min_notional``
and ``step_size`` aware quantization/latching, and explicit micro-tier handling
(e.g. ``$500``) without ``G->X`` skip-arbitrage reliance.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import sys
import threading
from collections import OrderedDict
from collections.abc import Mapping
from decimal import Decimal, localcontext
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

if importlib.util.find_spec("quant_core") is None:
    _core_src = Path(__file__).resolve().parents[6] / "quant_core" / "src"
    if _core_src.is_dir() and str(_core_src) not in sys.path:
        sys.path.insert(0, str(_core_src))

from quant_core.plugins.sp2_portfolio_core import (
    CANONICAL_SATELLITE_CAPS,
    EXPORTABLE_PORTFOLIO_PRESETS,
    HOLD_PORTFOLIO_IDS,
    TA2_3M_UNIT_ID,
    TA2_ES_UNIT_ID,
    apply_execution_profile_step,
    canonical_unit_specs_as_float,
    enforce_row_leverage_caps,
)
from quant_core.portfolio_v2 import WEIGHT_QUANT

from ..causal_panel import (
    EPS,
    AbcWeightPolicy,
    CausalMatrixPanel,
)
from ..market_rules import APPROX_FILTER_SPECS
from ..primitives import rolling_mean, rolling_sum, shift
from ..registry import StrategyRegistry
from ..swarm_common import (
    SwarmCausalPanel,
    _build_swarm_causal_panel_cached,
    _compute_abc_features_cached,
    _copy_causal_panel,
    clear_swarm_panel_caches,
    exogenous_input_fingerprint,
    swarm_panel_cache_info,
)
from ..swarm_directional import (
    _compute_frozen_b1_host_weights_cached,
    b1_host_weight_cache_info,
    clear_b1_host_weight_cache,
)
from ._common import (
    finite_float as _finite_float,
)
from ._common import (
    make_plugin_policy_adapter,
    normalize_exogenous_opts,
    register_plugin_catalog,
    validate_active_symbols,
    validate_declared_symbols,
)

SPACK2_PORTFOLIO_CATALOG: tuple[str, ...] = ("SPACK2-PORTFOLIO",)


def _freeze_mapping(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return MappingProxyType({k: _freeze_mapping(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(_freeze_mapping(v) for v in obj)
    return obj


# Immutable frozen 5-unit ES pool from PKG-STUDIO-SPACK1-20261224 (derived from single-source Core).
FROZEN_UNIT_SPECS: Mapping[str, Mapping[str, Any]] = canonical_unit_specs_as_float(include_3m=False)

# Extended canonical unit pool adding first-class declarative 3M unit SP1_B3_R2N201_3M_H42
# (replaces Global V1 _swap_n201_to_3m harness monkey-patch while keeping ES comparators frozen).
UNIT_SPECS_ALL: Mapping[str, Mapping[str, Any]] = canonical_unit_specs_as_float(include_3m=True)

SATELLITE_CAPS: Mapping[str, float] = MappingProxyType({
    uid: float(spec["cap"])
    for uid, spec in FROZEN_UNIT_SPECS.items()
    if spec["cap"] is not None
})

ALL_SATELLITE_CAPS: Mapping[str, float] = MappingProxyType({
    uid: float(cap) for uid, cap in CANONICAL_SATELLITE_CAPS.items()
})


def get_finalist_portfolio_params(
    strategy_id: str,
    *,
    capital_usdt: float | None = 5000.0,
    min_notional_buffer: float | None = None,
) -> dict[str, Any]:
    """Return canonical SPACK2-PORTFOLIO params for an exportable 3M finalist from single-source Core."""
    if strategy_id in HOLD_PORTFOLIO_IDS:
        raise ValueError(f"{strategy_id} is on HOLD and cannot be materialized as a Wave-0 finalist")
    if strategy_id not in EXPORTABLE_PORTFOLIO_PRESETS:
        raise ValueError(
            f"Unknown Wave-0 finalist {strategy_id!r}; expected one of "
            f"{sorted(EXPORTABLE_PORTFOLIO_PRESETS)}"
        )
    preset = EXPORTABLE_PORTFOLIO_PRESETS[strategy_id]
    buf = (
        float(min_notional_buffer)
        if min_notional_buffer is not None
        else float(preset["default_min_notional_buffer"])
    )
    return {
        "architecture": str(preset["architecture"]),
        "base_architecture": str(preset["base_architecture"]),
        "units": list(preset["units"]),
        "allocations": None,
        "risk_budgets": {u: float(v) for u, v in preset["risk_budgets"].items()},
        "gross_scale": float(preset["gross_scale"]),
        "vol_lookback_hours": int(preset["vol_lookback_hours"]),
        "vol_min_periods": int(preset["vol_min_periods"]),
        "vol_floor": float(preset["vol_floor"]),
        "vol_default": float(preset["vol_default"]),
        "derisk_vol_ratio": float(preset["derisk_vol_ratio"]),
        "derisk_scale": float(preset["derisk_scale"]),
        "derisk_short_hours": int(preset["derisk_short_hours"]),
        "derisk_long_hours": int(preset["derisk_long_hours"]),
        "derisk_hysteresis": float(preset["derisk_hysteresis"]),
        "enforce_satellite_caps": bool(preset["enforce_satellite_caps"]),
        "execution_profile": {
            "profile_id": str(preset["default_profile_id"]),
            "netting_mode": "unified_net",
            "deadband_abs": 0.01,
            "deadband_rel": 0.12,
            "min_notional_aware": True,
            "step_round_aware": True,
            "min_notional_buffer": buf,
            "reference_capital_usdt": float(capital_usdt) if capital_usdt is not None else None,
            "max_gross_leverage": 1.85,
            "max_leg_leverage": 0.95,
            "btc_policy": "allow",
            "filter_overrides": None,
        },
    }

_ARCHITECTURES: tuple[str, ...] = ("static_ew", "risk_budget", "barbell", "regime_derisk")
_BASE_ARCHITECTURES: tuple[str, ...] = ("static_ew", "risk_budget", "barbell")

_DEFAULT_EXECUTION_PROFILE: dict[str, Any] = {
    "profile_id": "standard_netted",
    "netting_mode": "unified_net",
    "deadband_abs": 0.01,
    "deadband_rel": 0.12,
    "min_notional_aware": True,
    "step_round_aware": True,
    "min_notional_buffer": 1.15,
    "reference_capital_usdt": None,
    "max_gross_leverage": 1.85,
    "max_leg_leverage": 0.95,
    "btc_policy": "allow",  # allow | exclude
    "filter_overrides": None,
}

_DEFAULTS: dict[str, Any] = {
    "architecture": "barbell",
    "base_architecture": "barbell",
    "units": [
        "PK_B1_SYSA1_N301",
        "SP1_B2_R2N101_MFE",
        "SP1_B3_R2N202_ES_LIQ",
        "SP1_B3_R2N201_ES_REG",
    ],
    "allocations": None,
    "risk_budgets": None,
    "gross_scale": 1.0,
    "vol_lookback_hours": 1440,
    "vol_min_periods": 168,
    "vol_floor": 0.0005,
    "vol_default": 0.002,
    "derisk_vol_ratio": 1.80,
    "derisk_scale": 0.65,
    "derisk_short_hours": 168,
    "derisk_long_hours": 1440,
    "derisk_hysteresis": 0.15,
    "enforce_satellite_caps": True,
    "execution_profile": None,
}


def _normalize_execution_profile(raw: Any) -> dict[str, Any]:
    if raw is None:
        return dict(_DEFAULT_EXECUTION_PROFILE)
    if not isinstance(raw, Mapping) or any(not isinstance(k, str) for k in raw):
        raise ValueError("execution_profile must be a dict with string keys")
    unknown = set(raw.keys()) - set(_DEFAULT_EXECUTION_PROFILE.keys())
    if unknown:
        raise ValueError(f"Unknown execution_profile keys: {sorted(unknown)}")
    prof = dict(_DEFAULT_EXECUTION_PROFILE) | dict(raw)

    if not isinstance(prof["profile_id"], str) or not prof["profile_id"].strip():
        raise ValueError("execution_profile.profile_id must be a non-empty string")
    if prof["netting_mode"] != "unified_net":
        raise ValueError(f"Unsupported netting_mode: {prof['netting_mode']!r}")
    for bkey in ("min_notional_aware", "step_round_aware"):
        if type(prof[bkey]) is not bool:
            raise ValueError(f"execution_profile.{bkey} must be bool, got {prof[bkey]!r}")
    for fkey in ("deadband_abs", "deadband_rel"):
        fv = _finite_float(f"execution_profile.{fkey}", prof[fkey])
        if fv < 0.0:
            raise ValueError(f"execution_profile.{fkey} must be >= 0, got {fv}")
        prof[fkey] = fv
    for pkey in ("min_notional_buffer", "max_gross_leverage", "max_leg_leverage"):
        fv = _finite_float(f"execution_profile.{pkey}", prof[pkey])
        if fv <= 0.0:
            raise ValueError(f"execution_profile.{pkey} must be > 0, got {fv}")
        prof[pkey] = fv
    if prof["min_notional_buffer"] < 1.0:
        raise ValueError("execution_profile.min_notional_buffer must be >= 1.0")
    if prof["reference_capital_usdt"] is not None:
        cap = _finite_float("execution_profile.reference_capital_usdt", prof["reference_capital_usdt"])
        if cap <= 0.0:
            raise ValueError("execution_profile.reference_capital_usdt must be > 0")
        prof["reference_capital_usdt"] = cap
    if prof["btc_policy"] not in ("allow", "exclude"):
        raise ValueError(f"Invalid execution_profile.btc_policy: {prof['btc_policy']!r}")
    if prof["filter_overrides"] is not None:
        if not isinstance(prof["filter_overrides"], Mapping):
            raise ValueError("execution_profile.filter_overrides must be a mapping or None")
        clean_ov: dict[str, dict[str, float]] = {}
        for sym, spec in sorted(prof["filter_overrides"].items()):
            if sym not in APPROX_FILTER_SPECS or not isinstance(spec, Mapping):
                raise ValueError(f"Invalid filter_overrides entry for {sym!r}")
            unknown_ov = set(spec.keys()) - {"step_size", "min_notional"}
            if unknown_ov:
                raise ValueError(f"Unknown filter_overrides keys for {sym}: {sorted(unknown_ov)}")
            clean_ov[sym] = {
                "step_size": _finite_float(f"filter_overrides.{sym}.step_size", spec["step_size"]),
                "min_notional": _finite_float(
                    f"filter_overrides.{sym}.min_notional", spec["min_notional"]
                ),
            }
            if clean_ov[sym]["step_size"] <= 0.0 or clean_ov[sym]["min_notional"] < 0.0:
                raise ValueError(f"Invalid filter_overrides bounds for {sym}")
        prof["filter_overrides"] = clean_ov
    return prof


def _validate_unit_map(
    raw: Any,
    units: list[str],
    *,
    name: str,
    allow_zero: bool = False,
) -> dict[str, float]:
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError(f"{name} must be a non-empty mapping of unit_id -> weight")
    unknown = set(raw.keys()) - set(units)
    missing = set(units) - set(raw.keys())
    if unknown:
        raise ValueError(f"{name} contains unit(s) not in units: {sorted(unknown)}")
    if missing:
        raise ValueError(f"{name} missing unit(s) from units: {sorted(missing)}")
    out: dict[str, float] = {}
    for u in units:
        val = _finite_float(f"{name}.{u}", raw[u])
        if val < 0.0 or (not allow_zero and val <= 0.0):
            raise ValueError(f"{name}.{u} must be {'>= 0' if allow_zero else '> 0'}, got {val}")
        out[u] = val
    if sum(out.values()) <= 0.0:
        raise ValueError(f"{name} total must be positive")
    return out


def _check_satellite_caps(weights: dict[str, float], *, gross_scale: float) -> None:
    total = sum(weights.values())
    if total <= 0.0:
        raise ValueError("Portfolio total weight must be positive")
    for uid, w in weights.items():
        cap = ALL_SATELLITE_CAPS.get(uid)
        if cap is None:
            continue
        eff_w = w * gross_scale
        share = w / total
        if eff_w > cap + 1e-12:
            raise ValueError(
                f"Astra QA satellite cap violated for {uid}: effective weight {eff_w:.4f} > {cap:.2f}"
            )
        if share > cap + 1e-12:
            raise ValueError(
                f"Astra QA satellite cap violated for {uid}: normalized share {share:.4f} > {cap:.2f}"
            )


def normalize_spack2_portfolio_params(
    strategy_name: str,
    params: dict[str, Any] | None = None,
    *,
    for_ledger: bool = False,
) -> dict[str, Any]:
    """Fail-closed parameter validator and canonicalizer for SPACK2-PORTFOLIO."""
    if not isinstance(strategy_name, str) or strategy_name not in SPACK2_PORTFOLIO_CATALOG:
        raise ValueError(f"Unknown S-PACK-2 portfolio strategy: {strategy_name!r}")
    if params is None:
        params = {}
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{strategy_name} params must be a dict with string keys")

    unknown = params.keys() - _DEFAULTS.keys() - {"exogenous_root", "exogenous_data"}
    if unknown:
        raise ValueError(f"Unknown {strategy_name} params: {sorted(unknown)}")
    opts = dict(_DEFAULTS) | dict(params)

    arch = opts["architecture"]
    if not isinstance(arch, str) or arch.lower() not in _ARCHITECTURES:
        raise ValueError(f"Invalid architecture: {arch!r} (expected one of {_ARCHITECTURES})")
    arch = arch.lower()
    opts["architecture"] = arch

    base_arch = opts["base_architecture"]
    if not isinstance(base_arch, str) or base_arch.lower() not in _BASE_ARCHITECTURES:
        raise ValueError(
            f"Invalid base_architecture: {base_arch!r} (expected one of {_BASE_ARCHITECTURES})"
        )
    base_arch = base_arch.lower()
    opts["base_architecture"] = base_arch

    raw_units = opts["units"]
    if (
        not isinstance(raw_units, (list, tuple))
        or not raw_units
        or any(not isinstance(u, str) or u not in UNIT_SPECS_ALL for u in raw_units)
        or len(set(raw_units)) != len(raw_units)
    ):
        raise ValueError(
            f"units must be a non-empty list of distinct canonical S-PACK-1 unit IDs, got {raw_units!r}"
        )
    units = list(raw_units)
    if TA2_ES_UNIT_ID in units and TA2_3M_UNIT_ID in units:
        raise ValueError(
            f"Cannot select both {TA2_ES_UNIT_ID} and {TA2_3M_UNIT_ID} in the same portfolio"
        )
    opts["units"] = units

    if opts["enforce_satellite_caps"] is not True:
        raise ValueError(
            "enforce_satellite_caps=False is forbidden on governed SPACK2-PORTFOLIO paths"
        )

    opts["gross_scale"] = _finite_float("gross_scale", opts["gross_scale"])
    if opts["gross_scale"] <= 0.0:
        raise ValueError("gross_scale must be > 0")

    for ikey in ("vol_lookback_hours", "vol_min_periods", "derisk_short_hours", "derisk_long_hours"):
        if type(opts[ikey]) is not int or opts[ikey] <= 0:
            raise ValueError(f"{ikey} must be a positive int, got {opts[ikey]!r}")
    for fkey in ("vol_floor", "vol_default", "derisk_vol_ratio", "derisk_scale", "derisk_hysteresis"):
        opts[fkey] = _finite_float(fkey, opts[fkey])
    if opts["vol_floor"] <= 0.0 or opts["vol_default"] <= 0.0:
        raise ValueError("vol_floor and vol_default must be > 0")
    if opts["vol_min_periods"] > opts["vol_lookback_hours"]:
        raise ValueError("vol_min_periods must be <= vol_lookback_hours")
    if opts["derisk_vol_ratio"] <= 1.0:
        raise ValueError("derisk_vol_ratio must be > 1.0")
    if not (0.0 < opts["derisk_scale"] <= 1.0):
        raise ValueError("derisk_scale must be in (0, 1]")
    if not (0.0 <= opts["derisk_hysteresis"] < opts["derisk_vol_ratio"] - 1.0):
        raise ValueError("derisk_hysteresis must be in [0, derisk_vol_ratio - 1)")
    if opts["derisk_short_hours"] >= opts["derisk_long_hours"]:
        raise ValueError("derisk_short_hours must be < derisk_long_hours")

    eff_base = base_arch if arch == "regime_derisk" else arch

    # Fail closed on inactive architecture parameters (closing Astra P2.1 class).
    if arch != "regime_derisk":
        if "base_architecture" in params and base_arch != arch:
            raise ValueError(
                f"base_architecture is only valid for architecture='regime_derisk', got {arch!r}"
            )
        opts["base_architecture"] = arch
        for dk in (
            "derisk_vol_ratio",
            "derisk_scale",
            "derisk_short_hours",
            "derisk_long_hours",
            "derisk_hysteresis",
        ):
            if dk in params and params[dk] != _DEFAULTS[dk]:
                raise ValueError(f"{dk} is inactive when architecture={arch!r}")

    if eff_base != "risk_budget":
        if opts["risk_budgets"] is not None:
            raise ValueError(f"risk_budgets is inactive when base architecture is {eff_base!r}")
        for vk in ("vol_lookback_hours", "vol_min_periods", "vol_floor", "vol_default"):
            if vk in params and params[vk] != _DEFAULTS[vk]:
                raise ValueError(f"{vk} is inactive when base architecture is {eff_base!r}")

    if eff_base == "static_ew":
        if opts["allocations"] is not None:
            raise ValueError("allocations is inactive for architecture='static_ew'")
        eq_w = {u: 1.0 / len(units) for u in units}
        if opts["enforce_satellite_caps"]:
            _check_satellite_caps(eq_w, gross_scale=opts["gross_scale"])
    elif eff_base == "barbell":
        if opts["allocations"] is None:
            raise ValueError("architecture='barbell' requires explicit allocations dict")
        allocs = _validate_unit_map(opts["allocations"], units, name="allocations", allow_zero=False)
        if opts["enforce_satellite_caps"]:
            _check_satellite_caps(allocs, gross_scale=opts["gross_scale"])
        opts["allocations"] = allocs
    elif eff_base == "risk_budget":
        if opts["allocations"] is not None:
            raise ValueError("allocations is inactive for architecture='risk_budget'")
        if opts["risk_budgets"] is None:
            rb = {u: 1.0 / len(units) for u in units}
        else:
            rb = _validate_unit_map(opts["risk_budgets"], units, name="risk_budgets", allow_zero=False)
        if (
            opts["enforce_satellite_caps"]
            and all(u in ALL_SATELLITE_CAPS for u in units)
            and sum(ALL_SATELLITE_CAPS[u] for u in units) + 1e-12 < opts["gross_scale"]
        ):
            raise ValueError(
                "All units are capped satellites and aggregate cap < gross_scale"
            )
        opts["risk_budgets"] = rb

    opts["execution_profile"] = _normalize_execution_profile(opts["execution_profile"])

    normalize_exogenous_opts(opts, for_ledger=for_ledger)
    return opts


def declared_symbols_for_units(units: list[str], btc_policy: str = "allow") -> tuple[str, ...]:
    """Return sorted tuple of symbols declared by the selected canonical units."""
    syms: set[str] = set()
    for uid in units:
        syms.update(UNIT_SPECS_ALL[uid]["symbols"])
    if btc_policy == "exclude":
        syms.discard("BTCUSDT")
    return tuple(sorted(syms))


_SPACK2_RAW_NET_CACHE_MAXSIZE = 16
_SPACK2_WEIGHTS_CACHE_MAXSIZE = 32
_SPACK2_CACHE_LOCK = threading.RLock()
_SPACK2_RAW_NET_CACHE: OrderedDict[
    tuple[Any, ...], tuple[np.ndarray, dict[str, Any]]
] = OrderedDict()
_SPACK2_RAW_NET_STATS: dict[str, int] = {"hits": 0, "misses": 0}
_SPACK2_WEIGHTS_CACHE: OrderedDict[
    tuple[Any, ...], tuple[np.ndarray, dict[str, Any]]
] = OrderedDict()
_SPACK2_WEIGHTS_STATS: dict[str, int] = {"hits": 0, "misses": 0}

_DEC_EPS = Decimal("1e-12")
_DEC_MIN_AVAIL = Decimal("1e-6")
_DEC_ZERO = Decimal("0")
_DEC_ONE = Decimal("1")


def clear_spack2_portfolio_caches(*, include_upstream: bool = True) -> None:
    """Clear bounded SPACK2 pre-execution and post-execution portfolio weight caches."""
    with _SPACK2_CACHE_LOCK:
        _SPACK2_RAW_NET_CACHE.clear()
        _SPACK2_RAW_NET_STATS["hits"] = 0
        _SPACK2_RAW_NET_STATS["misses"] = 0
        _SPACK2_WEIGHTS_CACHE.clear()
        _SPACK2_WEIGHTS_STATS["hits"] = 0
        _SPACK2_WEIGHTS_STATS["misses"] = 0
    if include_upstream:
        from .spack1_crisis import clear_spack1_crisis_weight_cache
        from .spack1_microstructure import clear_spack1_micro_weight_cache

        clear_swarm_panel_caches()
        clear_b1_host_weight_cache()
        clear_spack1_crisis_weight_cache()
        clear_spack1_micro_weight_cache()


def spack2_portfolio_cache_info() -> dict[str, dict[str, int]]:
    """Return cache hit/miss/occupancy counters for SPACK2 and upstream causal caches."""
    from .spack1_crisis import spack1_crisis_weight_cache_info
    from .spack1_microstructure import spack1_micro_weight_cache_info

    with _SPACK2_CACHE_LOCK:
        info: dict[str, dict[str, int]] = {
            "raw_net": {
                **_SPACK2_RAW_NET_STATS,
                "currsize": len(_SPACK2_RAW_NET_CACHE),
                "maxsize": _SPACK2_RAW_NET_CACHE_MAXSIZE,
            },
            "portfolio_weights": {
                **_SPACK2_WEIGHTS_STATS,
                "currsize": len(_SPACK2_WEIGHTS_CACHE),
                "maxsize": _SPACK2_WEIGHTS_CACHE_MAXSIZE,
            },
        }
    info.update(swarm_panel_cache_info())
    info["b1_host"] = b1_host_weight_cache_info()
    info["spack1_crisis"] = spack1_crisis_weight_cache_info()
    info["spack1_micro"] = spack1_micro_weight_cache_info()
    return info


def _compute_frozen_unit_weight(
    unit_id: str,
    panel_1h: pd.DataFrame,
    exog_kw: dict[str, Any],
    *,
    panel_fp: str | None = None,
    sp: SwarmCausalPanel | None = None,
    exog_fp: str | None = None,
    readonly: bool = False,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray | None]:
    spec = UNIT_SPECS_ALL[unit_id]
    strat = spec["strategy"]
    params = dict(spec["params"])
    if "symbols_subset" in params and isinstance(params["symbols_subset"], tuple):
        params["symbols_subset"] = list(params["symbols_subset"])
    if spec["uses_exogenous"]:
        params.update(exog_kw)
    need_vol = not readonly
    if strat in ("SWARM_R1_SYS_A1_N3_01", "S25-03"):
        c, w, v = _compute_frozen_b1_host_weights_cached(
            strat, panel_1h, params, panel_fp=panel_fp, sp=sp, exog_fp=exog_fp, need_vol=need_vol
        )
    elif strat == "SPACK1-B2-R2N101-MFE":
        from .spack1_crisis import _compute_spack1_crisis_weights_cached

        c, w, v, _ = _compute_spack1_crisis_weights_cached(
            strat, panel_1h, params, panel_fp=panel_fp, sp=sp, need_vol=need_vol
        )
    elif strat in ("SPACK1-B3-N202-LIQ", "SPACK1-B3-N201-REG"):
        from .spack1_microstructure import _compute_spack1_micro_weights_cached

        c, w, v, _ = _compute_spack1_micro_weights_cached(
            strat, panel_1h, params, panel_fp=panel_fp, sp=sp, need_vol=need_vol
        )
    else:
        raise ValueError(f"Unsupported frozen unit strategy: {strat!r}")
    if readonly:
        return c, w, v
    assert v is not None
    return _copy_causal_panel(c), w.copy(), v.copy()


def _compute_causal_risk_budget_weights(
    c: CausalMatrixPanel,
    units: list[str],
    sleeves: list[np.ndarray],
    risk_budgets: dict[str, float],
    *,
    lookback_hours: int,
    min_periods: int,
    gross_scale: float,
    default_vol: float,
    floor_vol: float,
    enforce_caps: bool,
) -> tuple[np.ndarray, np.ndarray]:
    """Strictly causal 1-bar-lagged trailing realized-vol risk-budget allocator.

    Preserves exact 50-digit ``Decimal`` arithmetic identical to single-source
    ``compute_risk_budget_allocation_row`` from ``quant_core.plugins.sp2_portfolio_core``
    while hoisting invariant Decimal conversions and ``localcontext(prec=50)`` setup
    across the panel horizon.
    """
    px = pd.DataFrame(c.close).ffill().to_numpy(dtype="float64")
    bret = np.zeros_like(px)
    bret[1:] = np.clip(px[1:] / np.maximum(px[:-1], EPS) - 1.0, -0.5, 1.0)
    bret = np.nan_to_num(bret, nan=0.0, posinf=0.0, neginf=0.0)

    sleeve_vols: list[np.ndarray] = []
    for ws in sleeves:
        wh = np.zeros_like(ws)
        wh[1:] = ws[:-1]
        hp = (wh * bret).sum(axis=1)
        rv = (
            pd.Series(hp)
            .rolling(lookback_hours, min_periods=min_periods)
            .std()
            .shift(1)
            .fillna(default_vol)
            .clip(lower=floor_vol)
            .to_numpy(dtype="float64")
        )
        sleeve_vols.append(rv)

    t_len, n_sym = sleeves[0].shape
    n_u = len(units)
    if t_len == 0 or n_u == 0:
        return np.zeros((t_len, n_sym), dtype="float64"), np.zeros((t_len, n_u), dtype="float64")

    sleeve_mvs = [memoryview(np.ascontiguousarray(ws, dtype=np.float64)) for ws in sleeves]
    vol_mvs = [memoryview(np.ascontiguousarray(rv, dtype=np.float64)) for rv in sleeve_vols]
    combined = np.zeros((t_len, n_sym), dtype="float64")
    shares_arr = np.zeros((t_len, n_u), dtype="float64")
    comb_mv = memoryview(combined.ravel())
    shares_mv = memoryview(shares_arr.ravel())

    _isfinite = math.isfinite
    _Decimal = Decimal
    _repr = repr
    dec_eps = _DEC_EPS
    dec_min_avail = _DEC_MIN_AVAIL
    zero = _DEC_ZERO
    one = _DEC_ONE

    with localcontext() as ctx:
        ctx.prec = 50
        gs_d = _Decimal(_repr(float(gross_scale)))
        b_ds = [_Decimal(_repr(float(risk_budgets[uid]))) for uid in units]
        has_cap = False
        max_shares = [one] * n_u
        cap_thresh = [one + dec_eps] * n_u
        if enforce_caps:
            denom_gs = max(one, gs_d)
            for k, uid in enumerate(units):
                raw_cap = CANONICAL_SATELLITE_CAPS.get(uid)
                if raw_cap is not None:
                    has_cap = True
                    scaled_cap = raw_cap / denom_gs
                    ms = min(scaled_cap, raw_cap)
                    max_shares[k] = ms
                    cap_thresh[k] = ms + dec_eps

        prev_vols: tuple[float, ...] | None = None
        last_v: list[float] = [math.nan] * n_u
        last_alloc: list[Decimal] = [zero] * n_u
        eff_w: list[Decimal] = [zero] * n_u
        prev_share_row: list[float] = [0.0] * n_u
        last_w = [[0.0] * n_sym for _ in range(n_u)]
        last_wd = [[zero] * n_sym for _ in range(n_u)]

        for t in range(t_len):
            vols_t = tuple(vol_mvs[k][t] for k in range(n_u))
            if vols_t != prev_vols:
                prev_vols = vols_t
                alloc_sum = zero
                raw_alloc = [zero] * n_u
                for k in range(n_u):
                    v_f = vols_t[k]
                    if v_f == last_v[k]:
                        a = last_alloc[k]
                    else:
                        if _isfinite(v_f) and v_f > 0.0:
                            v_d = _Decimal(_repr(v_f))
                            v_d = max(v_d, dec_eps)
                        else:
                            v_d = dec_eps
                        a = b_ds[k] / v_d
                        last_v[k] = v_f
                        last_alloc[k] = a
                    raw_alloc[k] = a
                    alloc_sum += a

                alloc_sum = max(alloc_sum, dec_eps)
                shares = [a / alloc_sum for a in raw_alloc]

                if enforce_caps and has_cap:
                    for _ in range(n_u):
                        excess = zero
                        any_over = False
                        for k in range(n_u):
                            if shares[k] > cap_thresh[k]:
                                any_over = True
                                excess += shares[k] - max_shares[k]
                        if not any_over:
                            break
                        avail_sum = zero
                        avail = [zero] * n_u
                        for k in range(n_u):
                            sk = shares[k]
                            mk = max_shares[k]
                            if sk > mk:
                                sk = mk
                                shares[k] = sk
                            if (mk - sk) > dec_eps:
                                av = max(dec_min_avail, sk)
                                avail[k] = av
                                avail_sum += av
                        if avail_sum > zero:
                            denom = max(dec_eps, avail_sum)
                            for k in range(n_u):
                                shares[k] += excess * (avail[k] / denom)
                    for k in range(n_u):
                        shares[k] = min(shares[k], max_shares[k])

                eff_w = [gs_d * shares[k] for k in range(n_u)]
                prev_share_row = [float(s) for s in shares]

            s_off = t * n_u
            for k in range(n_u):
                shares_mv[s_off + k] = prev_share_row[k]

            if n_sym == 3:
                r0 = zero
                r1 = zero
                r2 = zero
                any_nz = False
                for k in range(n_u):
                    smv = sleeve_mvs[k]
                    w0 = smv[t, 0]
                    w1 = smv[t, 1]
                    w2 = smv[t, 2]
                    if w0 == 0.0 and w1 == 0.0 and w2 == 0.0:
                        continue
                    ew = eff_w[k]
                    lwk = last_w[k]
                    lwdk = last_wd[k]
                    if w0 != 0.0 and _isfinite(w0):
                        any_nz = True
                        if w0 == lwk[0]:
                            wd = lwdk[0]
                        else:
                            wd = _Decimal(_repr(w0))
                            lwk[0] = w0
                            lwdk[0] = wd
                        r0 += ew * wd
                    if w1 != 0.0 and _isfinite(w1):
                        any_nz = True
                        if w1 == lwk[1]:
                            wd = lwdk[1]
                        else:
                            wd = _Decimal(_repr(w1))
                            lwk[1] = w1
                            lwdk[1] = wd
                        r1 += ew * wd
                    if w2 != 0.0 and _isfinite(w2):
                        any_nz = True
                        if w2 == lwk[2]:
                            wd = lwdk[2]
                        else:
                            wd = _Decimal(_repr(w2))
                            lwk[2] = w2
                            lwdk[2] = wd
                        r2 += ew * wd
                if any_nz:
                    c_off = t * 3
                    comb_mv[c_off] = float(r0)
                    comb_mv[c_off + 1] = float(r1)
                    comb_mv[c_off + 2] = float(r2)
            else:
                raw_net_d = [zero] * n_sym
                any_nz = False
                for k in range(n_u):
                    ew = eff_w[k]
                    smv = sleeve_mvs[k]
                    lwk = last_w[k]
                    lwdk = last_wd[k]
                    for j in range(n_sym):
                        wj = smv[t, j]
                        if wj != 0.0 and _isfinite(wj):
                            any_nz = True
                            if wj == lwk[j]:
                                wd = lwdk[j]
                            else:
                                wd = _Decimal(_repr(wj))
                                lwk[j] = wj
                                lwdk[j] = wd
                            raw_net_d[j] += ew * wd
                if any_nz:
                    c_off = t * n_sym
                    for j in range(n_sym):
                        comb_mv[c_off + j] = float(raw_net_d[j])

    return combined, shares_arr


def _compute_causal_regime_derisk_scaler(
    c: CausalMatrixPanel,
    *,
    short_hours: int,
    long_hours: int,
    vol_ratio_thresh: float,
    derisk_scale: float,
    hysteresis: float,
) -> np.ndarray:
    """Minimal causal realized-vol shock scaler using equal-weighted BTC+ETH trailing RV."""
    anchor_idxs = [c.sym_to_idx[s] for s in ("BTCUSDT", "ETHUSDT") if s in c.sym_to_idx]
    if not anchor_idxs:
        anchor_idxs = list(range(len(c.symbols)))
    rv_mat = np.nan_to_num(c.rv_5m[:, anchor_idxs], nan=0.0)
    rv_short = rolling_sum(rv_mat, short_hours, max(24, short_hours // 2))
    rv_long = rolling_sum(rv_mat, long_hours, max(168, long_hours // 2))
    scale_fac = float(short_hours) / float(long_hours)
    ratio = np.sqrt(np.maximum(rv_short, 0.0) / (np.maximum(rv_long, 0.0) * scale_fac + EPS))
    # 24h causal smoothing + 1-bar shift to guarantee zero lookahead
    ratio_s = shift(rolling_mean(ratio, 24, 12), 1)
    finite_cnt = np.sum(np.isfinite(ratio_s), axis=1)
    ratio_sum = np.where(np.isfinite(ratio_s), ratio_s, 0.0).sum(axis=1)
    agg_ratio = np.where(finite_cnt > 0, ratio_sum / np.maximum(finite_cnt, 1), np.nan)

    t_len = len(agg_ratio)
    scaler = np.ones(t_len, dtype="float64")
    derisked = False
    exit_thresh = vol_ratio_thresh - hysteresis
    for t in range(t_len):
        val = float(agg_ratio[t])
        if not math.isfinite(val):
            scaler[t] = 1.0
            continue
        if not derisked and val >= vol_ratio_thresh:
            derisked = True
        elif derisked and val <= exit_thresh:
            derisked = False
        scaler[t] = derisk_scale if derisked else 1.0
    return scaler


def _enforce_row_leverage_caps(
    cand: np.ndarray,
    prev_held: np.ndarray,
    *,
    max_leg: float,
    max_gross: float,
    step_by_j: np.ndarray | None = None,
    minn_by_j: np.ndarray | None = None,
    px_row: np.ndarray | None = None,
    ref_cap: float | None = None,
    buf: float = 1.15,
    step_round_aware: bool = False,
    min_notional_aware: bool = False,
) -> np.ndarray:
    """Delegate row cap enforcement to single-source pure-stdlib zero-tolerance kernel."""
    capped = enforce_row_leverage_caps(
        [float(v) for v in cand],
        [float(v) for v in prev_held],
        max_leg=float(max_leg),
        max_gross=float(max_gross),
        step_by_j=[float(v) for v in step_by_j] if step_by_j is not None else None,
        minn_by_j=[float(v) for v in minn_by_j] if minn_by_j is not None else None,
        px_row=[float(v) for v in px_row] if px_row is not None else None,
        ref_cap=float(ref_cap) if ref_cap is not None else None,
        buf=float(buf),
        step_round_aware=bool(step_round_aware),
        min_notional_aware=bool(min_notional_aware),
    )
    return np.asarray(capped, dtype="float64")


def _apply_execution_profile(
    c: CausalMatrixPanel,
    net_weights: np.ndarray,
    profile: dict[str, Any],
    *,
    capital_usdt: float | None = None,
) -> np.ndarray:
    """Apply single-source declarative post-netting profile with zero-tolerance G1_EPS closure."""
    w_in = np.nan_to_num(net_weights.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    t_len, n_sym = w_in.shape
    if t_len == 0:
        return np.zeros((0, n_sym), dtype="float64")

    max_leg_dec = Decimal(repr(float(profile["max_leg_leverage"])))
    max_gross_dec = Decimal(repr(float(profile["max_gross_leverage"])))
    max_leg = float(max_leg_dec)
    max_gross = float(max_gross_dec)
    safe_gross_lim = max_gross - 1e-13
    abs_tol = float(profile["deadband_abs"])
    rel_tol = float(profile["deadband_rel"])
    btc_policy = str(profile["btc_policy"])
    min_notional_aware = bool(profile["min_notional_aware"])
    step_round_aware = bool(profile["step_round_aware"])
    buf = float(profile["min_notional_buffer"])

    ref_cap = (
        float(profile["reference_capital_usdt"])
        if profile["reference_capital_usdt"] is not None
        else (float(capital_usdt) if capital_usdt is not None else None)
    )

    overrides = profile["filter_overrides"] or {}
    step_by_j: list[float] = []
    minn_by_j: list[float] = []
    for sym in c.symbols:
        if sym in overrides:
            step_by_j.append(float(overrides[sym]["step_size"]))
            minn_by_j.append(float(overrides[sym]["min_notional"]))
        else:
            step_s, _, _, _, minn_s = APPROX_FILTER_SPECS.get(
                sym, ("0.001", "0.01", "0.001", "1000", "100")
            )
            step_by_j.append(float(step_s))
            minn_by_j.append(float(minn_s))

    syms = tuple(c.symbols)
    has_db = abs_tol > 0.0 or rel_tol > 0.0
    has_exec = ref_cap is not None and ref_cap > 0.0 and (min_notional_aware or step_round_aware)
    btc_idx = syms.index("BTCUSDT") if (btc_policy == "exclude" and "BTCUSDT" in syms) else -1

    w_mv = memoryview(np.ascontiguousarray(w_in, dtype=np.float64))
    close_mv = memoryview(np.ascontiguousarray(c.close, dtype=np.float64))
    out = np.zeros((t_len, n_sym), dtype="float64")
    out_mv = memoryview(out.ravel())
    held_db = [0.0] * n_sym
    held_exec = [0.0] * n_sym
    prev_out = [0.0] * n_sym
    prev_emitted_raw: list[float] = [0.0] * n_sym
    w = [0.0] * n_sym

    _isfinite = math.isfinite
    _floor = math.floor
    _copysign = math.copysign
    _abs = abs

    for t in range(t_len):
        for j in range(n_sym):
            w[j] = w_mv[t, j]
        if btc_idx >= 0:
            w[btc_idx] = 0.0
        gross = 0.0
        for j in range(n_sym):
            v = w[j]
            if v > max_leg:
                v = max_leg
                w[j] = v
            elif v < -max_leg:
                v = -max_leg
                w[j] = v
            gross += -v if v < 0.0 else v
        if gross > max_gross:
            scale = max_gross / (max(EPS, gross))
            for j in range(n_sym):
                w[j] *= scale

        # Exact unchanged-row fast path: skip Decimal quantization when neither latch nor
        # cap enforcement can alter the previously emitted quantized weights.
        fast_ok = True
        db_changed = False
        next_db = held_db
        if has_db:
            cand_db = list(held_db)
            for j in range(n_sym):
                tw = w[j]
                cw = held_db[j]
                if -1e-12 <= tw <= 1e-12:
                    if cw != 0.0:
                        cand_db[j] = 0.0
                        db_changed = True
                else:
                    acw = -cw if cw < 0.0 else cw
                    tol = rel_tol * acw
                    tol = max(tol, abs_tol)
                    if acw <= 1e-12 or (cw * tw) < 0.0 or _abs(tw - cw) > tol:
                        cand_db[j] = tw
                        db_changed = True
            if db_changed:
                db_gross = 0.0
                for j in range(n_sym):
                    v = cand_db[j]
                    av = -v if v < 0.0 else v
                    if av > max_leg:
                        fast_ok = False
                        break
                    db_gross += av
                if fast_ok and db_gross > safe_gross_lim:
                    fast_ok = False
                if fast_ok:
                    next_db = cand_db
            w_eff = next_db
        else:
            w_eff = w

        if fast_ok and has_exec:
            assert ref_cap is not None
            exec_changed = False
            for j in range(n_sym):
                tw = w_eff[j]
                cw = held_exec[j]
                px = close_mv[t, j]
                if -1e-12 <= tw <= 1e-12:
                    if cw != 0.0:
                        exec_changed = True
                        break
                    continue
                if not (px > 0.0 and _isfinite(px)):
                    continue
                step = step_by_j[j]
                min_n = minn_by_j[j]
                lot_notional = step * px
                min_exec_notional = (max(min_n, lot_notional)) * buf
                target_notional = (-tw if tw < 0.0 else tw) * ref_cap
                if step_round_aware:
                    steps_target = _floor(
                        target_notional / (max(EPS, lot_notional))
                    )
                else:
                    steps_target = 1
                fillable_target = (
                    not min_notional_aware or target_notional >= min_exec_notional
                ) and (
                    not step_round_aware
                    or (steps_target >= 1 and steps_target * lot_notional >= min_n * buf)
                )
                if not fillable_target:
                    if ((-1e-12 <= cw <= 1e-12) or (cw * tw) < 0.0) and cw != 0.0:
                        exec_changed = True
                        break
                    continue
                if step_round_aware and lot_notional > 0.0:
                    tw_eff = _copysign((steps_target * lot_notional) / ref_cap, tw)
                else:
                    tw_eff = tw
                if (-1e-12 <= cw <= 1e-12) or (cw * tw_eff) < 0.0:
                    if tw_eff != cw:
                        exec_changed = True
                        break
                else:
                    delta_notional = _abs(tw_eff - cw) * ref_cap
                    if _abs(tw_eff) > _abs(cw):
                        min_delta = min_exec_notional
                    else:
                        lb = lot_notional * buf
                        min_delta = max(lb, 1e-09)
                    if delta_notional >= min_delta and tw_eff != cw:
                        exec_changed = True
                        break
            if not exec_changed:
                held_db = next_db
                o_off = t * n_sym
                for j in range(n_sym):
                    out_mv[o_off + j] = prev_out[j]
                continue
        elif (
            (fast_ok and has_db and not db_changed)
            or (fast_ok and not has_db and not has_exec and w == prev_emitted_raw)
        ):
            o_off = t * n_sym
            for j in range(n_sym):
                out_mv[o_off + j] = prev_out[j]
            continue

        quantized, held_db, held_exec = apply_execution_profile_step(
            syms,
            [w_mv[t, j] for j in range(n_sym)],
            [close_mv[t, j] for j in range(n_sym)],
            held_db,
            held_exec,
            btc_policy=btc_policy,
            deadband_abs=abs_tol,
            deadband_rel=rel_tol,
            max_gross_leverage=max_gross_dec,
            max_leg_leverage=max_leg_dec,
            min_notional_aware=min_notional_aware,
            step_round_aware=step_round_aware,
            min_notional_buffer=buf,
            ref_cap=ref_cap,
            step_by_j=step_by_j,
            minn_by_j=minn_by_j,
            weight_quant=WEIGHT_QUANT,
        )
        prev_out = [float(quantized[sym]) for sym in syms]
        if not has_db and not has_exec:
            prev_emitted_raw = list(w)
        o_off = t * n_sym
        for j in range(n_sym):
            out_mv[o_off + j] = prev_out[j]
    return out


def _compute_spack2_raw_net_cached(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    opts: dict[str, Any],
    *,
    panel_fp: str,
    sp: SwarmCausalPanel,
    exog_kw: dict[str, Any],
    exog_fp: str,
) -> tuple[tuple[Any, ...], CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute/cache capital- and execution-profile-independent raw_net weights."""
    pre_exec_opts = {
        k: v
        for k, v in opts.items()
        if k not in ("execution_profile", "exogenous_root", "exogenous_data")
    }
    raw_key = (
        strategy_name,
        panel_fp,
        exog_fp,
        json.dumps(pre_exec_opts, sort_keys=True, separators=(",", ":")),
    )
    c = sp.base
    with _SPACK2_CACHE_LOCK:
        cached = _SPACK2_RAW_NET_CACHE.get(raw_key)
        if cached is not None:
            _SPACK2_RAW_NET_CACHE.move_to_end(raw_key)
            _SPACK2_RAW_NET_STATS["hits"] += 1
            raw_c, meta_c = cached
            vol_c = _compute_abc_features_cached(panel_fp, c)["vol_7d"]
            return raw_key, c, raw_c, vol_c, meta_c

    f = _compute_abc_features_cached(panel_fp, c)
    vol_7d = f["vol_7d"]

    sleeve_mats: list[np.ndarray] = []
    for uid in opts["units"]:
        _, sw, _ = _compute_frozen_unit_weight(
            uid,
            panel_1h,
            exog_kw,
            panel_fp=panel_fp,
            sp=sp,
            exog_fp=exog_fp,
            readonly=True,
        )
        sleeve_mats.append(sw)

    arch = opts["architecture"]
    eff_base = opts["base_architecture"] if arch == "regime_derisk" else arch
    gross_scale = float(opts["gross_scale"])
    meta: dict[str, Any] = {
        "strategy": strategy_name,
        "architecture": arch,
        "units": list(opts["units"]),
    }

    if eff_base == "static_ew":
        w_each = gross_scale / len(opts["units"])
        raw_net = sum(w_each * sw for sw in sleeve_mats)
        meta["effective_weights"] = {u: w_each for u in opts["units"]}
    elif eff_base == "barbell":
        allocs = opts["allocations"]
        raw_net = sum(
            (gross_scale * allocs[u]) * sw for u, sw in zip(opts["units"], sleeve_mats, strict=True)
        )
        meta["effective_weights"] = {u: gross_scale * allocs[u] for u in opts["units"]}
    else:  # risk_budget
        raw_net, shares = _compute_causal_risk_budget_weights(
            c,
            opts["units"],
            sleeve_mats,
            opts["risk_budgets"],
            lookback_hours=int(opts["vol_lookback_hours"]),
            min_periods=int(opts["vol_min_periods"]),
            gross_scale=gross_scale,
            default_vol=float(opts["vol_default"]),
            floor_vol=float(opts["vol_floor"]),
            enforce_caps=bool(opts["enforce_satellite_caps"]),
        )
        meta["mean_shares"] = {
            u: round(float(shares[:, k].mean()), 4) for k, u in enumerate(opts["units"])
        }
        meta["max_effective_weights"] = {
            u: round(float((gross_scale * shares[:, k]).max()), 4)
            for k, u in enumerate(opts["units"])
        }

    if arch == "regime_derisk":
        scaler = _compute_causal_regime_derisk_scaler(
            c,
            short_hours=int(opts["derisk_short_hours"]),
            long_hours=int(opts["derisk_long_hours"]),
            vol_ratio_thresh=float(opts["derisk_vol_ratio"]),
            derisk_scale=float(opts["derisk_scale"]),
            hysteresis=float(opts["derisk_hysteresis"]),
        )
        raw_net = raw_net * scaler[:, None]
        meta["derisk_active_frac"] = round(float(np.mean(scaler < 1.0 - 1e-9)), 4)

    raw_net = np.asarray(raw_net, dtype="float64")
    raw_net.flags.writeable = False
    meta_copy = copy.deepcopy(meta)
    with _SPACK2_CACHE_LOCK:
        _SPACK2_RAW_NET_STATS["misses"] += 1
        _SPACK2_RAW_NET_CACHE[raw_key] = (raw_net, meta_copy)
        _SPACK2_RAW_NET_CACHE.move_to_end(raw_key)
        while len(_SPACK2_RAW_NET_CACHE) > _SPACK2_RAW_NET_CACHE_MAXSIZE:
            _SPACK2_RAW_NET_CACHE.popitem(last=False)
    return raw_key, c, raw_net, vol_7d, meta_copy


def _compute_spack2_portfolio_weights_cached(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    capital_usdt: float | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Return read-only cached (c, weights, vol_7d, meta) keyed by content fingerprints."""
    opts = normalize_spack2_portfolio_params(strategy_name, params)
    exog_kw: dict[str, Any] = {}
    if "exogenous_root" in opts:
        exog_kw["exogenous_root"] = opts["exogenous_root"]
    if "exogenous_data" in opts:
        exog_kw["exogenous_data"] = opts["exogenous_data"]

    panel_fp, sp = _build_swarm_causal_panel_cached(panel_1h)
    c = sp.base
    req_syms = declared_symbols_for_units(opts["units"], btc_policy="allow")
    missing = [s for s in req_syms if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"{strategy_name} requested symbol(s) absent from panel: {missing}")

    uses_exog = any(UNIT_SPECS_ALL[uid]["uses_exogenous"] for uid in opts["units"])
    exog_fp = (
        exogenous_input_fingerprint(
            exogenous_root=exog_kw.get("exogenous_root"),
            exogenous_data=exog_kw.get("exogenous_data"),
        )
        if uses_exog
        else ""
    )

    pre_exec_opts = {
        k: v
        for k, v in opts.items()
        if k not in ("execution_profile", "exogenous_root", "exogenous_data")
    }
    raw_key = (
        strategy_name,
        panel_fp,
        exog_fp,
        json.dumps(pre_exec_opts, sort_keys=True, separators=(",", ":")),
    )
    prof = opts["execution_profile"]
    eff_ref_cap = (
        float(prof["reference_capital_usdt"])
        if prof["reference_capital_usdt"] is not None
        else (float(capital_usdt) if capital_usdt is not None else None)
    )
    full_key = (
        raw_key,
        json.dumps(prof, sort_keys=True, separators=(",", ":")),
        eff_ref_cap,
    )
    with _SPACK2_CACHE_LOCK:
        cached = _SPACK2_WEIGHTS_CACHE.get(full_key)
        if cached is not None:
            _SPACK2_WEIGHTS_CACHE.move_to_end(full_key)
            _SPACK2_WEIGHTS_STATS["hits"] += 1
            w_c, meta_c = cached
            vol_c = _compute_abc_features_cached(panel_fp, c)["vol_7d"]
            return c, w_c, vol_c, meta_c

    _, c, raw_net, vol_7d, meta = _compute_spack2_raw_net_cached(
        strategy_name,
        panel_1h,
        opts,
        panel_fp=panel_fp,
        sp=sp,
        exog_kw=exog_kw,
        exog_fp=exog_fp,
    )
    weights = _apply_execution_profile(c, raw_net, prof, capital_usdt=capital_usdt)
    weights = np.nan_to_num(weights.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    weights.flags.writeable = False
    meta_copy = copy.deepcopy(meta)
    with _SPACK2_CACHE_LOCK:
        _SPACK2_WEIGHTS_STATS["misses"] += 1
        _SPACK2_WEIGHTS_CACHE[full_key] = (weights, meta_copy)
        _SPACK2_WEIGHTS_CACHE.move_to_end(full_key)
        while len(_SPACK2_WEIGHTS_CACHE) > _SPACK2_WEIGHTS_CACHE_MAXSIZE:
            _SPACK2_WEIGHTS_CACHE.popitem(last=False)
    return c, weights, vol_7d, meta_copy


def compute_spack2_portfolio_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    capital_usdt: float | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute strictly causal netted target weights and diagnostics for SPACK2-PORTFOLIO."""
    c, weights, vol_7d, meta = _compute_spack2_portfolio_weights_cached(
        strategy_name, panel_1h, params, capital_usdt=capital_usdt
    )
    return _copy_causal_panel(c), weights.copy(), vol_7d.copy(), copy.deepcopy(meta)


def build_spack2_portfolio_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    symbols: tuple[str, ...] | list[str] | None = None,
    capital_usdt: float | None = None,
) -> AbcWeightPolicy:
    """Build runnable V2 AbcWeightPolicy for SPACK2-PORTFOLIO with upfront universe validation."""
    opts = normalize_spack2_portfolio_params(strategy_name, params)
    declared = declared_symbols_for_units(
        opts["units"], btc_policy=opts["execution_profile"]["btc_policy"]
    )
    validate_declared_symbols(strategy_name, declared, symbols)
    c, weights, vol_7d, _ = _compute_spack2_portfolio_weights_cached(
        strategy_name, panel_1h, params, capital_usdt=capital_usdt
    )
    validate_active_symbols(strategy_name, c, weights, symbols)
    return AbcWeightPolicy(
        policy_id=strategy_name,
        causal_panel=c,
        target_weights=weights,
        daily_vol=vol_7d,
        terminal_buffer_hours=4,
        is_portfolio=True,
        start_ms=start_ms,
    )


_policy_adapter = make_plugin_policy_adapter(build_spack2_portfolio_policy, pass_capital=True)


def register(registry: StrategyRegistry) -> None:
    """Self-register SPACK2-PORTFOLIO plugin into StrategyRegistry."""
    register_plugin_catalog(
        registry,
        catalog=SPACK2_PORTFOLIO_CATALOG,
        builder=_policy_adapter,
        family="spack2_portfolio",
        normalize_params=normalize_spack2_portfolio_params,
    )


__all__ = [
    "ALL_SATELLITE_CAPS",
    "FROZEN_UNIT_SPECS",
    "SATELLITE_CAPS",
    "SPACK2_PORTFOLIO_CATALOG",
    "TA2_3M_UNIT_ID",
    "UNIT_SPECS_ALL",
    "build_spack2_portfolio_policy",
    "clear_spack2_portfolio_caches",
    "compute_spack2_portfolio_weights",
    "declared_symbols_for_units",
    "get_finalist_portfolio_params",
    "normalize_spack2_portfolio_params",
    "register",
    "spack2_portfolio_cache_info",
]
