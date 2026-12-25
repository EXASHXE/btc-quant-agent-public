"""Rapid PATH revalidation under 2.5% NAV risk / 5.0x max leverage vs stored 1%/3x baseline."""

from __future__ import annotations

import gc
import math
import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import numpy as np

from .._common import ResearchError
from .s2_h6_data import HOUR as MS_1H
from .s2_mech_contracts import SUPPORTED_ASSETS
from .s2_v15_exec_contracts import V15ExecutionConfig
from .s2_v15_path_contracts import (
    BASE_COST,
    MS_5M,
    PATH_HORIZONS_HOURS,
    PRIMARY_COST,
    STOP_BASELINE_HORIZONS,
    STREAM_SPEC_BY_ID,
    V15_STOP_ATR_MULT,
    V15_WIDE_STOP_ATR_MULT,
    AssetInputs,
    build_oos_stream_signals,
    load_asset_inputs_readonly,
)
from .s2_v15_path_engine import (
    AssetPathTable,
    _dec_from_float,
    _find_tradable_exit_index,
    compare_streams_paired_all_clocks,
    evaluate_stream_q1,
    evaluate_two_atr_sensitivity,
    net_trade_r,
    size_v15_order,
)
from .s2_v15_risk_reval_contracts import (
    V15_RISK_25_LEV_5,
    check_host_memory,
    load_baseline_path_report,
)

CORE_PATH_STREAMS: tuple[str, ...] = (
    "M1_COMP_BO_GV",
    "M1_COMP_BO_Q40",
    "M1_PEER_UNCOND_BO",
    "M2_CONT_REJ",
    "M2_FADE_REJ",
    "M3_DISLOC_FADE",
    "M3_PEER_PRICE_FADE",
    "BTC_H5_SIGN_12H",
    "BTC_H5_SIGN_24H",
)


