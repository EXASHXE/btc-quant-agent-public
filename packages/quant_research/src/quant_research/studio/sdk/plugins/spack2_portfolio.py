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

import importlib.util
import math
import sys
from collections.abc import Mapping
from decimal import Decimal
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

from ...data.exogenous import HOUR_MS
from ..batch1_abc import (
    EPS,
    AbcWeightPolicy,
    CausalMatrixPanel,
    compute_abc_features,
)
from ..market_rules import APPROX_FILTER_SPECS
from ..primitives import rolling_mean, rolling_sum, shift
from ..reference import make_terminal_safety_decide
from ..registry import StrategyRegistration, StrategyRegistry
from ..swarm_r1 import build_swarm_causal_panel, compute_swarm_r1_weights
from .spack1_crisis import compute_spack1_crisis_weights
from .spack1_microstructure import compute_spack1_micro_weights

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


def _finite_float(key: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number, got {value!r}")
    return float(value)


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

    if opts.get("exogenous_root") is not None:
        if not isinstance(opts["exogenous_root"], (str, Path)) or not str(opts["exogenous_root"]):
            raise ValueError("exogenous_root must be a non-empty path")
        opts["exogenous_root"] = str(opts["exogenous_root"])
    data = opts.get("exogenous_data")
    if data is not None and (
        not isinstance(data, dict)
        or any(not isinstance(k, str) or not isinstance(v, pd.DataFrame) for k, v in data.items())
    ):
        raise ValueError("exogenous_data must map series names to DataFrames")
    if for_ledger:
        opts.pop("exogenous_data", None)
    return opts


def declared_symbols_for_units(units: list[str], btc_policy: str = "allow") -> tuple[str, ...]:
    """Return sorted tuple of symbols declared by the selected canonical units."""
    syms: set[str] = set()
    for uid in units:
        syms.update(UNIT_SPECS_ALL[uid]["symbols"])
    if btc_policy == "exclude":
        syms.discard("BTCUSDT")
    return tuple(sorted(syms))


def _compute_frozen_unit_weight(
    unit_id: str,
    panel_1h: pd.DataFrame,
    exog_kw: dict[str, Any],
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray]:
    spec = UNIT_SPECS_ALL[unit_id]
    strat = spec["strategy"]
    params = dict(spec["params"])
    if "symbols_subset" in params and isinstance(params["symbols_subset"], tuple):
        params["symbols_subset"] = list(params["symbols_subset"])
    if spec["uses_exogenous"]:
        params.update(exog_kw)
    if strat in ("SWARM_R1_SYS_A1_N3_01", "S25-03"):
        c, w, v, _ = compute_swarm_r1_weights(strat, panel_1h, params)
    elif strat == "SPACK1-B2-R2N101-MFE":
        c, w, v, _ = compute_spack1_crisis_weights(strat, panel_1h, params)
    elif strat in ("SPACK1-B3-N202-LIQ", "SPACK1-B3-N201-REG"):
        c, w, v, _ = compute_spack1_micro_weights(strat, panel_1h, params)
    else:
        raise ValueError(f"Unsupported frozen unit strategy: {strat!r}")
    return c, w, v


def _clamp_shares_to_caps(
    shares: np.ndarray,
    units: list[str],
    *,
    gross_scale: float,
    enforce_caps: bool,
) -> np.ndarray:
    """Iteratively clamp per-bar sleeve shares so both share <= cap and gross_scale*share <= cap."""
    if not enforce_caps:
        return shares
    _t_len, n_u = shares.shape
    max_shares = np.ones(n_u, dtype="float64")
    has_cap = False
    for k, uid in enumerate(units):
        cap = ALL_SATELLITE_CAPS.get(uid)
        if cap is not None:
            has_cap = True
            max_shares[k] = min(cap, cap / max(gross_scale, 1.0))
    if not has_cap:
        return shares

    out = shares.copy()
    for _ in range(n_u):
        over = out > (max_shares[None, :] + 1e-12)
        if not np.any(over):
            break
        excess = np.where(over, out - max_shares[None, :], 0.0).sum(axis=1, keepdims=True)
        out = np.minimum(out, max_shares[None, :])
        room = np.maximum(0.0, max_shares[None, :] - out)
        free = room > 1e-12
        # Prefer redistributing excess proportionally to current weight among sleeves with room
        avail = np.where(free, np.maximum(out, 1e-6), 0.0)
        avail_sum = avail.sum(axis=1, keepdims=True)
        add = np.where(avail_sum > 0.0, excess * (avail / np.maximum(avail_sum, EPS)), 0.0)
        out = out + add
    # Final safety clip (handles pathological case where total cap < 1.0)
    return np.minimum(out, max_shares[None, :])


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
    """Strictly causal 1-bar-lagged trailing realized-vol risk-budget allocator."""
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

    budgets = np.array([risk_budgets[u] for u in units], dtype="float64")
    raw_alloc = np.stack([budgets[k] / sleeve_vols[k] for k in range(len(units))], axis=1)
    shares = raw_alloc / np.maximum(raw_alloc.sum(axis=1, keepdims=True), EPS)
    shares = _clamp_shares_to_caps(
        shares, units, gross_scale=gross_scale, enforce_caps=enforce_caps
    )

    combined = np.zeros_like(sleeves[0], dtype="float64")
    for k, ws in enumerate(sleeves):
        combined += (gross_scale * shares[:, k : k + 1]) * ws
    return combined, shares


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
    out = np.zeros((t_len, n_sym), dtype="float64")

    max_leg_dec = Decimal(repr(float(profile["max_leg_leverage"])))
    max_gross_dec = Decimal(repr(float(profile["max_gross_leverage"])))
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

    held_db = [0.0] * n_sym
    held_exec = [0.0] * n_sym
    syms = tuple(c.symbols)
    for t in range(t_len):
        quantized, held_db, held_exec = apply_execution_profile_step(
            syms,
            w_in[t].tolist(),
            c.close[t].tolist(),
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
        for j, sym in enumerate(syms):
            out[t, j] = float(quantized[sym])
    return out


def compute_spack2_portfolio_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    capital_usdt: float | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute strictly causal netted target weights and diagnostics for SPACK2-PORTFOLIO."""
    opts = normalize_spack2_portfolio_params(strategy_name, params)
    exog_kw: dict[str, Any] = {}
    if "exogenous_root" in opts:
        exog_kw["exogenous_root"] = opts["exogenous_root"]
    if "exogenous_data" in opts:
        exog_kw["exogenous_data"] = opts["exogenous_data"]

    sp = build_swarm_causal_panel(panel_1h)
    c = sp.base
    req_syms = declared_symbols_for_units(opts["units"], btc_policy="allow")
    missing = [s for s in req_syms if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"{strategy_name} requested symbol(s) absent from panel: {missing}")

    f = compute_abc_features(c)
    vol_7d = f["vol_7d"]

    sleeve_mats: list[np.ndarray] = []
    for uid in opts["units"]:
        _, sw, _ = _compute_frozen_unit_weight(uid, panel_1h, exog_kw)
        sleeve_mats.append(sw)

    arch = opts["architecture"]
    eff_base = opts["base_architecture"] if arch == "regime_derisk" else arch
    gross_scale = float(opts["gross_scale"])
    meta: dict[str, Any] = {"strategy": strategy_name, "architecture": arch, "units": list(opts["units"])}

    if eff_base == "static_ew":
        w_each = gross_scale / len(opts["units"])
        raw_net = sum(w_each * sw for sw in sleeve_mats)
        meta["effective_weights"] = {u: w_each for u in opts["units"]}
    elif eff_base == "barbell":
        allocs = opts["allocations"]
        raw_net = sum((gross_scale * allocs[u]) * sw for u, sw in zip(opts["units"], sleeve_mats, strict=True))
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

    weights = _apply_execution_profile(
        c, raw_net, opts["execution_profile"], capital_usdt=capital_usdt
    )
    weights = np.nan_to_num(weights.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    return c, weights, vol_7d, meta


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
    if symbols is not None:
        declared_outside = sorted(set(declared).difference(symbols))
        if declared_outside:
            raise ValueError(
                f"{strategy_name} declared target(s) outside execution universe: {declared_outside}"
            )
    c, weights, vol_7d, _ = compute_spack2_portfolio_weights(
        strategy_name, panel_1h, params, capital_usdt=capital_usdt
    )
    if symbols is not None:
        active = {c.symbols[j] for j in np.flatnonzero(np.any(weights != 0, axis=0))}
        outside = active.difference(symbols)
        if outside:
            raise ValueError(
                f"{strategy_name} targets outside execution universe: {sorted(outside)}"
            )
    return AbcWeightPolicy(
        policy_id=strategy_name,
        causal_panel=c,
        target_weights=weights,
        daily_vol=vol_7d,
        terminal_buffer_hours=4,
        is_portfolio=True,
        start_ms=start_ms,
    )


def _policy_adapter(
    name: str,
    panel: Any,
    window: Any,
    capital: Any,
    params: Any,
    *,
    symbols: Any = None,
) -> dict[str, Any]:
    policy = build_spack2_portfolio_policy(
        name,
        panel,
        params,
        start_ms=window[0],
        symbols=symbols,
        capital_usdt=float(capital) if capital is not None else None,
    )
    return {
        "decide": policy.decide,
        "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
        "decision_timestamps_ms": policy.decision_timestamps(*window),
    }


def register(registry: StrategyRegistry) -> None:
    """Self-register SPACK2-PORTFOLIO plugin into StrategyRegistry."""
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=_policy_adapter,
            family="spack2_portfolio",
            needs_24_context=False,
            extended_panel=True,
            swarm_panel=True,
            pass_raw_params=True,
            normalize_params=normalize_spack2_portfolio_params,
        )
        for name in SPACK2_PORTFOLIO_CATALOG
    )


__all__ = [
    "ALL_SATELLITE_CAPS",
    "FROZEN_UNIT_SPECS",
    "SATELLITE_CAPS",
    "SPACK2_PORTFOLIO_CATALOG",
    "TA2_3M_UNIT_ID",
    "UNIT_SPECS_ALL",
    "build_spack2_portfolio_policy",
    "compute_spack2_portfolio_weights",
    "declared_symbols_for_units",
    "get_finalist_portfolio_params",
    "normalize_spack2_portfolio_params",
    "register",
]
