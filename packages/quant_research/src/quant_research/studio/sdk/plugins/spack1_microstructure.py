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

import math
from typing import Any

import numpy as np
import pandas as pd

from ....step4.universe import DEV_24_SYMBOLS
from ...data.exogenous import HOUR_MS
from .. import exits
from ..batch1_abc import EPS, AbcWeightPolicy, CausalMatrixPanel, compute_abc_features
from ..primitives import (
    rolling_max,
    rolling_mean,
    rolling_median,
    rolling_std,
    rolling_sum,
    shift,
)
from ..reference import make_terminal_safety_decide
from ..registry import StrategyRegistration, StrategyRegistry
from ..swarm_r1 import build_swarm_causal_panel, compute_n1_05_prem_pass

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


def _finite_float(key: str, value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number, got {value!r}")
    return float(value)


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
    overlays: list[exits.ExitRule] = [time_stop]
    if mfe_arm_vol is not None and lock_trail_vol is not None:
        overlays.append(
            exits.MfeRatchetStop(
                mfe_arm_vol=float(mfe_arm_vol),
                lock_trail_vol=float(lock_trail_vol),
                base_trail_vol=float(base_trail_vol) if base_trail_vol is not None else None,
                block_same_bar_reentry=not allow_same_bar_reentry,
            )
        )
    elif base_trail_vol is not None:
        overlays.append(
            exits.VolTrailStop(
                trail_vol=float(base_trail_vol),
                block_same_bar_reentry=not allow_same_bar_reentry,
            )
        )

    for s in sym_idxs:
        sym = c.symbols[s]
        pos_dir = 0
        pos_w = 0.0
        entry_px = 0.0
        best_px = 0.0
        mfe_armed = False
        clock: exits.ExitClockState | None = None

        for t in range(start_idx, t_len):
            t_ms = int(c.decision_ms[t])
            trad = bool(c.tradable[t, s])

            if pos_dir != 0:
                assert clock is not None
                clock = time_stop.advance_clock(clock, t_ms, exit_tradable=trad)

            if not trad:
                if pos_dir != 0 and clock is not None:
                    snap = exits.PositionSnapshot(
                        symbol=sym,
                        side=pos_dir,
                        entry_price=entry_px,
                        current_price=best_px,
                        best_price=best_px,
                        bars_held=clock.bars_held,
                        elapsed_ms=clock.elapsed_ms,
                        daily_vol=max(float(vol_7d[t, s]), 0.005),
                        exit_tradable=False,
                        mfe_armed=mfe_armed,
                        pending_exit=clock.pending_exit,
                    )
                    dec = exits.compose_exit_overlays(overlays, snap)
                    clock = exits.ExitClockState(
                        entry_ms=clock.entry_ms,
                        bars_held=clock.bars_held,
                        elapsed_ms=clock.elapsed_ms,
                        pending_exit=dec.pending_exit,
                    )
                weights[t, s] = pos_w
                continue

            px = float(c.close[t, s])
            sig = 1 if long_trig[t, s] else (-1 if short_trig[t, s] else 0)
            rev_sig = 1 if eff_long_rev[t, s] else (-1 if eff_short_rev[t, s] else 0)
            block_reentry = False

            if pos_dir != 0:
                assert clock is not None
                best_px = max(best_px, px) if pos_dir == 1 else min(best_px, px)
                snap = exits.PositionSnapshot(
                    symbol=sym,
                    side=pos_dir,
                    entry_price=entry_px,
                    current_price=px,
                    best_price=best_px,
                    bars_held=clock.bars_held,
                    elapsed_ms=clock.elapsed_ms,
                    daily_vol=max(float(vol_7d[t, s]), 0.005),
                    exit_tradable=True,
                    mfe_armed=mfe_armed,
                    pending_exit=clock.pending_exit,
                )
                dec = exits.compose_exit_overlays(overlays, snap)
                mfe_armed = dec.mfe_armed
                exit_now = dec.action == exits.ExitAction.EXIT
                if dec.block_same_bar_reentry:
                    block_reentry = True

                if clock.bars_held >= min_extra_exit_bars:
                    if pos_dir == 1 and extra_long_exit is not None and bool(extra_long_exit[t, s]):
                        exit_now = True
                        block_reentry = True
                    if pos_dir == -1 and extra_short_exit is not None and bool(extra_short_exit[t, s]):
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
                    clock = None
                    if not allow_same_bar_reentry:
                        block_reentry = True

            if sig != 0 and not block_reentry and (pos_dir == 0 or pos_dir != sig):
                raw_sz = per_sym_vol / max(float(vol_7d[t, s]), 0.005)
                base_sz = min(max_leg_lev, max(min_leg_lev, raw_sz))
                pos_dir = sig
                pos_w = sig * base_sz
                entry_px = px
                best_px = px
                mfe_armed = False
                clock = exits.ExitClockState(entry_ms=t_ms)

            weights[t, s] = pos_w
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


def compute_spack1_micro_weights(
    strategy_name: str,
    panel_1h: pd.DataFrame,
    params: dict[str, Any] | None = None,
) -> tuple[CausalMatrixPanel, np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute strictly causal panel, weight matrix, daily vol, and metadata for Track A plugins."""
    opts = normalize_spack1_micro_params(strategy_name, params)
    sp = build_swarm_causal_panel(panel_1h)
    c = sp.base
    syms = tuple(opts["symbols_subset"])
    missing = [s for s in syms if s not in c.sym_to_idx]
    if missing:
        raise ValueError(f"{strategy_name} requested symbol(s) absent from panel: {missing}")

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
            f = compute_abc_features(c)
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
    return c, w, vol_7d_safe, {"strategy": strategy_name, "params": opts}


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
    if symbols is not None:
        declared_outside = sorted(set(opts["symbols_subset"]).difference(symbols))
        if declared_outside:
            raise ValueError(
                f"{strategy_name} declared target(s) outside execution universe: {declared_outside}"
            )
    c, weights, vol_7d, _ = compute_spack1_micro_weights(strategy_name, panel_1h, params)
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
    policy = build_spack1_micro_policy(name, panel, params, start_ms=window[0], symbols=symbols)
    return {
        "decide": policy.decide,
        "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
        "decision_timestamps_ms": policy.decision_timestamps(*window),
    }


def register(registry: StrategyRegistry) -> None:
    """Self-register S-PACK-1 Track A microstructure plugins into StrategyRegistry."""
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=_policy_adapter,
            family="spack1_microstructure",
            needs_24_context=False,
            extended_panel=True,
            swarm_panel=True,
            pass_raw_params=True,
            normalize_params=normalize_spack1_micro_params,
        )
        for name in SPACK1_MICRO_CATALOG
    )


__all__ = [
    "SPACK1_MICRO_CATALOG",
    "build_spack1_micro_policy",
    "compute_spack1_micro_weights",
    "normalize_spack1_micro_params",
    "register",
    "simulate_plugin_directional",
]