def precompute_path_table_for_config(
    inputs: AssetInputs,
    *,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
    stop_atr_mult: Decimal = V15_STOP_ATR_MULT,
    allow_perp_mark_fallback: bool = False,
) -> tuple[AssetPathTable, dict[str, np.ndarray]]:
    """Precompute AssetPathTable under ``config`` plus per-(row, side) sizing diagnostics."""
    tape = inputs.tape
    time_arr = np.asarray(tape["time"], dtype=np.int64)
    open_arr = np.asarray(tape["open"], dtype=np.float64)
    high_arr = np.asarray(tape["high"], dtype=np.float64)
    low_arr = np.asarray(tape["low"], dtype=np.float64)
    close_arr = np.asarray(tape["close"], dtype=np.float64)
    vol_arr = np.asarray(tape["volume"], dtype=np.float64)
    m_open = np.asarray(tape["m_open"], dtype=np.float64)
    m_high = np.asarray(tape["m_high"], dtype=np.float64)
    m_low = np.asarray(tape["m_low"], dtype=np.float64)
    m_close = np.asarray(tape["m_close"], dtype=np.float64)
    ft_arr = np.asarray(tape["ft"], dtype=np.int64)
    fr_arr = np.asarray(tape["f_funding_rate"], dtype=np.float64)

    marked = (
        np.isfinite(m_open)
        & np.isfinite(m_high)
        & np.isfinite(m_low)
        & np.isfinite(m_close)
    )
    t0 = int(time_arr[0])

    n = len(inputs.oos_times)
    nh = len(PATH_HORIZONS_HOURS)
    nb = len(STOP_BASELINE_HORIZONS)
    baseline_h_indices = tuple(PATH_HORIZONS_HOURS.index(h) for h in STOP_BASELINE_HORIZONS)

    valid = np.ones(n, dtype=bool)
    mark_gap_overlap = np.zeros(n, dtype=bool)
    feasible = np.zeros((n, 2), dtype=bool)
    filled = np.zeros((n, 2), dtype=bool)
    partial_fill = np.zeros((n, 2), dtype=bool)
    nonfill = np.zeros((n, 2), dtype=bool)
    scale_r_arr = np.zeros((n, 2), dtype=np.float64)
    stop_px_arr = np.full((n, 2), np.nan, dtype=np.float64)

    drift_d = np.zeros((n, 2, nh), dtype=np.float64)
    mfe_f = np.zeros((n, 2, nh), dtype=np.float64)
    mae_a = np.zeros((n, 2, nh), dtype=np.float64)
    t_mfe_h = np.full((n, 2, nh), np.nan, dtype=np.float64)
    t_mae_h = np.full((n, 2, nh), np.nan, dtype=np.float64)
    stopped = np.zeros((n, 2, nh), dtype=bool)
    t_stop_h = np.full((n, 2, nh), np.nan, dtype=np.float64)
    funding_r = np.zeros((n, 2, nh), dtype=np.float64)
    net_adv = np.zeros((n, 2, nh), dtype=np.float64)
    net_base = np.zeros((n, 2, nh), dtype=np.float64)
    stopped_adv = np.zeros((n, 2, nb), dtype=np.float64)
    stopped_base = np.zeros((n, 2, nb), dtype=np.float64)

    # Sizing diagnostics
    fill_leverage = np.full((n, 2), np.nan, dtype=np.float64)
    cap_bound = np.zeros((n, 2), dtype=bool)
    margin_rejected = np.zeros((n, 2), dtype=bool)

    capital_f = float(config.initial_cash)
    max_lev_f = float(config.max_leverage)
    base_exe = BASE_COST.to_lifecycle_execution()

    for row_i, (row, tape_i) in enumerate(
        zip(inputs.mech_rows_oos, inputs.oos_tape_idx, strict=True)
    ):
        i = int(tape_i)
        e = i + 1
        exit_indices = [
            _find_tradable_exit_index(vol_arr, e + h * 12) for h in PATH_HORIZONS_HOURS
        ]
        x_max = exit_indices[-1]

        has_mark_gap = not bool(marked[i - 1 : x_max + 1].all())
        mark_gap_overlap[row_i] = has_mark_gap
        if has_mark_gap and not allow_perp_mark_fallback:
            valid[row_i] = False

        mc_val = float(m_close[i - 1])
        if not math.isfinite(mc_val):
            mc_dec = _dec_from_float(float(close_arr[i - 1])) if allow_perp_mark_fallback else None
        else:
            mc_dec = _dec_from_float(mc_val)

        t_in = int(time_arr[e])
        p_in = float(open_arr[e])
        t_max = int(time_arr[x_max])

        j_lo = int(np.searchsorted(ft_arr, t_in, side="right"))
        j_hi = int(np.searchsorted(ft_arr, t_max, side="right"))
        if j_hi > j_lo:
            f_times = ft_arr[j_lo:j_hi]
            f_rates = fr_arr[j_lo:j_hi]
            f_bars = (f_times - t0) // MS_5M
            f_marks = m_close[f_bars - 1]
            if allow_perp_mark_fallback:
                f_marks = np.where(np.isfinite(f_marks), f_marks, close_arr[f_bars - 1])
            f_unit_long = -(f_marks * f_rates)
        else:
            f_times = None
            f_unit_long = None

        vol_pos_max = vol_arr[e:x_max] > 0.0

        for s_idx, side in enumerate((1, -1)):
            sizing = size_v15_order(
                asset=inputs.asset,
                decision_ms=row.decision_ms,
                side=side,
                perp_close=row.perp_close,
                mark_close=mc_dec,
                atr_4h=row.atr_4h,
                prior_bar_volume=float(vol_arr[i]),
                entry_bar_volume=float(vol_arr[e]),
                stop_atr_mult=stop_atr_mult,
                capital=config.initial_cash,
                risk_fraction=config.risk_fraction,
                max_leverage=config.max_leverage,
                capacity_fraction=config.capacity_fraction,
            )
            feasible[row_i, s_idx] = sizing.feasible
            if sizing.reason == "MARGIN":
                margin_rejected[row_i, s_idx] = True
            if sizing.stop_px is not None:
                stop_px_arr[row_i, s_idx] = float(sizing.stop_px)
            if sizing.status == "NONFILL":
                nonfill[row_i, s_idx] = True
                continue
            if not sizing.feasible or sizing.scale_r == 0.0:
                continue

            filled[row_i, s_idx] = True
            if sizing.status == "PARTIAL":
                partial_fill[row_i, s_idx] = True

            fill_leverage[row_i, s_idx] = float(sizing.filled_qty) * p_in / capital_f
            if sizing.stop_px is not None:
                quote_ref, _ = base_exe.quote(row.perp_close, side)
                stop_dist = abs(quote_ref - sizing.stop_px)
                if stop_dist > 0:
                    risk_qty = sizing.budget / stop_dist
                    planned_lev = float(sizing.planned_qty * row.perp_close) / capital_f
                    if sizing.planned_qty < risk_qty * Decimal("0.999") and planned_lev >= max_lev_f * 0.95:
                        cap_bound[row_i, s_idx] = True

            sc = sizing.scale_r
            scale_r_arr[row_i, s_idx] = sc
            stop_f = float(sizing.stop_px)  # type: ignore[arg-type]

            if side == 1:
                crossed = (low_arr[e:x_max] <= stop_f) & vol_pos_max
            else:
                crossed = (high_arr[e:x_max] >= stop_f) & vol_pos_max
            hits = np.flatnonzero(crossed)
            first_stop_bar = (e + int(hits[0])) if len(hits) else -1

            for h_idx, x in enumerate(exit_indices):
                p_out = float(open_arr[x])
                t_out = int(time_arr[x])
                drift_d[row_i, s_idx, h_idx] = sc * side * (p_out - p_in)

                hi_slice = high_arr[e:x]
                lo_slice = low_arr[e:x]
                max_hi_rel = int(np.argmax(hi_slice))
                max_hi_val = float(hi_slice[max_hi_rel])
                min_lo_rel = int(np.argmin(lo_slice))
                min_lo_val = float(lo_slice[min_lo_rel])
                exit_elapsed_h = (t_out - t_in) / MS_1H

                if side == 1:
                    if max_hi_val >= p_out and max_hi_val > p_in:
                        fav_px, tmfe = max_hi_val, (max_hi_rel + 1) / 12.0
                    elif p_out > p_in:
                        fav_px, tmfe = p_out, exit_elapsed_h
                    else:
                        fav_px, tmfe = p_in, 0.0

                    if min_lo_val <= p_out and min_lo_val < p_in:
                        adv_px, tmae = min_lo_val, (min_lo_rel + 1) / 12.0
                    elif p_out < p_in:
                        adv_px, tmae = p_out, exit_elapsed_h
                    else:
                        adv_px, tmae = p_in, 0.0

                    mfe_f[row_i, s_idx, h_idx] = sc * (fav_px - p_in)
                    mae_a[row_i, s_idx, h_idx] = sc * (p_in - adv_px)
                else:
                    if min_lo_val <= p_out and min_lo_val < p_in:
                        fav_px, tmfe = min_lo_val, (min_lo_rel + 1) / 12.0
                    elif p_out < p_in:
                        fav_px, tmfe = p_out, exit_elapsed_h
                    else:
                        fav_px, tmfe = p_in, 0.0

                    if max_hi_val >= p_out and max_hi_val > p_in:
                        adv_px, tmae = max_hi_val, (max_hi_rel + 1) / 12.0
                    elif p_out > p_in:
                        adv_px, tmae = p_out, exit_elapsed_h
                    else:
                        adv_px, tmae = p_in, 0.0

                    mfe_f[row_i, s_idx, h_idx] = sc * (p_in - fav_px)
                    mae_a[row_i, s_idx, h_idx] = sc * (adv_px - p_in)

                t_mfe_h[row_i, s_idx, h_idx] = tmfe
                t_mae_h[row_i, s_idx, h_idx] = tmae

                if first_stop_bar != -1 and first_stop_bar < x:
                    stopped[row_i, s_idx, h_idx] = True
                    t_stop_h[row_i, s_idx, h_idx] = (first_stop_bar - e + 1) / 12.0

                if f_times is not None and f_unit_long is not None:
                    f_cut = int(np.searchsorted(f_times, t_out, side="right"))
                    f_val = float(side * sc * np.sum(f_unit_long[:f_cut])) if f_cut > 0 else 0.0
                else:
                    f_val = 0.0
                funding_r[row_i, s_idx, h_idx] = f_val
                net_adv[row_i, s_idx, h_idx] = net_trade_r(
                    side, sc, p_in, p_out, f_val, PRIMARY_COST
                )
                net_base[row_i, s_idx, h_idx] = net_trade_r(
                    side, sc, p_in, p_out, f_val, BASE_COST
                )

            for b_idx, h_idx in enumerate(baseline_h_indices):
                x = exit_indices[h_idx]
                if first_stop_bar != -1 and first_stop_bar < x:
                    p_stop_out = (
                        float(low_arr[first_stop_bar])
                        if side == 1
                        else float(high_arr[first_stop_bar])
                    )
                    if f_times is not None and f_unit_long is not None:
                        bar_open_t = int(time_arr[first_stop_bar])
                        f_cut = int(np.searchsorted(f_times, bar_open_t, side="right"))
                        f_stop = (
                            float(side * sc * np.sum(f_unit_long[:f_cut])) if f_cut > 0 else 0.0
                        )
                    else:
                        f_stop = 0.0
                    stopped_adv[row_i, s_idx, b_idx] = net_trade_r(
                        side, sc, p_in, p_stop_out, f_stop, PRIMARY_COST
                    )
                    stopped_base[row_i, s_idx, b_idx] = net_trade_r(
                        side, sc, p_in, p_stop_out, f_stop, BASE_COST
                    )
                else:
                    stopped_adv[row_i, s_idx, b_idx] = net_adv[row_i, s_idx, h_idx]
                    stopped_base[row_i, s_idx, b_idx] = net_base[row_i, s_idx, h_idx]

    table = AssetPathTable(
        asset=inputs.asset,
        stop_atr_mult=stop_atr_mult,
        allow_perp_mark_fallback=allow_perp_mark_fallback,
        times=inputs.oos_times,
        years=inputs.oos_years,
        valid=valid,
        mark_gap_overlap=mark_gap_overlap,
        feasible=feasible,
        filled=filled,
        partial_fill=partial_fill,
        nonfill=nonfill,
        scale_r=scale_r_arr,
        stop_px=stop_px_arr,
        drift_d=drift_d,
        mfe_f=mfe_f,
        mae_a=mae_a,
        t_mfe_h=t_mfe_h,
        t_mae_h=t_mae_h,
        stopped=stopped,
        t_stop_h=t_stop_h,
        funding_r=funding_r,
        net_adv=net_adv,
        net_base=net_base,
        stopped_adv=stopped_adv,
        stopped_base=stopped_base,
    )
    diag = {
        "fill_leverage": fill_leverage,
        "cap_bound": cap_bound,
        "margin_rejected": margin_rejected,
    }
    return table, diag


