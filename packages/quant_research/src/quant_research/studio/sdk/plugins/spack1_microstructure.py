"""S-PACK-1 Track A microstructure plugins (self-registering).

Implements upgraded, strictly causal microstructure strategies using shared
``studio.sdk.primitives`` and unified ``studio.sdk.exits`` overlays without
modifying legacy ``swarm_r2.py`` baselines:

- ``SPACK1-B3-N202-LIQ``: Amihud impact compression x perp dollar flow shock
  with causal 168h/24h/1h liquidity floor eliminating Dec-2022 SOL 1% 5m
  capacity-limit cliffs across the full +/-20% core parameter neighborhood.
- ``SPACK1-B3-N201-REG``: Smooth non-bursty RV clustering x perp taker dominance
  with causal 14d/30d regime-chop separation (``a2_reg != 0``), causal liquidity
  floor, and unified ``sdk/exits.py`` exit clock / optional MFE ratchet overlays.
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

from ....step4.universe import DEV_24_SYMBOLS
from .. import exits
from ..causal_panel import EPS, AbcWeightPolicy, CausalMatrixPanel
from ..primitives import (
    rolling_max,
    rolling_mean,
    rolling_median,
    rolling_std,
    rolling_sum,
    shift,
)
from ..registry import StrategyRegistry
from ..swarm_common import (
    SwarmCausalPanel,
    _build_swarm_causal_panel_cached,
    _compute_abc_features_cached,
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

SPACK1_MICRO_CATALOG: tuple[str, ...] = (
    "SPACK1-B3-N202-LIQ",
    "SPACK1-B3-N201-REG",
)

_ETH_SOL: tuple[str, ...] = ("ETHUSDT", "SOLUSDT")

_DEFAULTS: dict[str, dict[str, Any]] = {
    "SPACK1-B3-N202-LIQ": {
        "amihud_rel_max": 0.70,
        "qflow_shock_min": 0.85,
        "hold_hours": 48,
        "liq_168_min": 10_000_000.0,
        "liq_24_min": 8_000_000.0,
        "liq_1h_min": 5_000_000.0,
        "use_liq_floor": True,
        "use_prem_veto": False,
        "prem_floor_bps": -5.0,
        "mfe_arm_vol": None,
        "lock_trail_vol": None,
        "max_leg_lev": 0.45,
        "min_leg_lev": 0.25,
        "symbols_subset": _ETH_SOL,
    },
    "SPACK1-B3-N201-REG": {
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
        "prem_floor_bps": -5.0,
        "mfe_arm_vol": None,
        "lock_trail_vol": None,
        "flow_rev_thresh": None,
        "max_leg_lev": 0.45,
        "min_leg_lev": 0.25,
        "symbols_subset": _ETH_SOL,
    },
}

_NON_NEGATIVE: frozenset[str] = frozenset(
    {
        "liq_168_min",
        "liq_24_min",
        "liq_1h_min",
        "min_leg_lev",
        "rv_rel_min",
        "rv_burst_max",
        "p_imb_min",
        "amihud_rel_max",
        "qflow_shock_min",
        "flow_rev_thresh",
    }
)
_POSITIVE: frozenset[str] = frozenset({"max_leg_lev", "mfe_arm_vol", "lock_trail_vol"})


def normalize_spack1_micro_params(
    strategy_name: str,
    params: dict[str, Any] | None = None,
    *,
    for_ledger: bool = False,
) -> dict[str, Any]:
    """Fail-closed parameter validator and canonicalizer for S-PACK-1 Track A plugins."""
    _ = for_ledger
    if not isinstance(strategy_name, str) or strategy_name not in SPACK1_MICRO_CATALOG:
        raise ValueError(f"Unknown S-PACK-1 microstructure strategy: {strategy_name!r}")
    if params is None:
        params = {}
    if not isinstance(params, dict) or any(not isinstance(k, str) for k in params):
        raise ValueError(f"{strategy_name} params must be a dict with string keys")
    defaults = _DEFAULTS[strategy_name]
    unknown = params.keys() - defaults.keys()
    if unknown:
        raise ValueError(f"Unknown {strategy_name} params: {sorted(unknown)}")
    opts = defaults | params
    for key, default in defaults.items():
        value = opts[key]
        if key == "symbols_subset":
            if (
                not isinstance(value, (list, tuple))
                or not value
                or any(s not in DEV_24_SYMBOLS for s in value)
                or len(set(value)) != len(value)
            ):
                raise ValueError("symbols_subset requires distinct DEV symbols")
            opts[key] = list(value)
        elif type(default) is bool:
            if type(value) is not bool:
                raise ValueError(f"Invalid {strategy_name} bool {key}: {value!r}")
        elif type(default) is int:
            if type(value) is not int or value <= 0:
                raise ValueError(f"Invalid {strategy_name} positive int {key}: {value!r}")
        elif type(default) is float or (default is None and value is not None):
            fval = _finite_float(key, value)
            if key in _NON_NEGATIVE and fval < 0.0:
                raise ValueError(f"{key} must be non-negative (got {fval})")
            if key in _POSITIVE and fval <= 0.0:
                raise ValueError(f"{key} must be positive (got {fval})")
            opts[key] = fval

    if (opts["mfe_arm_vol"] is None) != (opts["lock_trail_vol"] is None):
        raise ValueError("mfe_arm_vol and lock_trail_vol must either both be set or both be None")
    if opts["min_leg_lev"] > opts["max_leg_lev"]:
        raise ValueError("min_leg_lev cannot exceed max_leg_lev")
    return opts


def simulate_plugin_directional(
    c: CausalMatrixPanel,
    vol_7d: np.ndarray,
    long_trig: np.ndarray,
    short_trig: np.ndarray,
    symbols: tuple[str, ...],
    *,
    hold_hours: int,
    target_port_vol: float,
    max_leg_lev: float,
    min_leg_lev: float = 0.0,
    mfe_arm_vol: float | None = None,
    lock_trail_vol: float | None = None,
    base_trail_vol: float | None = None,
    extra_long_exit: np.ndarray | None = None,
    extra_short_exit: np.ndarray | None = None,
    long_rev: np.ndarray | None = None,
    short_rev: np.ndarray | None = None,
    min_extra_exit_bars: int = 12,
    flatten_first: bool = True,
    allow_same_bar_reentry: bool = False,
    start_idx: int = 168,
) -> np.ndarray:
    """Strictly causal directional loop using unified ``sdk/exits.py`` overlays and clocks.

    - Fail-closed ``ValueError`` if any requested symbol is absent from the panel (Astra P2.2).
    - Explicit ``BAR_COUNT`` + ``COUNT_AND_DEFER`` untradable-row handling (Astra P2.3).
    """
    if not symbols:
        raise ValueError("simulate_plugin_directional requires at least one symbol")
    missing = [s for s in symbols if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"Requested symbol(s) absent from panel: {missing}")

    t_len, n_sym = c.close.shape
    weights = np.zeros((t_len, n_sym), dtype="float64")
    sym_idxs = [c.sym_to_idx[s] for s in symbols]
    per_sym_vol = target_port_vol / len(sym_idxs)
    eff_long_rev = long_trig if long_rev is None else long_rev
    eff_short_rev = short_trig if short_rev is None else short_rev

    time_stop = exits.TimeStopExit(
        max_hold_bars=int(hold_hours),
        clock_mode=exits.ExitClockMode.BAR_COUNT,
        untradable_policy=exits.UntradableRowPolicy.COUNT_AND_DEFER,
        block_same_bar_reentry=not allow_same_bar_reentry,
    )
    use_mfe = mfe_arm_vol is not None and lock_trail_vol is not None
    mfe_arm_f = float(mfe_arm_vol) if use_mfe else 0.0
    lock_tr_f = float(lock_trail_vol) if use_mfe else 0.0
    base_tr_f = float(base_trail_vol) if base_trail_vol is not None else None
    if use_mfe:
        # Construct rule upfront to preserve any validation invariants.
        exits.MfeRatchetStop(
            mfe_arm_vol=mfe_arm_f,
            lock_trail_vol=lock_tr_f,
            base_trail_vol=base_tr_f,
            block_same_bar_reentry=not allow_same_bar_reentry,
        )
        eff_armed_tr = min(base_tr_f, lock_tr_f) if base_tr_f is not None else lock_tr_f
    else:
        if base_tr_f is not None:
            exits.VolTrailStop(
                trail_vol=base_tr_f,
                block_same_bar_reentry=not allow_same_bar_reentry,
            )
        eff_armed_tr = None

    if len(c.decision_ms) > 1 and np.any(c.decision_ms[1:] < c.decision_ms[:-1]):
        raise ValueError("non-monotonic exit clock")

    hold_limit = int(time_stop.max_hold_bars or hold_hours)
    block_on_overlay_exit = not allow_same_bar_reentry
    min_extra_bars = int(min_extra_exit_bars)
    _isfinite = math.isfinite

    for s in sym_idxs:
        trad_mv = memoryview(np.ascontiguousarray(c.tradable[:, s], dtype=np.bool_).view(np.uint8))
        close_mv = memoryview(np.ascontiguousarray(c.close[:, s], dtype=np.float64))
        vol_mv = memoryview(np.ascontiguousarray(vol_7d[:, s], dtype=np.float64))
        lt_mv = memoryview(np.ascontiguousarray(long_trig[:, s], dtype=np.bool_).view(np.uint8))
        st_mv = memoryview(np.ascontiguousarray(short_trig[:, s], dtype=np.bool_).view(np.uint8))
        lr_mv = memoryview(np.ascontiguousarray(eff_long_rev[:, s], dtype=np.bool_).view(np.uint8))
        sr_mv = memoryview(np.ascontiguousarray(eff_short_rev[:, s], dtype=np.bool_).view(np.uint8))
        exl_mv = (
            memoryview(np.ascontiguousarray(extra_long_exit[:, s], dtype=np.bool_).view(np.uint8))
            if extra_long_exit is not None
            else None
        )
        exs_mv = (
            memoryview(np.ascontiguousarray(extra_short_exit[:, s], dtype=np.bool_).view(np.uint8))
            if extra_short_exit is not None
            else None
        )
        w_col = np.zeros(t_len, dtype=np.float64)
        w_mv = memoryview(w_col)

        pos_dir = 0
        pos_w = 0.0
        entry_px = 0.0
        best_px = 0.0
        mfe_armed = False
        bars_held = 0
        pending_exit = False

        for t in range(start_idx, t_len):
            trad = trad_mv[t]

            if pos_dir != 0:
                bars_held += 1

            if not trad:
                if pos_dir != 0 and bars_held >= hold_limit:
                    pending_exit = True
                w_mv[t] = pos_w
                continue

            px = close_mv[t]
            sig = 1 if lt_mv[t] else (-1 if st_mv[t] else 0)
            rev_sig = 1 if lr_mv[t] else (-1 if sr_mv[t] else 0)
            block_reentry = False

            if pos_dir != 0:
                if not (_isfinite(px) and px > 0.0):
                    raise ValueError(f"current_price must be finite and positive, got {px!r}")
                if pos_dir == 1:
                    best_px = max(best_px, px)
                else:
                    best_px = min(best_px, px)
                v_t = vol_mv[t]
                d_vol = max(0.005, v_t)

                exit_now = pending_exit or (bars_held >= hold_limit)
                if use_mfe:
                    if pos_dir == 1:
                        mfe = (best_px - entry_px) / (max(EPS, entry_px))
                    else:
                        mfe = (entry_px - best_px) / (max(EPS, entry_px))
                    mfe = max(mfe, 0.0)
                    if not mfe_armed and mfe >= mfe_arm_f * d_vol:
                        mfe_armed = True
                    eff_tr = eff_armed_tr if mfe_armed else base_tr_f
                    if eff_tr is not None:
                        if pos_dir == 1:
                            dd = (best_px - px) / (max(EPS, best_px))
                        else:
                            dd = (px - best_px) / (max(EPS, best_px))
                        if dd >= eff_tr * d_vol:
                            exit_now = True
                elif base_tr_f is not None:
                    if pos_dir == 1:
                        dd = (best_px - px) / (max(EPS, best_px))
                    else:
                        dd = (px - best_px) / (max(EPS, best_px))
                    if dd >= base_tr_f * d_vol:
                        exit_now = True

                pending_exit = False
                if exit_now and block_on_overlay_exit:
                    block_reentry = True

                if bars_held >= min_extra_bars:
                    if pos_dir == 1 and exl_mv is not None and exl_mv[t]:
                        exit_now = True
                        block_reentry = True
                    if pos_dir == -1 and exs_mv is not None and exs_mv[t]:
                        exit_now = True
                        block_reentry = True

                if flatten_first and rev_sig == -pos_dir:
                    exit_now = True
                    block_reentry = True

                if exit_now:
                    pos_dir = 0
                    pos_w = 0.0
                    entry_px = 0.0
                    best_px = 0.0
                    mfe_armed = False
                    bars_held = 0
                    pending_exit = False
                    if block_on_overlay_exit:
                        block_reentry = True

            if sig != 0 and not block_reentry and (pos_dir == 0 or pos_dir != sig):
                v_t = vol_mv[t]
                d_vol = max(0.005, v_t)
                raw_sz = per_sym_vol / d_vol
                base_sz = max(min_leg_lev, raw_sz)
                base_sz = min(base_sz, max_leg_lev)
                pos_dir = sig
                pos_w = sig * base_sz
                entry_px = px
                best_px = px
                mfe_armed = False
                bars_held = 0
                pending_exit = False

            w_mv[t] = pos_w
        weights[:, s] = w_col
    return weights


def _causal_liquidity_mask(
    c: CausalMatrixPanel,
    *,
    liq_168_min: float,
    liq_24_min: float,
    liq_1h_min: float,
) -> np.ndarray:
    qvol_pos = np.where(c.quote_volume > 0.0, c.quote_volume, np.nan)
    q168_med = rolling_median(qvol_pos, 168, 72)
    q24_med = rolling_median(qvol_pos, 24, 12)
    return (
        np.isfinite(q168_med)
        & (q168_med >= liq_168_min)
        & np.isfinite(q24_med)
        & (q24_med >= liq_24_min)
        & np.isfinite(qvol_pos)
        & (qvol_pos >= liq_1h_min)
    )


_SPACK1_MICRO_CACHE_MAXSIZE = 16
_SPACK1_MICRO_CACHE_LOCK = threading.RLock()
_SPACK1_MICRO_CACHE: OrderedDict[
    tuple[Any, ...], tuple[np.ndarray, dict[str, Any]]
] = OrderedDict()
_SPACK1_MICRO_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0}


def clear_spack1_micro_weight_cache() -> None:
    """Clear bounded S-PACK-1 microstructure weight cache and reset counters."""
    with _SPACK1_MICRO_CACHE_LOCK:
        _SPACK1_MICRO_CACHE.clear()
        _SPACK1_MICRO_CACHE_STATS["hits"] = 0
        _SPACK1_MICRO_CACHE_STATS["misses"] = 0


def spack1_micro_weight_cache_info() -> dict[str, int]:
    """Return hit/miss/occupancy counters for S-PACK-1 microstructure weight cache."""
    with _SPACK1_MICRO_CACHE_LOCK:
        return {
            **_SPACK1_MICRO_CACHE_STATS,
            "currsize": len(_SPACK1_MICRO_CACHE),
            "maxsize": _SPACK1_MICRO_CACHE_MAXSIZE,
        }


def _compute_micro_vol_7d(c: CausalMatrixPanel) -> tuple[np.ndarray, np.ndarray]:
    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    vol_7d = np.clip(rolling_std(r1, 168, 72) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)
    return vol_7d, vol_7d_safe


def _compute_spack1_micro_weights_cached(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    panel_fp: str | None = None,
    sp: SwarmCausalPanel | None = None,
    need_vol: bool = True,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray | None, dict[str, Any]]:
    """Return read-only cached (c, w, vol_7d, opts) keyed by panel content digest and params."""
    opts = normalize_spack1_micro_params(strategy_name, params)
    if sp is None or panel_fp is None:
        panel_fp, sp = _build_swarm_causal_panel_cached(panel_1h, panel_fp=panel_fp)
    c = sp.base
    syms = tuple(opts["symbols_subset"])
    missing = [s for s in syms if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"{strategy_name} requested symbol(s) absent from panel: {missing}")

    cache_key = (
        strategy_name,
        panel_fp,
        json.dumps(opts, sort_keys=True, separators=(",", ":")),
    )
    with _SPACK1_MICRO_CACHE_LOCK:
        cached = _SPACK1_MICRO_CACHE.get(cache_key)
        if cached is not None:
            _SPACK1_MICRO_CACHE.move_to_end(cache_key)
            _SPACK1_MICRO_CACHE_STATS["hits"] += 1
            w_c, opts_c = cached
            vol_hit = _compute_micro_vol_7d(c)[1] if need_vol else None
            return c, w_c, vol_hit, opts_c

    log_c = np.log(np.where(c.close > 0.0, c.close, np.nan))
    r1 = np.diff(log_c, axis=0, prepend=np.nan)
    ret_12h = log_c - shift(log_c, 12)
    vol_7d = np.clip(rolling_std(r1, 168, 72) * math.sqrt(24.0), 0.005, None)
    vol_7d_safe = np.where(np.isfinite(vol_7d), vol_7d, 0.03)

    liq_ok = (
        _causal_liquidity_mask(
            c,
            liq_168_min=opts["liq_168_min"],
            liq_24_min=opts["liq_24_min"],
            liq_1h_min=opts["liq_1h_min"],
        )
        if opts["use_liq_floor"]
        else np.ones(c.close.shape, dtype=bool)
    )

    if strategy_name == "SPACK1-B3-N202-LIQ":
        qvol_pos = np.where(c.quote_volume > 0.0, c.quote_volume, np.nan)
        amihud_1h = np.sqrt(np.maximum(c.rv_5m, 0.0)) / (qvol_pos + EPS)
        am_12 = rolling_mean(amihud_1h, 12, 12)
        am_168 = rolling_mean(amihud_1h, 168, 72)
        am_rel = am_12 / (am_168 + EPS)

        p_imb_1h = (c.taker_buy_vol - c.taker_sell_vol) / (c.taker_buy_vol + c.taker_sell_vol + EPS)
        qvol_base = rolling_mean(qvol_pos, 168, 72)
        qflow = rolling_sum(qvol_pos * p_imb_1h, 12, 12) / (qvol_base + EPS)

        raw_trad = (
            c.tradable
            & np.isfinite(qvol_pos)
            & np.isfinite(am_rel)
            & np.isfinite(qflow)
            & np.isfinite(ret_12h)
            & np.isfinite(vol_7d)
        )
        filt_ok = am_rel <= opts["amihud_rel_max"]
        q_thr = opts["qflow_shock_min"]
        long_raw = raw_trad & filt_ok & (qflow >= q_thr) & (ret_12h > 0.0)
        short_raw = raw_trad & filt_ok & (qflow <= -q_thr) & (ret_12h < 0.0)
        if opts["use_prem_veto"]:
            short_raw = short_raw & compute_n1_05_prem_pass(
                c, prem_floor_bps=opts["prem_floor_bps"]
            )
        long_trig = long_raw & liq_ok
        short_trig = short_raw & liq_ok
        w = simulate_plugin_directional(
            c,
            vol_7d_safe,
            long_trig,
            short_trig,
            syms,
            hold_hours=opts["hold_hours"],
            target_port_vol=0.012 * len(syms),
            max_leg_lev=opts["max_leg_lev"],
            min_leg_lev=opts["min_leg_lev"],
            mfe_arm_vol=opts["mfe_arm_vol"],
            lock_trail_vol=opts["lock_trail_vol"],
            long_rev=long_raw,
            short_rev=short_raw,
            flatten_first=True,
            allow_same_bar_reentry=False,
            start_idx=168,
        )
    else:  # SPACK1-B3-N201-REG
        rv_12 = rolling_mean(c.rv_5m, 12, 12)
        rv_168 = rolling_mean(c.rv_5m, 168, 72)
        rv_rel = rv_12 / (rv_168 + EPS)
        rv_burst = rolling_max(c.rv_5m, 12, 12) / (rv_12 + EPS)
        p_imb = rolling_sum(c.taker_buy_vol - c.taker_sell_vol, 12, 12) / (
            rolling_sum(c.taker_buy_vol + c.taker_sell_vol, 12, 12) + EPS
        )

        raw_trad = (
            c.tradable
            & np.isfinite(rv_rel)
            & np.isfinite(rv_burst)
            & np.isfinite(p_imb)
            & np.isfinite(ret_12h)
            & np.isfinite(vol_7d)
        )
        rv_ok = (rv_rel >= opts["rv_rel_min"]) & (rv_burst <= opts["rv_burst_max"])
        p_thr = opts["p_imb_min"]
        long_raw = raw_trad & rv_ok & (p_imb >= p_thr) & (ret_12h > 0.0)
        short_raw = raw_trad & rv_ok & (p_imb <= -p_thr) & (ret_12h < 0.0)

        if opts["require_trending_regime"]:
            f = _compute_abc_features_cached(panel_fp, c)
            long_raw = long_raw & (f["a2_reg"] != 0)
            short_raw = short_raw & (f["a2_reg"] != 0)

        if opts["use_prem_veto"]:
            short_raw = short_raw & compute_n1_05_prem_pass(
                c, prem_floor_bps=opts["prem_floor_bps"]
            )

        long_trig = long_raw & liq_ok
        short_trig = short_raw & liq_ok

        ex_l = None
        ex_s = None
        if opts["flow_rev_thresh"] is not None:
            fr = float(opts["flow_rev_thresh"])
            ex_l = np.isfinite(p_imb) & (p_imb <= -fr)
            ex_s = np.isfinite(p_imb) & (p_imb >= fr)

        w = simulate_plugin_directional(
            c,
            vol_7d_safe,
            long_trig,
            short_trig,
            syms,
            hold_hours=opts["hold_hours"],
            target_port_vol=0.012 * len(syms),
            max_leg_lev=opts["max_leg_lev"],
            min_leg_lev=opts["min_leg_lev"],
            mfe_arm_vol=opts["mfe_arm_vol"],
            lock_trail_vol=opts["lock_trail_vol"],
            extra_long_exit=ex_l,
            extra_short_exit=ex_s,
            long_rev=long_raw,
            short_rev=short_raw,
            min_extra_exit_bars=12,
            flatten_first=True,
            allow_same_bar_reentry=False,
            start_idx=168,
        )

    w = np.nan_to_num(w.astype("float64"), nan=0.0, posinf=0.0, neginf=0.0)
    w.flags.writeable = False
    opts_copy = copy.deepcopy(opts)
    with _SPACK1_MICRO_CACHE_LOCK:
        _SPACK1_MICRO_CACHE_STATS["misses"] += 1
        _SPACK1_MICRO_CACHE[cache_key] = (w, opts_copy)
        _SPACK1_MICRO_CACHE.move_to_end(cache_key)
        while len(_SPACK1_MICRO_CACHE) > _SPACK1_MICRO_CACHE_MAXSIZE:
            _SPACK1_MICRO_CACHE.popitem(last=False)
    return c, w, (vol_7d_safe if need_vol else None), opts_copy


def compute_spack1_micro_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute strictly causal panel, weight matrix, daily vol, and metadata for Track A plugins."""
    c, w, vol_7d_safe, opts = _compute_spack1_micro_weights_cached(
        strategy_name, panel_1h, params, need_vol=True
    )
    assert vol_7d_safe is not None
    return (
        _copy_causal_panel(c),
        w.copy(),
        vol_7d_safe.copy(),
        {"strategy": strategy_name, "params": copy.deepcopy(opts)},
    )


