"""Strictly causal directional simulators, ASV-TFE exit masks, and frozen B1 host weights."""

from __future__ import annotations

import json
import threading
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..data import MAJORS_3
from .causal_panel import EPS, AbcWeightPolicy, CausalMatrixPanel, compute_abc_features
from .primitives import rolling_sum
from .swarm_common import (
    SwarmCausalPanel,
    _a1r_triggers,
    _build_swarm_causal_panel_cached,
    _compute_abc_features_cached,
    _copy_causal_panel,
    _finite_number,
    _make_n3_01_scale,
    _sys_a1_triggers,
    _validate_param_keys,
    compute_n1_05_prem_pass,
    exogenous_input_fingerprint,
    resolve_n1_05_params,
)

# =============================================================================
# R1 Generalized Causal Simulator
# =============================================================================


def simulate_directional_with_hooks(
    c: CausalMatrixPanel,
    vol_7d: np.ndarray,
    long_trig: np.ndarray,
    short_trig: np.ndarray,
    symbols: tuple[str, ...],
    *,
    hold_hours: int = 168,
    short_hold_hours: int | None = None,
    target_port_vol: float = 0.030,
    max_leg_lev: float = 0.80,
    atr_trail_mult: float | None = None,
    short_trail_mult: float | None = None,
    flatten_first: bool = False,
    long_entry_scale: np.ndarray | None = None,
    start_idx: int = 168,
) -> np.ndarray:
    """Strictly causal stateful simulator supporting N3-01 entry scaling, N1-05 asymmetric
    short exit compression, and flatten-first flips.

    - Open position exits depend ONLY on c.tradable[t, s] (exit_tradable).
    - long_entry_scale (shape (T,) or (T, S)) scales NEW long entries ONLY (never exits/shorts).
    - If long_entry_scale == 0.0 on bar t, the new long entry is skipped.
    """
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    sym_idxs = [c.sym_to_idx[s] for s in symbols if s in c.sym_to_idx]
    per_sym_vol = target_port_vol / max(len(sym_idxs), 1)
    close = c.close

    h_long = int(hold_hours)
    h_short = int(short_hold_hours) if short_hold_hours is not None else h_long
    tr_long = atr_trail_mult
    tr_short = short_trail_mult if short_trail_mult is not None else atr_trail_mult

    has_scale = long_entry_scale is not None
    scale_2d = bool(has_scale and long_entry_scale.ndim == 2)
    scale_1d_mv = (
        memoryview(np.ascontiguousarray(long_entry_scale, dtype=np.float64))
        if (has_scale and not scale_2d)
        else None
    )

    for s in sym_idxs:
        trad_mv = memoryview(np.ascontiguousarray(c.tradable[:, s], dtype=np.bool_).view(np.uint8))
        close_mv = memoryview(np.ascontiguousarray(close[:, s], dtype=np.float64))
        vol_mv = memoryview(np.ascontiguousarray(vol_7d[:, s], dtype=np.float64))
        lt_mv = memoryview(np.ascontiguousarray(long_trig[:, s], dtype=np.bool_).view(np.uint8))
        st_mv = memoryview(np.ascontiguousarray(short_trig[:, s], dtype=np.bool_).view(np.uint8))
        sc_mv = (
            memoryview(np.ascontiguousarray(long_entry_scale[:, s], dtype=np.float64))
            if scale_2d
            else scale_1d_mv
        )
        w_col = np.zeros(t_len, dtype=np.float64)
        w_mv = memoryview(w_col)

        pos_dir = 0
        pos_w = 0.0
        rem = 0
        best_px = 0.0

        for t in range(start_idx, t_len):
            if not trad_mv[t]:
                w_mv[t] = pos_w
                if rem > 0:
                    rem -= 1
                continue

            px = close_mv[t]
            sig = 1 if lt_mv[t] else (-1 if st_mv[t] else 0)
            just_flattened_opposite = False

            # 1) Exit check first (depends strictly on exit_tradable = c.tradable)
            if pos_dir != 0:
                rem -= 1
                v_t = vol_mv[t]
                d_vol = max(0.005, v_t)
                if pos_dir == 1:
                    best_px = max(best_px, px)
                    dd = (best_px - px) / (max(EPS, best_px))
                    tr = tr_long
                else:
                    best_px = min(best_px, px)
                    dd = (px - best_px) / (max(EPS, best_px))
                    tr = tr_short

                exit_now = rem <= 0
                if tr is not None and dd >= tr * d_vol:
                    exit_now = True
                if flatten_first and sig == -pos_dir:
                    exit_now = True
                    just_flattened_opposite = True

                if exit_now:
                    pos_dir = 0
                    pos_w = 0.0
                    rem = 0

            # 2) Entry check (respecting flatten_first: never open opposite on same bar)
            if sig != 0 and not just_flattened_opposite and (pos_dir == 0 or pos_dir != sig):
                v_t = vol_mv[t]
                d_vol = max(0.005, v_t)
                raw_sz = per_sym_vol / d_vol
                base_sz = min(raw_sz, max_leg_lev)
                if sig == 1 and sc_mv is not None:
                    sc = float(sc_mv[t])
                    if sc <= 0.0:
                        w_mv[t] = pos_w
                        continue
                    base_sz *= sc
                pos_dir = sig
                pos_w = sig * base_sz
                rem = h_long if sig == 1 else h_short
                best_px = px

            w_mv[t] = pos_w
        weights[:, s] = w_col
    return weights


