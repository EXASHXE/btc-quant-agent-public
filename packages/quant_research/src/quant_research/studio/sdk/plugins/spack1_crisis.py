"""S-PACK-1 Track B crisis-alpha plugin (self-registering).

Implements ``SPACK1-B2-R2N101-MFE``: crypto-native ETH/SOL downside semivariance
panic short upgraded with unified ``studio.sdk.exits`` ``MfeRatchetStop``
(1.5v arm / 0.9v lock trail over 2.2v base trail + 72h ``TimeStopExit``), plus
explicit paired ablation switches for spot+perp flow resonance, premium veto,
``LET_RUN`` comparison, and crisis-resolution exits.
"""

from __future__ import annotations

import copy
import json
import math
import threading
from collections import OrderedDict
from typing import Any

import numpy as np
import pandas as pd

from ..causal_panel import EPS, AbcWeightPolicy, CausalMatrixPanel
from ..primitives import rolling_mean, rolling_min, rolling_std, rolling_sum, shift
from ..registry import StrategyRegistry
from ..swarm_common import (
    SwarmCausalPanel,
    _build_swarm_causal_panel_cached,
    _copy_causal_panel,
    compute_n1_05_prem_pass,
)
from ._common import (
    finite_float as _finite_float,
)
from ._common import (
    make_plugin_policy_adapter,
    register_plugin_catalog,
    validate_active_symbols,
    validate_declared_symbols,
)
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


_SPACK1_CRISIS_CACHE_MAXSIZE = 16
_SPACK1_CRISIS_CACHE_LOCK = threading.RLock()
_SPACK1_CRISIS_CACHE: OrderedDict[
    tuple[Any, ...], tuple[np.ndarray, dict[str, Any]]
] = OrderedDict()
_SPACK1_CRISIS_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def clear_spack1_crisis_weight_cache() -> None:
    """Clear bounded S-PACK-1 crisis weight cache and reset counters."""
    with _SPACK1_CRISIS_CACHE_LOCK:
        _SPACK1_CRISIS_CACHE.clear()
        _SPACK1_CRISIS_CACHE_STATS["hits"] = 0
        _SPACK1_CRISIS_CACHE_STATS["misses"] = 0


def spack1_crisis_weight_cache_info() -> dict[str, int]:
    """Return hit/miss/occupancy counters for S-PACK-1 crisis weight cache."""
    with _SPACK1_CRISIS_CACHE_LOCK:
        return {
            **_SPACK1_CRISIS_CACHE_STATS,
            "currsize": len(_SPACK1_CRISIS_CACHE),
            "maxsize": _SPACK1_CRISIS_CACHE_MAXSIZE,
        }


def _compute_crisis_vol_7d_safe(c: CausalMatrixPanel) -> np.ndarray:
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(rolling_std(r1, 168, 48) * math.sqrt(24.0), 0.005, None)
    return np.where(np.isfinite(vol_7d), vol_7d, 0.03)


def _compute_spack1_crisis_weights_cached(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    panel_fp: str | None = None,
    sp: SwarmCausalPanel | None = None,
    need_vol: bool = True,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray | None, dict[str, Any]]:
    """Return read-only cached (c, w, vol_7d, opts) keyed by panel content digest and params."""
    opts = normalize_spack1_crisis_params(strategy_name, params)
    if sp is None or panel_fp is None:
        panel_fp, sp = _build_swarm_causal_panel_cached(panel_1h, panel_fp=panel_fp)
    c = sp.base
    missing = [s for s in _ETH_SOL if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"{strategy_name} requested symbol(s) absent from panel: {missing}")

    cache_key = (
        strategy_name,
        panel_fp,
        json.dumps(opts, sort_keys=True, separators=(",", ":")),
    )
    with _SPACK1_CRISIS_CACHE_LOCK:
        cached = _SPACK1_CRISIS_CACHE.get(cache_key)
        if cached is not None:
            _SPACK1_CRISIS_CACHE.move_to_end(cache_key)
            _SPACK1_CRISIS_CACHE_STATS["hits"] += 1
            w_c, opts_c = cached
            vol_hit = _compute_crisis_vol_7d_safe(c) if need_vol else None
            return c, w_c, vol_hit, opts_c

    t_len, n_sym = c.close.shape
    vol_7d_safe = _compute_crisis_vol_7d_safe(c)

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
    w.flags.writeable = False
    opts_copy = copy.deepcopy(opts)
    with _SPACK1_CRISIS_CACHE_LOCK:
        _SPACK1_CRISIS_CACHE_STATS["misses"] += 1
        _SPACK1_CRISIS_CACHE[cache_key] = (w, opts_copy)
        _SPACK1_CRISIS_CACHE.move_to_end(cache_key)
        while len(_SPACK1_CRISIS_CACHE) > _SPACK1_CRISIS_CACHE_MAXSIZE:
            _SPACK1_CRISIS_CACHE.popitem(last=False)
    return c, w, (vol_7d_safe if need_vol else None), opts_copy


def compute_spack1_crisis_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute strictly causal panel, weight matrix, daily vol, and metadata for Track B plugin."""
    c, w, vol_7d_safe, opts = _compute_spack1_crisis_weights_cached(
        strategy_name, panel_1h, params, need_vol=True
    )
    assert vol_7d_safe is not None
    return (
        _copy_causal_panel(c),
        w.copy(),
        vol_7d_safe.copy(),
        {"strategy": strategy_name, "params": copy.deepcopy(opts)},
    )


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
    validate_declared_symbols(strategy_name, _ETH_SOL, symbols)
    c, weights, vol_7d, _ = _compute_spack1_crisis_weights_cached(
        strategy_name, panel_1h, params, need_vol=True
    )
    assert vol_7d is not None
    validate_active_symbols(strategy_name, c, weights, symbols)
    return AbcWeightPolicy(
        policy_id=strategy_name,
        causal_panel=c,
        target_weights=weights,
        daily_vol=vol_7d,
        terminal_buffer_hours=4,
        is_portfolio=False,
        start_ms=start_ms,
    )


_policy_adapter = make_plugin_policy_adapter(build_spack1_crisis_policy)


def register(registry: StrategyRegistry) -> None:
    """Self-register S-PACK-1 Track B crisis alpha plugin into StrategyRegistry."""
    register_plugin_catalog(
        registry,
        catalog=SPACK1_CRISIS_CATALOG,
        builder=_policy_adapter,
        family="spack1_crisis",
        normalize_params=normalize_spack1_crisis_params,
    )


__all__ = [
    "SPACK1_CRISIS_CATALOG",
    "_compute_spack1_crisis_weights_cached",
    "build_spack1_crisis_policy",
    "clear_spack1_crisis_weight_cache",
    "compute_spack1_crisis_weights",
    "normalize_spack1_crisis_params",
    "register",
    "spack1_crisis_weight_cache_info",
]
