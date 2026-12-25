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

import math
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from ...data import MAJORS_3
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

_ETH_SOL: tuple[str, ...] = ("ETHUSDT", "SOLUSDT")

def _freeze_mapping(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return MappingProxyType({k: _freeze_mapping(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(_freeze_mapping(v) for v in obj)
    return obj


# Immutable frozen 5-unit pool from PKG-STUDIO-SPACK1-20261224 (one-way freeze).
FROZEN_UNIT_SPECS: Mapping[str, Mapping[str, Any]] = _freeze_mapping({
    "PK_B1_SYSA1_N301": {
        "bucket": "B1",
        "strategy": "SWARM_R1_SYS_A1_N3_01",
        "symbols": MAJORS_3,
        "uses_exogenous": True,
        "cap": None,
        "params": {
            "macro_lookback_days": 21,
            "riskoff_long_scale": 0.25,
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
            "prem_floor_bps": -5.0,
            "short_exit_ratio": 0.65,
            "macro_lookback_days": 21,
            "riskoff_long_scale": 0.25,
            "use_etf": True,
            "qqq_only": False,
            "constant_long_scale": None,
        },
    },
    "SP1_B2_R2N101_MFE": {
        "bucket": "B2",
        "strategy": "SPACK1-B2-R2N101-MFE",
        "symbols": _ETH_SOL,
        "uses_exogenous": False,
        "cap": 0.30,
        "params": {
            "rsj_min": 0.25,
            "dn_rat_min": 0.75,
            "hold_hours": 72,
            "trail_vol_mult": 2.2,
            "mfe_arm_vol": 1.5,
            "lock_trail_vol": 0.9,
            "exit_mode": "mfe_ratchet",
            "flow_mode": "none",
            "use_prem_veto": True,
            "prem_floor_bps": -5.0,
            "max_leg_lev": 0.50,
        },
    },
    "SP1_B3_R2N202_ES_LIQ": {
        "bucket": "B3a",
        "strategy": "SPACK1-B3-N202-LIQ",
        "symbols": _ETH_SOL,
        "uses_exogenous": False,
        "cap": 0.25,
        "params": {
            "amihud_rel_max": 0.70,
            "qflow_shock_min": 0.85,
            "hold_hours": 48,
            "use_liq_floor": True,
            "liq_168_min": 10_000_000.0,
            "liq_24_min": 8_000_000.0,
            "liq_1h_min": 5_000_000.0,
            "use_prem_veto": False,
            "prem_floor_bps": -5.0,
            "max_leg_lev": 0.45,
            "min_leg_lev": 0.25,
            "symbols_subset": ["ETHUSDT", "SOLUSDT"],
        },
    },
    "SP1_B3_R2N201_ES_REG": {
        "bucket": "B3b",
        "strategy": "SPACK1-B3-N201-REG",
        "symbols": _ETH_SOL,
        "uses_exogenous": False,
        "cap": 0.30,
        "params": {
            "rv_rel_min": 1.40,
            "rv_burst_max": 3.50,
            "p_imb_min": 0.035,
            "hold_hours": 42,
            "require_trending_regime": True,
            "use_liq_floor": True,
            "liq_168_min": 10_000_000.0,
            "liq_24_min": 8_000_000.0,
            "liq_1h_min": 5_000_000.0,
            "use_prem_veto": False,
            "max_leg_lev": 0.45,
            "min_leg_lev": 0.25,
            "symbols_subset": ["ETHUSDT", "SOLUSDT"],
        },
    },
})

SATELLITE_CAPS: Mapping[str, float] = MappingProxyType({
    uid: float(spec["cap"])
    for uid, spec in FROZEN_UNIT_SPECS.items()
    if spec["cap"] is not None
})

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
        cap = SATELLITE_CAPS.get(uid)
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
        or any(not isinstance(u, str) or u not in FROZEN_UNIT_SPECS for u in raw_units)
        or len(set(raw_units)) != len(raw_units)
    ):
        raise ValueError(
            f"units must be a non-empty list of distinct frozen S-PACK-1 unit IDs, got {raw_units!r}"
        )
    units = list(raw_units)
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
            and all(u in SATELLITE_CAPS for u in units)
            and sum(SATELLITE_CAPS[u] for u in units) + 1e-12 < opts["gross_scale"]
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
    """Return sorted tuple of symbols declared by the selected frozen units."""
    syms: set[str] = set()
    for uid in units:
        syms.update(FROZEN_UNIT_SPECS[uid]["symbols"])
    if btc_policy == "exclude":
        syms.discard("BTCUSDT")
    return tuple(sorted(syms))


def _compute_frozen_unit_weight(
    unit_id: str,
    panel_1h: pd.DataFrame,
    exog_kw: dict[str, Any],
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray]:
    spec = FROZEN_UNIT_SPECS[unit_id]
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
        cap = SATELLITE_CAPS.get(uid)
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
    """Enforce per-leg and gross leverage caps on emitted weights (lot/min_notional aware)."""
    row = np.clip(cand.astype("float64", copy=True), -max_leg, max_leg)
    quantized = (
        ref_cap is not None
        and ref_cap > 0.0
        and step_by_j is not None
        and minn_by_j is not None
        and px_row is not None
        and (step_round_aware or min_notional_aware)
    )

    def _quantize_down(val: float, j: int, prev_val: float) -> float:
        if not quantized or abs(val) <= 1e-12:
            return 0.0 if abs(val) <= 1e-12 else val
        px = float(px_row[j])  # type: ignore[index]
        if not math.isfinite(px) or px <= 0.0:
            return val
        lot = float(step_by_j[j]) * px  # type: ignore[index]
        min_n = float(minn_by_j[j])  # type: ignore[index]
        min_exec = max(min_n, lot) * buf
        notional = abs(val) * ref_cap  # type: ignore[operator]
        if step_round_aware and lot > 0.0:
            steps = math.floor((notional + 1e-12) / max(lot, EPS))
            q_notional = steps * lot
        else:
            steps = 1
            q_notional = notional
        fillable = (
            (not min_notional_aware or q_notional >= min_exec - 1e-12)
            and (not step_round_aware or (steps >= 1 and q_notional >= min_n * buf - 1e-12))
        )
        if not fillable:
            return 0.0
        q_w = math.copysign(q_notional / ref_cap, val)  # type: ignore[operator]
        if (
            abs(prev_val) > 1e-12
            and (prev_val * q_w) > 0.0
            and abs(q_w) > abs(prev_val)
            and abs(q_w - prev_val) * ref_cap < min_exec - 1e-12  # type: ignore[operator]
        ):
            return float(prev_val)
        return q_w

    # Fast path: bit-for-bit identical whenever caps are already satisfied.
    gross = float(np.sum(np.abs(row)))
    if gross <= max_gross + 1e-12:
        return row

    # Priority 1: Trim legs that increased abs exposure vs prev_held first (preserves reductions/exits).
    excess = gross - max_gross
    inc = np.maximum(0.0, np.abs(row) - np.abs(prev_held))
    inc_sum = float(np.sum(inc))
    if inc_sum > 1e-12:
        for j in range(len(row)):
            if inc[j] <= 1e-12:
                continue
            cut = min(float(inc[j]), excess * (float(inc[j]) / inc_sum))
            new_mag = max(0.0, abs(float(row[j])) - cut)
            new_val = math.copysign(new_mag, float(row[j])) if new_mag > 1e-12 else 0.0
            row[j] = _quantize_down(new_val, j, float(prev_held[j]))

    gross = float(np.sum(np.abs(row)))
    if gross <= max_gross + 1e-12:
        return row

    # Priority 2: Proportionally scale all remaining non-zero legs down to max_gross.
    scale = max_gross / max(gross, EPS)
    for j in range(len(row)):
        if abs(float(row[j])) <= 1e-12:
            continue
        row[j] = _quantize_down(float(row[j]) * scale, j, 0.0)

    # Final deterministic safety loop (guarantees sum(|row|) <= max_gross + 1e-12 even with coarse lots).
    while float(np.sum(np.abs(row))) > max_gross + 1e-12:
        j_max = int(np.argmax(np.abs(row)))
        if abs(float(row[j_max])) <= 1e-12:
            break
        if quantized and step_round_aware:
            px = float(px_row[j_max])  # type: ignore[index]
            lot = float(step_by_j[j_max]) * px  # type: ignore[index]
            if math.isfinite(px) and px > 0.0 and lot > 0.0:
                cur_steps = math.floor((abs(float(row[j_max])) * ref_cap + 1e-12) / max(lot, EPS))  # type: ignore[operator]
                next_steps = cur_steps - 1
                if next_steps <= 0 or (next_steps * lot < float(minn_by_j[j_max]) * buf - 1e-12):  # type: ignore[index]
                    row[j_max] = 0.0
                else:
                    row[j_max] = math.copysign((next_steps * lot) / ref_cap, float(row[j_max]))  # type: ignore[operator]
                continue
        rem = float(np.sum(np.abs(row))) - max_gross
        new_mag = max(0.0, abs(float(row[j_max])) - rem)
        row[j_max] = math.copysign(new_mag, float(row[j_max])) if new_mag > 1e-12 else 0.0
    return row


def _apply_execution_profile(
    c: CausalMatrixPanel,
    net_weights: np.ndarray,
    profile: dict[str, Any],
    *,
    capital_usdt: float | None = None,
) -> np.ndarray:
    """Apply declarative post-netting execution profile (caps, deadband, filter-aware latch)."""
    w = np.nan_to_num(net_weights.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0).copy()

    # 1. Explicit BTC micro-tier exclusion policy if declared
    btc_policy = profile["btc_policy"]
    if btc_policy == "exclude" and "BTCUSDT" in c.sym_to_idx:
        w[:, c.sym_to_idx["BTCUSDT"]] = 0.0

    # 2. Per-leg and portfolio gross leverage caps (fail-safe <= 2.0x)
    max_leg = float(profile["max_leg_leverage"])
    w = np.clip(w, -max_leg, max_leg)
    max_gross = float(profile["max_gross_leverage"])
    gross = np.sum(np.abs(w), axis=1, keepdims=True)
    scale = np.where(gross > max_gross, max_gross / np.maximum(gross, EPS), 1.0)
    w = w * scale

    # 3. Post-netting rebalance deadband latch with per-bar gross/leg invariant enforcement
    abs_tol = float(profile["deadband_abs"])
    rel_tol = float(profile["deadband_rel"])
    t_len, n_sym = w.shape
    if abs_tol > 0.0 or rel_tol > 0.0:
        w_db = np.zeros_like(w, dtype="float64")
        held_db = np.zeros(n_sym, dtype="float64")
        for t in range(t_len):
            row = w[t]
            cand_db = held_db.copy()
            for j in range(n_sym):
                tw = float(row[j])
                cw = float(held_db[j])
                if abs(tw) <= 1e-12:
                    cand_db[j] = 0.0
                elif (
                    abs(cw) <= 1e-12
                    or (cw * tw) < 0.0
                    or abs(tw - cw) > max(abs_tol, rel_tol * abs(cw))
                ):
                    cand_db[j] = tw
            capped_db = _enforce_row_leverage_caps(
                cand_db,
                held_db,
                max_leg=max_leg,
                max_gross=max_gross,
            )
            held_db[:] = capped_db
            w_db[t] = held_db
        w = w_db

    # 4. Causal min_notional & step-size aware quantization / delta latching
    ref_cap = (
        float(profile["reference_capital_usdt"])
        if profile["reference_capital_usdt"] is not None
        else (float(capital_usdt) if capital_usdt is not None else None)
    )
    if ref_cap is None or (not profile["min_notional_aware"] and not profile["step_round_aware"]):
        return w

    buf = float(profile["min_notional_buffer"])
    overrides = profile["filter_overrides"] or {}
    out = np.zeros_like(w, dtype="float64")
    held = np.zeros(n_sym, dtype="float64")

    step_by_j = np.zeros(n_sym, dtype="float64")
    minn_by_j = np.zeros(n_sym, dtype="float64")
    for j, sym in enumerate(c.symbols):
        if sym in overrides:
            step_by_j[j] = float(overrides[sym]["step_size"])
            minn_by_j[j] = float(overrides[sym]["min_notional"])
        else:
            step_s, _, _, _, minn_s = APPROX_FILTER_SPECS.get(
                sym, ("0.001", "0.01", "0.001", "1000", "100")
            )
            step_by_j[j] = float(step_s)
            minn_by_j[j] = float(minn_s)

    for t in range(t_len):
        prev_held = held.copy()
        cand = prev_held.copy()
        for j in range(n_sym):
            tw = float(w[t, j])
            cw = float(prev_held[j])
            px = float(c.close[t, j])
            if abs(tw) <= 1e-12:
                # Always allow full exit to flat (reduce-only bypasses min_notional)
                cand[j] = 0.0
                continue
            if not math.isfinite(px) or px <= 0.0:
                cand[j] = cw
                continue

            step = step_by_j[j]
            min_n = minn_by_j[j]
            lot_notional = step * px
            min_exec_notional = max(min_n, lot_notional) * buf

            target_notional = abs(tw) * ref_cap
            # Check if target itself is fillable under step_size & min_notional
            steps_target = (
                math.floor(target_notional / max(lot_notional, EPS))
                if profile["step_round_aware"]
                else 1
            )
            fillable_target = (
                (not profile["min_notional_aware"] or target_notional >= min_exec_notional)
                and (
                    not profile["step_round_aware"]
                    or (steps_target >= 1 and steps_target * lot_notional >= min_n * buf)
                )
            )

            if not fillable_target:
                # Suppress unfillable dust target cleanly on BOTH E and X (prevents skips & G->X drift)
                if abs(cw) <= 1e-12 or (cw * tw) < 0.0:
                    cand[j] = 0.0
                else:
                    # Keep existing position rather than emitting an unfillable tiny target
                    cand[j] = cw
                continue

            # Quantize target weight onto exact causal step grid if step_round_aware
            if profile["step_round_aware"] and lot_notional > 0.0:
                q_notional = steps_target * lot_notional
                tw_eff = math.copysign(q_notional / ref_cap, tw)
            else:
                tw_eff = tw

            if abs(cw) <= 1e-12 or (cw * tw_eff) < 0.0:
                cand[j] = tw_eff
            else:
                delta_notional = abs(tw_eff - cw) * ref_cap
                is_add = abs(tw_eff) > abs(cw)
                min_delta = min_exec_notional if is_add else max(lot_notional * buf, 1e-9)
                if delta_notional >= min_delta:
                    cand[j] = tw_eff
                # Else: hold current weight to avoid unfillable/rounded-to-zero micro-resize
        capped = _enforce_row_leverage_caps(
            cand,
            prev_held,
            max_leg=max_leg,
            max_gross=max_gross,
            step_by_j=step_by_j,
            minn_by_j=minn_by_j,
            px_row=c.close[t],
            ref_cap=ref_cap,
            buf=buf,
            step_round_aware=bool(profile["step_round_aware"]),
            min_notional_aware=bool(profile["min_notional_aware"]),
        )
        held[:] = capped
        out[t] = held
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
    "FROZEN_UNIT_SPECS",
    "SATELLITE_CAPS",
    "SPACK2_PORTFOLIO_CATALOG",
    "build_spack2_portfolio_policy",
    "compute_spack2_portfolio_weights",
    "declared_symbols_for_units",
    "normalize_spack2_portfolio_params",
    "register",
]