# =============================================================================
# R2 ASV-TFE Exit Masks & Directional Simulator (MFE Ratchet + ASV-TFE)
# =============================================================================


def compute_n2_04_asv_tfe_masks(
    sp: SwarmCausalPanel,
    *,
    rsj_flip_thresh: float = 0.20,
    flow_flip_thresh: float = 0.020,
) -> tuple[np.ndarray, np.ndarray]:
    """Revised SWARM-R1-N2-04 (ASV-TFE) causal microstructure adverse-flow exit masks.

    Honors Astra R1 rebuttal:
    - Uses synchronized complete 12h windows (min_periods=12).
    - Long exit strictly requires VALID negative spot taker imbalance
      (spot_12h_ok & isfinite(s_imb_12h) & s_imb_12h < 0.0) — missing spot NEVER
      relaxes the long exit condition.
    - Host exits remain 100% independent of ASV-TFE and spot_ready.
    """
    c = sp.base
    up_12 = rolling_sum(sp.up_rv_5m, 12, 12)
    dn_12 = rolling_sum(sp.dn_rv_5m, 12, 12)
    rv_12 = rolling_sum(c.rv_5m, 12, 12)
    rsj_12h = (up_12 - dn_12) / (rv_12 + EPS)

    p_num = rolling_sum(c.taker_buy_vol - c.taker_sell_vol, 12, 12)
    p_den = rolling_sum(c.taker_buy_vol + c.taker_sell_vol, 12, 12)
    p_imb_12h = p_num / (p_den + EPS)

    s_num = rolling_sum(sp.spot_taker_buy_vol - sp.spot_taker_sell_vol, 12, 12)
    s_den = rolling_sum(sp.spot_taker_buy_vol + sp.spot_taker_sell_vol, 12, 12)
    s_imb_12h = s_num / (s_den + EPS)
    spot_12h_ok = rolling_sum(sp.spot_ready.astype("float64"), 12, 12) == 12.0

    r_thr = float(rsj_flip_thresh)
    f_thr = float(flow_flip_thresh)

    long_exit = (
        np.isfinite(rsj_12h)
        & (rsj_12h <= -r_thr)
        & np.isfinite(p_imb_12h)
        & (p_imb_12h <= -f_thr)
        & spot_12h_ok
        & np.isfinite(s_imb_12h)
        & (s_imb_12h < 0.0)
    )
    short_exit = (
        np.isfinite(rsj_12h)
        & (rsj_12h >= r_thr)
        & np.isfinite(p_imb_12h)
        & (p_imb_12h >= f_thr)
    )
    return long_exit, short_exit