def _stream_sizing_stats(
    table: AssetPathTable,
    diag: Mapping[str, np.ndarray],
    sig: np.ndarray,
) -> dict[str, Any]:
    active_idx = np.flatnonzero(table.valid & (sig != 0))
    if not len(active_idx):
        return {
            "valid_active": 0,
            "filled": 0,
            "fill_rate": None,
            "partial_fill_count": 0,
            "capacity_clipped_rate": None,
            "margin_rejections": 0,
            "cap_bound_count": 0,
            "cap_bound_rate": None,
            "leverage_mean": None,
            "leverage_median": None,
            "leverage_p90": None,
            "leverage_max": None,
        }
    s_cols = np.where(sig[active_idx] == 1, 0, 1)
    is_filled = table.filled[active_idx, s_cols]
    is_partial = table.partial_fill[active_idx, s_cols]
    is_margin_rej = diag["margin_rejected"][active_idx, s_cols]
    is_cap_bound = diag["cap_bound"][active_idx, s_cols] & is_filled
    levs = diag["fill_leverage"][active_idx, s_cols][is_filled]
    n_fill = int(is_filled.sum())
    return {
        "valid_active": len(active_idx),
        "filled": n_fill,
        "fill_rate": float(n_fill / len(active_idx)),
        "partial_fill_count": int(is_partial.sum()),
        "capacity_clipped_rate": float(is_partial.sum() / n_fill) if n_fill else None,
        "margin_rejections": int(is_margin_rej.sum()),
        "cap_bound_count": int(is_cap_bound.sum()),
        "cap_bound_rate": float(is_cap_bound.sum() / n_fill) if n_fill else None,
        "leverage_mean": float(np.mean(levs)) if len(levs) else None,
        "leverage_median": float(np.median(levs)) if len(levs) else None,
        "leverage_p90": float(np.percentile(levs, 90)) if len(levs) else None,
        "leverage_max": float(np.max(levs)) if len(levs) else None,
    }