def build_spack1_micro_policy(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
    *,
    start_ms: int | None = None,
    symbols: tuple[str, ...] | list[str] | None = None,
) -> AbcWeightPolicy:
    """Build runnable V2 AbcWeightPolicy for any S-PACK-1 Track A microstructure plugin."""
    opts = normalize_spack1_micro_params(strategy_name, params)
    validate_declared_symbols(strategy_name, opts["symbols_subset"], symbols)
    c, weights, vol_7d, _ = _compute_spack1_micro_weights_cached(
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


_policy_adapter = make_plugin_policy_adapter(build_spack1_micro_policy)


def register(registry: StrategyRegistry) -> None:
    """Self-register S-PACK-1 Track A microstructure plugins into StrategyRegistry."""
    register_plugin_catalog(
        registry,
        catalog=SPACK1_MICRO_CATALOG,
        builder=_policy_adapter,
        family="spack1_microstructure",
        normalize_params=normalize_spack1_micro_params,
    )


__all__ = [
    "SPACK1_MICRO_CATALOG",
    "_compute_spack1_micro_weights_cached",
    "build_spack1_micro_policy",
    "clear_spack1_micro_weight_cache",
    "compute_spack1_micro_weights",
    "normalize_spack1_micro_params",
    "register",
    "simulate_plugin_directional",
    "spack1_micro_weight_cache_info",
]
