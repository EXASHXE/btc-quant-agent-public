"""S-PACK-1 Track B crisis-alpha plugin (self-registering).

Implements ``SPACK1-B2-R2N101-MFE``: crypto-native ETH/SOL downside semivariance
panic short upgraded with unified ``studio.sdk.exits`` ``MfeRatchetStop``
(1.5v arm / 0.9v lock trail over 2.2v base trail + 72h ``TimeStopExit``), plus
explicit paired ablation switches for spot+perp flow resonance, premium veto,
``LET_RUN`` comparison, and crisis-resolution exits.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from ...data.exogenous import HOUR_MS
from ..batch1_abc import EPS, AbcWeightPolicy, CausalMatrixPanel
from ..primitives import rolling_mean, rolling_min, rolling_std, rolling_sum, shift
from ..reference import make_terminal_safety_decide
from ..registry import StrategyRegistration, StrategyRegistry
from ..swarm_r1 import build_swarm_causal_panel, compute_n1_05_prem_pass
from .spack1_microstructure import simulate_plugin_directional

SPACK1_CRISIS_CATALOG: tuple[str, ...] = ("SPACK1-B2-R2N101-MFE",)

_ETH_SOL: tuple[str, ...] = ("ETHUSDT", "SOLUSDT")

_DEFAULTS: dict[str, Any] = {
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
    "cr_rsj_thresh": 0.15,
    "cr_flow_thresh": 0.015,
    "cr_min_hold_hours": 6,
    "max_leg_lev": 0.50,
}

_NON_NEGATIVE: frozenset[str] = frozenset(
    {"rsj_min", "dn_rat_min", "cr_rsj_thresh", "cr_flow_thresh"}
)
_POSITIVE: frozenset[str] = frozenset(
    {"trail_vol_mult", "mfe_arm_vol", "lock_trail_vol", "max_leg_lev"}
)


def _finite_float(key: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number, got {value!r}")
    return float(value)


def normalize_spack1_crisis_params(
    strategy_name: str,
    params: dict[str, Any] | None = None,
    *,
    for_ledger: bool = False,
) -> dict[str, Any]:
    """Fail-closed parameter validator and canonicalizer for S-PACK-1 Track B plugin."""
    _ = for_ledger
    if not isinstance(strategy_name, str) or strategy_name not in SPACK1_CRISIS_CATALOG:
        raise ValueError(f"Unknown S-PACK-1 crisis strategy: {strategy_name!r}")
    if params is None:
        params = {}
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{strategy_name} params must be a dict with string keys")
    unknown = params.keys() - _DEFAULTS.keys()
    if unknown:
        raise ValueError(f"Unknown {strategy_name} params: {sorted(unknown)}")
    opts = _DEFAULTS | params

    for key, default in _DEFAULTS.items():
        value = opts[key]
        if type(default) is bool:
            if type(value) is not bool:
                raise ValueError(f"Invalid {strategy_name} bool {key}: {value!r}")
        elif type(default) is int:
            if type(value) is not int or value <= 0:
                raise ValueError(f"Invalid {strategy_name} positive int {key}: {value!r}")
        elif type(default) is str:
            if not isinstance(value, str):
                raise ValueError(f"Invalid {strategy_name} string {key}: {value!r}")
            opts[key] = value.lower()
        elif type(default) is float:
            fval = _finite_float(key, value)
            if key in _NON_NEGATIVE and fval < 0.0:
                raise ValueError(f"{key} must be non-negative (got {fval})")
            if key in _POSITIVE and fval <= 0.0:
                raise ValueError(f"{key} must be positive (got {fval})")
            opts[key] = fval

    if opts["exit_mode"] not in ("mfe_ratchet", "let_run", "crisis_res", "mfe_plus_cr"):
        raise ValueError(f"Invalid exit_mode: {opts['exit_mode']!r}")
    if opts["flow_mode"] not in ("none", "spot_perp", "perp_only"):
        raise ValueError(f"Invalid flow_mode: {opts['flow_mode']!r}")
    if opts["lock_trail_vol"] > opts["trail_vol_mult"]:
        raise ValueError(
            f"lock_trail_vol ({opts['lock_trail_vol']}) must be <= trail_vol_mult ({opts['trail_vol_mult']})"
        )
    return opts


def compute_spack1_crisis_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute strictly causal panel, weight matrix, daily vol, and metadata for Track B plugin."""
    opts = normalize_spack1_crisis_params(strategy_name, params)
    sp = build_swarm_causal_panel(panel_1h)
    c = sp.base
    missing = [s for s in _ETH_SOL if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"{strategy_name} requested symbol(s) absent from panel: {missing}")

    t_len, n_sym = c.close.shape
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    lo_prev_72 = shift(rolling_min(c.low, 72, 72), 1)
    up_24 = rolling_sum(sp.up_rv_5m, 24, 12)
    dn_24 = rolling_sum(sp.dn_rv_5m, 24, 12)
    rsj_24h = (up_24 - dn_24) / (up_24 + dn_24 + EPS)
    rv_base = rolling_mean(c.rv_5m, 168, 72)
    dn_rat_24h = rolling_mean(sp.dn_rv_5m, 24, 12) / (rv_base + EPS)

    qvol_24h = rolling_mean(c.quote_volume, 24, 12)
    liq_ok = (
        np.isfinite(qvol_24h)
        & (qvol_24h >= 5_000_000.0)
        & np.isfinite(c.quote_volume)
        & (c.quote_volume >= 2_000_000.0)
    )
    entry_trad = c.tradable & liq_ok

    short_trig = (
        entry_trad
        & np.isfinite(lo_prev_72)
        & (c.close < lo_prev_72)
        & np.isfinite(rsj_24h)
        & (rsj_24h <= -opts["rsj_min"])
        & np.isfinite(dn_rat_24h)
        & (dn_rat_24h >= opts["dn_rat_min"])
    )
    if opts["use_prem_veto"]:
        short_trig = short_trig & compute_n1_05_prem_pass(
            c, prem_floor_bps=opts["prem_floor_bps"]
        )

    p_imb_12 = rolling_mean(
        (c.taker_buy_vol - c.taker_sell_vol) / np.maximum(c.taker_buy_vol + c.taker_sell_vol, EPS),
        12,
        12,
    )
    if opts["flow_mode"] == "spot_perp":
        s_imb_12 = rolling_mean(
            (sp.spot_taker_buy_vol - sp.spot_taker_sell_vol)
            / np.maximum(sp.spot_taker_buy_vol + sp.spot_taker_sell_vol, EPS),
            12,
            12,
        )
        spot_12_ok = rolling_sum(sp.spot_ready.astype("float64"), 12, 12) == 12.0
        short_trig = (
            short_trig
            & spot_12_ok
            & np.isfinite(p_imb_12)
            & (p_imb_12 < 0.0)
            & np.isfinite(s_imb_12)
            & (s_imb_12 < 0.0)
        )
    elif opts["flow_mode"] == "perp_only":
        short_trig = short_trig & np.isfinite(p_imb_12) & (p_imb_12 < 0.0)

    exit_mode = opts["exit_mode"]
    mfe_arm = opts["mfe_arm_vol"] if exit_mode in ("mfe_ratchet", "mfe_plus_cr") else None
    lock_tr = opts["lock_trail_vol"] if exit_mode in ("mfe_ratchet", "mfe_plus_cr") else None

    cr_short_exit = None
    if exit_mode in ("crisis_res", "mfe_plus_cr"):
        up_12 = rolling_sum(sp.up_rv_5m, 12, 12)
        dn_12 = rolling_sum(sp.dn_rv_5m, 12, 12)
        rv_12 = rolling_sum(c.rv_5m, 12, 12)
        rsj_12 = (up_12 - dn_12) / (rv_12 + EPS)
        cr_short_exit = (
            np.isfinite(rsj_12)
            & (rsj_12 >= opts["cr_rsj_thresh"])
            & np.isfinite(p_imb_12)
            & (p_imb_12 >= opts["cr_flow_thresh"])
        )

    long_mat = np.zeros((t_len, n_sym), dtype=bool)
    w = simulate_plugin_directional(
        c,
        vol_7d_safe,
        long_mat,
        short_trig,
        _ETH_SOL,
        hold_hours=opts["hold_hours"],
        target_port_vol=0.030,  # 0.015 per symbol across 2 symbols
        max_leg_lev=opts["max_leg_lev"],
        min_leg_lev=0.0,
        mfe_arm_vol=mfe_arm,
        lock_trail_vol=lock_tr,
        base_trail_vol=opts["trail_vol_mult"],
        extra_short_exit=cr_short_exit,
        min_extra_exit_bars=opts["cr_min_hold_hours"],
        flatten_first=False,
        allow_same_bar_reentry=False,
        start_idx=168,
    )
    w = np.nan_to_num(w.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    return c, w, vol_7d_safe, {"strategy": strategy_name, "params": opts}


def build_spack1_crisis_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    symbols: tuple[str, ...] | list[str] | None = None,
) -> AbcWeightPolicy:
    """Build runnable V2 AbcWeightPolicy for S-PACK-1 Track B crisis alpha plugin."""
    normalize_spack1_crisis_params(strategy_name, params)
    if symbols is not None:
        declared_outside = sorted(set(_ETH_SOL).difference(symbols))
        if declared_outside:
            raise ValueError(
                f"{strategy_name} declared target(s) outside execution universe: {declared_outside}"
            )
    c, weights, vol_7d, _ = compute_spack1_crisis_weights(strategy_name, panel_1h, params)
    if symbols is not None:
        active = {c.symbols[j] for j in np.flatnonzero(np.any(weights != 0, axis=0))}
        outside = active.difference(symbols)
        if outside:
            raise ValueError(f"{strategy_name} targets outside execution universe: {sorted(outside)}")
    return AbcWeightPolicy(
        policy_id=strategy_name,
        causal_panel=c,
        target_weights=weights,
        daily_vol=vol_7d,
        terminal_buffer_hours=4,
        is_portfolio=False,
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
    _ = capital
    policy = build_spack1_crisis_policy(name, panel, params, start_ms=window[0], symbols=symbols)
    return {
        "decide": policy.decide,
        "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
        "decision_timestamps_ms": policy.decision_timestamps(*window),
    }


def register(registry: StrategyRegistry) -> None:
    """Self-register S-PACK-1 Track B crisis alpha plugin into StrategyRegistry."""
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=_policy_adapter,
            family="spack1_crisis",
            needs_24_context=False,
            extended_panel=True,
            swarm_panel=True,
            pass_raw_params=True,
            normalize_params=normalize_spack1_crisis_params,
        )
        for name in SPACK1_CRISIS_CATALOG
    )


__all__ = [
    "SPACK1_CRISIS_CATALOG",
    "build_spack1_crisis_policy",
    "compute_spack1_crisis_weights",
    "normalize_spack1_crisis_params",
    "register",
]