def _compact_path_stream_view(st: Mapping[str, Any]) -> dict[str, Any]:
    h12 = st["horizons"]["12H"]
    h24 = st["horizons"]["24H"]
    s12 = st["stopped_baselines"]["12H"]
    s24 = st["stopped_baselines"]["24H"]
    return {
        "support_complete_paired": st["support"]["complete_paired_support"],
        "N_adv_12H": h12["N_adverse"]["mean"],
        "N_adv_12H_se": h12["N_adverse"]["se"],
        "N_adv_24H": h24["N_adverse"]["mean"],
        "N_adv_24H_se": h24["N_adverse"]["se"],
        "S_adv_12H": s12["S_adverse"]["mean"],
        "S_adv_12H_se": s12["S_adverse"]["se"],
        "S_adv_24H": s24["S_adverse"]["mean"],
        "S_adv_24H_se": s24["S_adverse"]["se"],
        "stop_damage_12H": s12["stop_damage_adverse"]["mean"],
        "stop_damage_24H": s24["stop_damage_adverse"]["mean"],
        "stop_damage_12H_clears_1se": s12["stop_damage_clears_1se"],
        "stop_damage_24H_clears_1se": s24["stop_damage_clears_1se"],
        "early_decay_12H_clears_1se": s12["any_early_decay_clears_1se"],
        "early_decay_24H_clears_1se": s24["any_early_decay_clears_1se"],
        "only_stop_damage_12H": s12["only_stop_damage_clears_1se"],
        "only_stop_damage_24H": s24["only_stop_damage_clears_1se"],
        "exit_sensitive_lead": st["exit_sensitive_lead"],
        "lead_cells": st["lead_cells"],
        "q1_disposition": st["q1_disposition"],
        "v15_disposition": st["v15_disposition"],
        "two_atr_trigger_strict_horizons": st["two_atr_trigger_strict_horizons"],
    }