def simulate_r2_directional(
    c: CausalMatrixPanel,
    vol_7d: np.ndarray,
    long_trig: np.ndarray,
    short_trig: np.ndarray,
    symbols: tuple[str, ...],
    *,
    hold_hours: int = 168,
    short_hold_hours: int | None = None,
    target_port_vol: float = 0.030,
    max_leg_lev: float = 0.80,
    min_leg_lev: float = 0.0,
    atr_trail_mult: float | None = None,
    short_trail_mult: float | None = None,
    flatten_first: bool = False,
    allow_same_bar_reentry: bool = True,
    long_entry_scale: np.ndarray | None = None,
    mfe_arm_vol: float | None = None,
    lock_trail_vol: float | None = None,
    asv_long_exit: np.ndarray | None = None,
    asv_short_exit: np.ndarray | None = None,
    asv_min_hold_hours: int = 12,
    extra_long_exit: np.ndarray | None = None,
    start_idx: int = 168,
) -> np.ndarray:
    """Strictly causal directional simulator supporting N3-02 MFE ratchet and N2-04 ASV-TFE.

    - Open position exits depend strictly on exit_tradable = c.tradable[t, s].
    - Bit-for-bit identical to swarm_r1.simulate_directional_with_hooks when R2 hooks are None.
    - When N2-04 ASV-TFE triggers an early exit, same-bar re-entry is suppressed on that bar;
      subsequent bar re-entries remain governed by the host signal and pay full exact-5m fees.
    """
    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    if not symbols:
        raise ValueError("simulate_r2_directional requires at least one symbol")
    missing = [s for s in symbols if s not in c.sym_to_idx]
    if missing:
        raise ValueError(
            f"Requested symbol(s) absent from panel: {missing} (available: {c.symbols})"
        )
    sym_idxs = [c.sym_to_idx[s] for s in symbols]
    per_sym_vol = target_port_vol / len(sym_idxs)
    close = c.close

    h_long = int(hold_hours)
    h_short = int(short_hold_hours) if short_hold_hours is not None else h_long
    tr_long = atr_trail_mult
    tr_short = short_trail_mult if short_trail_mult is not None else atr_trail_mult
    use_mfe = mfe_arm_vol is not None and lock_trail_vol is not None

    for s in sym_idxs:
        pos_dir = 0
        pos_w = 0.0
        rem = 0
        bars_held = 0
        entry_px = 0.0
        best_px = 0.0
        mfe_armed = False

        for t in range(start_idx, t_len):
            if not c.tradable[t, s]:
                weights[t, s] = pos_w
                if pos_dir != 0:
                    if rem > 0:
                        rem -= 1
                    bars_held += 1
                continue

            px = close[t, s]
            sig = 1 if long_trig[t, s] else (-1 if short_trig[t, s] else 0)
            block_reentry = False

            # 1) Exit check first (strictly decoupled exit_tradable = c.tradable)
            if pos_dir != 0:
                rem -= 1
                bars_held += 1
                d_vol = max(float(vol_7d[t, s]), 0.005)
                if pos_dir == 1:
                    best_px = max(best_px, px)
                    mfe = (best_px - entry_px) / max(entry_px, EPS)
                    dd = (best_px - px) / max(best_px, EPS)
                    base_tr = tr_long
                else:
                    best_px = min(best_px, px)
                    mfe = (entry_px - best_px) / max(entry_px, EPS)
                    dd = (px - best_px) / max(best_px, EPS)
                    base_tr = tr_short

                if use_mfe and mfe >= float(mfe_arm_vol) * d_vol:
                    mfe_armed = True

                if use_mfe and mfe_armed:
                    eff_tr = (
                        min(float(base_tr), float(lock_trail_vol))
                        if base_tr is not None
                        else float(lock_trail_vol)
                    )
                else:
                    eff_tr = base_tr

                exit_now = rem <= 0
                if eff_tr is not None and dd >= float(eff_tr) * d_vol:
                    exit_now = True
                if extra_long_exit is not None and pos_dir == 1 and bool(extra_long_exit[t, s]):
                    exit_now = True

                asv_hit = False
                if bars_held >= int(asv_min_hold_hours) and (
                    (pos_dir == 1 and asv_long_exit is not None and bool(asv_long_exit[t, s]))
                    or (pos_dir == -1 and asv_short_exit is not None and bool(asv_short_exit[t, s]))
                ):
                    asv_hit = True
                if asv_hit:
                    exit_now = True

                if flatten_first and sig == -pos_dir:
                    exit_now = True
                    block_reentry = True

                if exit_now:
                    pos_dir = 0
                    pos_w = 0.0
                    rem = 0
                    bars_held = 0
                    entry_px = 0.0
                    best_px = 0.0
                    mfe_armed = False
                    if (not allow_same_bar_reentry) or asv_hit:
                        block_reentry = True

            # 2) Entry check
            if sig != 0 and not block_reentry and (pos_dir == 0 or pos_dir != sig):
                raw_sz = per_sym_vol / max(float(vol_7d[t, s]), 0.005)
                base_sz = min(max_leg_lev, max(min_leg_lev, raw_sz))
                if sig == 1 and long_entry_scale is not None:
                    sc = (
                        float(long_entry_scale[t, s])
                        if long_entry_scale.ndim == 2
                        else float(long_entry_scale[t])
                    )
                    if sc <= 0.0:
                        weights[t, s] = pos_w
                        continue
                    base_sz *= sc
                pos_dir = sig
                pos_w = sig * base_sz
                rem = h_long if sig == 1 else h_short
                bars_held = 0
                entry_px = px
                best_px = px
                mfe_armed = False

            weights[t, s] = pos_w
    return weights