def run_path_revalidation(
    *,
    assets: tuple[str, ...] = SUPPORTED_ASSETS,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
) -> dict[str, Any]:
    """Run rapid PATH revalidation across assets and compare against stored 1%/3x baseline."""
    t0 = time.monotonic()
    baseline = load_baseline_path_report()
    out_assets: dict[str, Any] = {}
    disposition_flips: list[dict[str, Any]] = []
    strict_driver_flips: list[dict[str, Any]] = []

    for asset in assets:
        check_host_memory()
        inputs = load_asset_inputs_readonly(asset)
        signals_map, _sig_meta = build_oos_stream_signals(inputs)
        table_15, diag_15 = precompute_path_table_for_config(inputs, config=config)

        streams_out: dict[str, Any] = {}
        paired_idx_by_stream: dict[str, list[int]] = {}
        triggered_strict: list[tuple[str, list[int]]] = []

        for sid in CORE_PATH_STREAMS:
            if sid not in signals_map:
                continue
            spec = STREAM_SPEC_BY_ID[sid]
            sig = signals_map[sid]
            res = evaluate_stream_q1(table_15, sig, spec, mech_rows_oos=inputs.mech_rows_oos)
            paired_idx_by_stream[sid] = list(res.pop("_paired_orig_indices"))

            view_25 = _compact_path_stream_view(res)
            base_st = baseline["assets"][asset]["streams"].get(sid)
            view_10 = _compact_path_stream_view(base_st) if base_st else None

            if view_10 is not None:
                if (
                    view_25["q1_disposition"] != view_10["q1_disposition"]
                    or view_25["v15_disposition"] != view_10["v15_disposition"]
                ):
                    disposition_flips.append(
                        {
                            "asset": asset,
                            "stream_id": sid,
                            "q1_10_3x": view_10["q1_disposition"],
                            "q1_25_5x": view_25["q1_disposition"],
                            "v15_10_3x": view_10["v15_disposition"],
                            "v15_25_5x": view_25["v15_disposition"],
                        }
                    )
                if (
                    view_25["two_atr_trigger_strict_horizons"]
                    != view_10["two_atr_trigger_strict_horizons"]
                ):
                    strict_driver_flips.append(
                        {
                            "asset": asset,
                            "stream_id": sid,
                            "strict_10_3x": view_10["two_atr_trigger_strict_horizons"],
                            "strict_25_5x": view_25["two_atr_trigger_strict_horizons"],
                        }
                    )
                    if view_25["two_atr_trigger_strict_horizons"]:
                        triggered_strict.append(
                            (sid, list(view_25["two_atr_trigger_strict_horizons"]))
                        )

            streams_out[sid] = {
                "sizing_25_5x": _stream_sizing_stats(table_15, diag_15, sig),
                "reval_25_5x": view_25,
                "baseline_10_3x": view_10,
                "delta_25_minus_10": (
                    {
                        "N_adv_12H": (
                            view_25["N_adv_12H"] - view_10["N_adv_12H"]
                            if view_25["N_adv_12H"] is not None and view_10["N_adv_12H"] is not None
                            else None
                        ),
                        "N_adv_24H": (
                            view_25["N_adv_24H"] - view_10["N_adv_24H"]
                            if view_25["N_adv_24H"] is not None and view_10["N_adv_24H"] is not None
                            else None
                        ),
                        "S_adv_12H": (
                            view_25["S_adv_12H"] - view_10["S_adv_12H"]
                            if view_25["S_adv_12H"] is not None and view_10["S_adv_12H"] is not None
                            else None
                        ),
                        "S_adv_24H": (
                            view_25["S_adv_24H"] - view_10["S_adv_24H"]
                            if view_25["S_adv_24H"] is not None and view_10["S_adv_24H"] is not None
                            else None
                        ),
                    }
                    if view_10 is not None
                    else None
                ),
            }

        # Paired contrasts
        contrasts: dict[str, Any] = {}
        contrast_pairs = (
            ("M1_GV_vs_UNCOND", "M1_COMP_BO_GV", "M1_PEER_UNCOND_BO"),
            ("M1_Q40_vs_UNCOND", "M1_COMP_BO_Q40", "M1_PEER_UNCOND_BO"),
            ("M2_FADE_vs_CONT_REJ", "M2_FADE_REJ", "M2_CONT_REJ"),
            ("M3_DISLOC_vs_PRICE_FADE", "M3_DISLOC_FADE", "M3_PEER_PRICE_FADE"),
        )
        for cname, sa, sb in contrast_pairs:
            if sa in signals_map and sb in signals_map:
                c25 = compare_streams_paired_all_clocks(
                    table_15, signals_map[sa], signals_map[sb], label_a=sa, label_b=sb
                )
                c10 = baseline["assets"][asset]["paired_contrasts"].get(cname)
                contrasts[cname] = {
                    "reval_25_5x_12H": c25["by_horizon"]["12H"]["N_adv_diff_per_clock"],
                    "reval_25_5x_24H": c25["by_horizon"]["24H"]["N_adv_diff_per_clock"],
                    "reval_25_5x_S12": c25["by_stopped_baseline"]["12H"]["S_adv_diff_per_clock"],
                    "reval_25_5x_S24": c25["by_stopped_baseline"]["24H"]["S_adv_diff_per_clock"],
                    "baseline_10_3x_12H": (
                        c10["by_horizon"]["12H"]["N_adv_diff_per_clock"] if c10 else None
                    ),
                    "baseline_10_3x_24H": (
                        c10["by_horizon"]["24H"]["N_adv_diff_per_clock"] if c10 else None
                    ),
                    "baseline_10_3x_S12": (
                        c10["by_stopped_baseline"]["12H"]["S_adv_diff_per_clock"] if c10 else None
                    ),
                    "baseline_10_3x_S24": (
                        c10["by_stopped_baseline"]["24H"]["S_adv_diff_per_clock"] if c10 else None
                    ),
                }

        # Conditional 2.0x ATR sweep ONLY if 2.5%/5x flipped a strict exit-lead stream's driver
        two_atr_out: dict[str, Any] = {}
        if triggered_strict:
            table_20, _ = precompute_path_table_for_config(
                inputs, config=config, stop_atr_mult=V15_WIDE_STOP_ATR_MULT
            )
            for sid, trig_hs in triggered_strict:
                two_atr_out[sid] = evaluate_two_atr_sensitivity(
                    table_15,
                    table_20,
                    signals_map[sid],
                    STREAM_SPEC_BY_ID[sid],
                    triggered_horizons=trig_hs,
                    trigger_mode="STRICT_EXIT_LEAD_STOP_DAMAGE_ONLY",
                    active_indices=paired_idx_by_stream[sid],
                )

        # Global valid clock sizing summary across both sides
        valid_mask = table_15.valid & table_15.filled[:, 0]
        all_levs_l = diag_15["fill_leverage"][valid_mask, 0]
        all_cap_l = diag_15["cap_bound"][valid_mask, 0]
        all_part_l = table_15.partial_fill[valid_mask, 0]
        out_assets[asset] = {
            "all_valid_long_sizing": {
                "n_filled": int(valid_mask.sum()),
                "leverage_mean": float(np.mean(all_levs_l)) if len(all_levs_l) else None,
                "leverage_p90": float(np.percentile(all_levs_l, 90)) if len(all_levs_l) else None,
                "leverage_max": float(np.max(all_levs_l)) if len(all_levs_l) else None,
                "cap_bound_rate": float(np.mean(all_cap_l)) if len(all_cap_l) else None,
                "capacity_clipped_rate": float(np.mean(all_part_l)) if len(all_part_l) else None,
            },
            "streams": streams_out,
            "paired_contrasts": contrasts,
            "two_atr_conditional_triggered": bool(two_atr_out),
            "two_atr_results": two_atr_out,
        }
        del inputs, table_15, diag_15
        gc.collect()

    if any(a not in out_assets for a in assets):
        raise ResearchError("Incomplete PATH asset revalidation")

    return {
        "runtime_s": round(time.monotonic() - t0, 2),
        "config": config.as_dict(),
        "assets": out_assets,
        "disposition_flips": disposition_flips,
        "strict_driver_flips": strict_driver_flips,
        "any_disposition_flip": bool(disposition_flips),
        "any_strict_driver_flip": bool(strict_driver_flips),
    }


__all__ = [
    "CORE_PATH_STREAMS",
    "precompute_path_table_for_config",
    "run_path_revalidation",
]