# =============================================================================
# Frozen B1 Host Weight Helpers (SWARM_R1_SYS_A1_N3_01 & S25-03)
# =============================================================================

FROZEN_B1_HOST_CATALOG: tuple[str, ...] = ("SWARM_R1_SYS_A1_N3_01", "S25-03")

_B1_MACRO_DEFAULTS: dict[str, Any] = {
    "macro_lookback_days": 21,
    "qqq_only": False,
    "use_etf": True,
    "riskoff_long_scale": 0.25,
    "constant_long_scale": None,
}
_B1_PREM_DEFAULTS: dict[str, Any] = {
    "n1_05_mode": "FULL",
    "prem_floor_bps": -5.0,
    "short_exit_ratio": 0.65,
}
_B1_HOST_DEFAULTS: dict[str, dict[str, Any]] = {
    "SWARM_R1_SYS_A1_N3_01": dict(_B1_MACRO_DEFAULTS, neutral=False),
    "S25-03": _B1_MACRO_DEFAULTS | _B1_PREM_DEFAULTS,
}


def normalize_frozen_b1_host_params(
    strategy_name: str,
    params: dict[str, Any] | None = None,
    *,
    for_ledger: bool = False,
) -> dict[str, Any]:
    """Fail-closed parameter normalization for frozen B1 hosts (exact parity with swarm_r1)."""
    if not isinstance(strategy_name, str) or strategy_name not in _B1_HOST_DEFAULTS:
        raise ValueError(f"Unknown frozen B1 host strategy: {strategy_name!r}")
    if params is None:
        params = {}
    _validate_param_keys(strategy_name, params)
    defaults = _B1_HOST_DEFAULTS[strategy_name]
    unknown = params.keys() - defaults.keys() - {"exogenous_root", "exogenous_data"}
    if unknown:
        raise ValueError(f"Unknown {strategy_name} params: {unknown}")
    opts = defaults | params
    for key, default in defaults.items():
        value = opts[key]
        if type(default) is float or (default is None and value is not None):
            opts[key] = _finite_number(key, value)
        elif type(value) is not type(default) or (type(default) is int and value <= 0):
            raise ValueError(f"Invalid {strategy_name} parameter {key}: {value!r}")
    if "n1_05_mode" in opts:
        opts["n1_05_mode"] = opts["n1_05_mode"].upper()
        resolve_n1_05_params(
            168,
            None,
            mode=opts["n1_05_mode"],
            short_exit_ratio=opts["short_exit_ratio"],
        )
    if opts.get("neutral"):
        if opts["constant_long_scale"] not in (None, 1.0):
            raise ValueError("neutral=True conflicts with constant_long_scale")
        opts["constant_long_scale"] = 1.0
    if "neutral" in opts and opts["constant_long_scale"] == 1.0:
        opts["neutral"] = True
    if opts.get("exogenous_root") is not None:
        if not isinstance(opts["exogenous_root"], (str, Path)) or not str(opts["exogenous_root"]):
            raise ValueError("exogenous_root must be a path")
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


_B1_HOST_CACHE_MAXSIZE = 16
_B1_HOST_CACHE_LOCK = threading.RLock()
_B1_HOST_WEIGHT_CACHE: OrderedDict[tuple[Any, ...], np.ndarray] = OrderedDict()
_B1_HOST_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def clear_b1_host_weight_cache() -> None:
    """Clear the bounded frozen B1 host weight cache and reset hit/miss counters."""
    with _B1_HOST_CACHE_LOCK:
        _B1_HOST_WEIGHT_CACHE.clear()
        _B1_HOST_CACHE_STATS["hits"] = 0
        _B1_HOST_CACHE_STATS["misses"] = 0


def b1_host_weight_cache_info() -> dict[str, int]:
    """Return hit/miss/occupancy counters for the frozen B1 host weight cache."""
    with _B1_HOST_CACHE_LOCK:
        return {
            **_B1_HOST_CACHE_STATS,
            "currsize": len(_B1_HOST_WEIGHT_CACHE),
            "maxsize": _B1_HOST_CACHE_MAXSIZE,
        }


def compute_sys_a1_n3_01_weights(
    c: CausalMatrixPanel,
    opts: dict[str, Any],
    *,
    abc_features: Mapping[str, np.ndarray] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute frozen SWARM_R1_SYS_A1_N3_01 target weights and daily vol from normalized opts."""
    f = compute_abc_features(c) if abc_features is None else abc_features
    v = f["vol_7d"]
    l_a1, s_a1 = _sys_a1_triggers(c, f)
    l_scale = _make_n3_01_scale(c.decision_ms, opts)
    w = simulate_directional_with_hooks(
        c,
        v,
        l_a1,
        s_a1,
        MAJORS_3,
        hold_hours=168,
        target_port_vol=0.030,
        max_leg_lev=0.80,
        atr_trail_mult=None,
        long_entry_scale=l_scale,
    )
    return w, v


def compute_s25_03_weights(
    c: CausalMatrixPanel,
    opts: dict[str, Any],
    *,
    abc_features: Mapping[str, np.ndarray] | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute frozen S25-03 target weights and daily vol from normalized opts."""
    f = compute_abc_features(c) if abc_features is None else abc_features
    v = f["vol_7d"]
    l_a1, s_a1 = _a1r_triggers(c, f)
    l_scale = _make_n3_01_scale(c.decision_ms, opts)
    mode = opts["n1_05_mode"]
    use_veto, p_bps, s_hold, s_trail = resolve_n1_05_params(
        168,
        3.5,
        mode=mode,
        prem_floor_bps=opts["prem_floor_bps"],
        short_exit_ratio=opts["short_exit_ratio"],
    )
    if use_veto:
        s_a1 = s_a1 & compute_n1_05_prem_pass(c, prem_floor_bps=p_bps)
    w = simulate_directional_with_hooks(
        c,
        v,
        l_a1,
        s_a1,
        MAJORS_3,
        hold_hours=168,
        short_hold_hours=s_hold,
        target_port_vol=0.030,
        max_leg_lev=0.80,
        atr_trail_mult=3.5,
        short_trail_mult=s_trail,
        long_entry_scale=l_scale,
    )
    return w, v


def _compute_frozen_b1_host_weights_cached(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    panel_fp: str | None = None,
    sp: SwarmCausalPanel | None = None,
    exog_fp: str | None = None,
    need_vol: bool = True,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray | None]:
    """Return read-only cached (c, w, v) for frozen B1 hosts keyed by content fingerprints."""
    opts = normalize_frozen_b1_host_params(strategy_name, params)
    if sp is None or panel_fp is None:
        panel_fp, sp = _build_swarm_causal_panel_cached(panel_1h, panel_fp=panel_fp)
    c = sp.base

    scalar_opts = {
        k: v for k, v in opts.items() if k not in ("exogenous_root", "exogenous_data")
    }
    if opts.get("constant_long_scale") is not None:
        eff_exog_fp = ""
    elif exog_fp is not None:
        eff_exog_fp = exog_fp
    else:
        eff_exog_fp = exogenous_input_fingerprint(
            exogenous_root=opts.get("exogenous_root"),
            exogenous_data=opts.get("exogenous_data"),
        )
    cache_key = (
        strategy_name,
        panel_fp,
        json.dumps(scalar_opts, sort_keys=True, separators=(",", ":")),
        eff_exog_fp,
    )
    with _B1_HOST_CACHE_LOCK:
        cached_w = _B1_HOST_WEIGHT_CACHE.get(cache_key)
        if cached_w is not None:
            _B1_HOST_WEIGHT_CACHE.move_to_end(cache_key)
            _B1_HOST_CACHE_STATS["hits"] += 1
            v_hit = _compute_abc_features_cached(panel_fp, c)["vol_7d"] if need_vol else None
            return c, cached_w, v_hit

    f = _compute_abc_features_cached(panel_fp, c)
    if strategy_name == "SWARM_R1_SYS_A1_N3_01":
        w, v = compute_sys_a1_n3_01_weights(c, opts, abc_features=f)
    else:
        w, v = compute_s25_03_weights(c, opts, abc_features=f)
    w = np.nan_to_num(w.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    w.flags.writeable = False
    with _B1_HOST_CACHE_LOCK:
        _B1_HOST_CACHE_STATS["misses"] += 1
        _B1_HOST_WEIGHT_CACHE[cache_key] = w
        _B1_HOST_WEIGHT_CACHE.move_to_end(cache_key)
        while len(_B1_HOST_WEIGHT_CACHE) > _B1_HOST_CACHE_MAXSIZE:
            _B1_HOST_WEIGHT_CACHE.popitem(last=False)
    return c, w, (v if need_vol else None)


def compute_frozen_b1_host_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute strictly causal panel, weight matrix, daily vol, and meta for frozen B1 hosts."""
    c, w, v = _compute_frozen_b1_host_weights_cached(strategy_name, panel_1h, params, need_vol=True)
    assert v is not None
    return _copy_causal_panel(c), w.copy(), v.copy(), {"strategy": strategy_name}


def build_frozen_b1_host_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    symbols: tuple[str, ...] | list[str] | None = None,
) -> AbcWeightPolicy:
    """Build runnable V2 AbcWeightPolicy for frozen B1 hosts with upfront universe check."""
    if symbols is not None:
        declared_outside = sorted(set(MAJORS_3).difference(symbols))
        if declared_outside:
            raise ValueError(
                f"{strategy_name} declared target(s) outside execution universe: {declared_outside}"
            )
    c, w, v = _compute_frozen_b1_host_weights_cached(strategy_name, panel_1h, params, need_vol=True)
    assert v is not None
    return AbcWeightPolicy(
        policy_id=strategy_name,
        causal_panel=c,
        target_weights=w,
        daily_vol=v,
        terminal_buffer_hours=4,
        is_portfolio=False,
        start_ms=start_ms,
    )


__all__ = [
    "FROZEN_B1_HOST_CATALOG",
    "_compute_frozen_b1_host_weights_cached",
    "b1_host_weight_cache_info",
    "build_frozen_b1_host_policy",
    "clear_b1_host_weight_cache",
    "compute_frozen_b1_host_weights",
    "compute_n2_04_asv_tfe_masks",
    "compute_s25_03_weights",
    "compute_sys_a1_n3_01_weights",
    "normalize_frozen_b1_host_params",
    "simulate_directional_with_hooks",
    "simulate_r2_directional",
]
