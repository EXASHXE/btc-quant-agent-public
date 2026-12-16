"""Isolated 2.5%/5x X0(12H,24H) cache builder, EXIT revalidation, and V15-CONT gate check."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from .._common import ZERO, ResearchError, exact
from .s2_mech_contracts import DEV_CUTOFF_MS, OOS_FOLD_YEARS, SUPPORTED_ASSETS
from .s2_mech_eval import generate_mechanism_actions
from .s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    OOS_START_MS,
    V15_ACTIONS,
    V15_PURGE_MS,
    X0_12H,
    X0_24H,
    ExitPolicySpec,
    V15ExecutionConfig,
    make_v15_path,
)
from .s2_v15_exec_kernel import (
    L3AccountResult,
    L3Signal,
    price_x0_shared_48h,
    run_episode_lifecycle,
    run_l3_account,
    size_v15_entry,
)
from .s2_v15_exec_tape import ClockGrid4H, Tape5m, build_clock_grid_4h, load_dev_tape
from .s2_v15_exec_x0_cache import _assert_episode_parity
from .s2_v15_exit_eval import (
    ACTIVITY_MATCH_SHIFTS_DAYS,
    ADAPTIVE_SPECS,
    CLOCKS_PER_DAY,
    OOS_FULL_DAY_END_EXCL_MS,
    _stream_manager_r_vector,
    _utc_year_array,
    block_stats,
    build_adaptive_outcomes,
    compute_v15_cont_gate_diagnostic,
    evaluate_19shift_null,
    leave_best_week_out_lead,
)
from .s2_v15_exit_streams import (
    StreamBundle,
    build_asset_streams,
    exit_spec_for_train_selected_x0,
    load_readonly_mech_rows,
)
from .s2_v15_risk_reval_contracts import (
    RISK_REVAL_CACHE_DIR,
    V15_RISK_25_LEV_5,
    V15_RISK_REVAL_CONTRACT_VERSION,
    check_host_memory,
    extract_baseline_l3_summary,
    load_baseline_exit_report,
    summarize_l3_risk_diagnostics,
    write_json_strict,
)

# Target stream x exit matrix per asset (Section 3.3)
TARGET_EXIT_MATRIX: dict[str, dict[str, tuple[str, ...]]] = {
    "ETHUSDT": {
        "M1_COMP_BO_GV": ("X0@12H", "X0@24H", "X0_TRAIN_SEL", "X1", "X2", "X3"),
        "M1_COMP_BO_Q40": ("X0@12H", "X0@24H", "X0_TRAIN_SEL", "X1", "X2", "X3"),
        "M2_CONT_REJ": ("X0@24H", "X3"),
        "M1_PEER_UNCOND_BO": ("X0@12H", "X0@24H", "X3"),
    },
    "BTCUSDT": {
        "M1_COMP_BO_GV": ("X0@12H", "X0@24H", "X0_TRAIN_SEL", "X1", "X2", "X3"),
        "M1_COMP_BO_Q40": ("X0@12H", "X0@24H", "X0_TRAIN_SEL", "X1", "X2", "X3"),
        "M2_CONT_REJ": ("X0@24H", "X3"),
        "M3_DISLOC_FADE": ("X0@24H", "X3"),
        "M1_PEER_UNCOND_BO": ("X0@24H", "X3"),
        "M3_PEER_PRICE_FADE": ("X0@24H", "X3"),
    },
    "SOLUSDT": {
        "M1_COMP_BO_GV": ("X0@12H", "X0@24H", "X0_TRAIN_SEL", "X3"),
        "M1_COMP_BO_Q40": ("X0@12H", "X0@24H", "X0_TRAIN_SEL", "X1", "X2", "X3"),
        "M2_CONT_REJ": ("X0@24H", "X3"),
        "M1_PEER_UNCOND_BO": ("X0@24H", "X3"),
    },
}

LEADING_19SHIFT_TARGETS: dict[str, tuple[tuple[str, str], ...]] = {
    "ETHUSDT": (("M1_COMP_BO_Q40", "X3"), ("M1_COMP_BO_GV", "X3")),
    "BTCUSDT": (
        ("M1_COMP_BO_Q40", "X3"),
        ("M1_COMP_BO_GV", "X3"),
        ("M1_COMP_BO_GV", "X0@24H"),
    ),
    "SOLUSDT": (("M1_COMP_BO_Q40", "X3"),),
}

PRIMARY_HORIZONS_12_24: tuple[int, ...] = (12, 24)
PRIMARY_ACTION_COLS: tuple[int, ...] = (0, 2, 3, 6, 7)  # FLAT, L12, L24, S12, S24


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@exact
def build_x0_12_24_cache_arrays(
    tape: Tape5m,
    grid: ClockGrid4H,
    *,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
    parity_sample_count: int = 24,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Build 0h X0(12H, 24H) cache arrays under ``config`` + native lifecycle parity audit."""
    path_base = make_v15_path(tape.asset, cost=BASE_PROXY_COST, config=config)
    path_adv = make_v15_path(tape.asset, cost=ADVERSE_PROXY_COST, config=config)

    n = grid.n_clocks
    n_act = len(V15_ACTIONS)
    feasible = np.zeros((n, n_act), dtype=bool)
    base_net_r = np.full((n, n_act), np.nan, dtype=np.float64)
    adverse_net_r = np.full((n, n_act), np.nan, dtype=np.float64)
    base_gross_r = np.full((n, n_act), np.nan, dtype=np.float64)
    blocked_slots = np.zeros((n, n_act), dtype=np.int32)
    filled = np.zeros((n, n_act), dtype=bool)
    stopped = np.zeros((n, n_act), dtype=bool)
    resolution_ms = np.full((n, n_act), -1, dtype=np.int64)
    unresolved_tail = np.zeros((n, n_act), dtype=bool)
    mark_gap_flag = np.zeros(n, dtype=bool)
    valid = np.zeros(n, dtype=bool)

    feasible[:, 0] = True
    base_net_r[:, 0] = 0.0
    adverse_net_r[:, 0] = 0.0
    base_gross_r[:, 0] = 0.0
    resolution_ms[:, 0] = grid.time

    # Deterministic parity indices + leverage-cap-bound + high-notional samples
    parity_rows: set[int] = set()
    if n > 0 and parity_sample_count > 0:
        step = max(1, n // parity_sample_count)
        for idx_s in range(0, n, step):
            parity_rows.add(idx_s)
        parity_rows.add(n - 1)
        if n >= 15:
            parity_rows.add(n - 13)

    # Identify up to 6 leverage-cap-bound rows (1.5*ATR% < risk_fraction/max_leverage) and high-notional rows
    cap_threshold = float(config.risk_fraction / config.max_leverage)
    atr_pcts = grid.atr_4h / np.where(grid.prior_close > 0, grid.prior_close, np.nan)
    cap_bound_rows = np.flatnonzero(
        np.isfinite(atr_pcts) & (float(config.stop_atr_mult) * atr_pcts < cap_threshold)
    )
    for r in cap_bound_rows[:4].tolist():
        parity_rows.add(int(r))
    if len(cap_bound_rows) > 4:
        parity_rows.add(int(cap_bound_rows[-1]))

    max_48h_bars = 48 * 12 + 2
    parity_checked = 0
    parity_cap_bound = 0
    parity_cap_clipped = 0
    parity_stopped = 0

    for row in range(n):
        i = int(grid.bar_idx[row])
        t_ms = int(grid.time[row])
        atr_d = grid.atr_4h_dec[row]
        sig_close = grid.prior_close_dec[row]

        win_end_bar = min(tape.n_bars - 1, i + max_48h_bars)
        row_has_gap = tape.has_mark_gap_bars(i - 1, win_end_bar)
        mark_gap_flag[row] = row_has_gap
        if row_has_gap and (row == 0 or not mark_gap_flag[row - 1]):
            parity_rows.add(row)
        if i + 1 < tape.n_bars and tape.volume[i + 1] <= 0.0:
            parity_rows.add(row)

        if atr_d is None or atr_d <= ZERO:
            continue

        sig_mark = tape.mark_price(i - 1, "close", allow_perp_proxy=False)

        for s_idx, side in enumerate((1, -1)):
            stop_px, qty, _budget, rej = size_v15_entry(
                asset=tape.asset,
                decision_ms=t_ms,
                perp_close=sig_close,
                mark_close=sig_mark,
                atr_4h=atr_d,
                side=side,
                nav=config.initial_cash,
                path=path_base,
            )
            ticket = (stop_px, qty) if (rej is None and stop_px is not None and qty > ZERO) else None

            res_base = price_x0_shared_48h(
                tape,
                bar_idx=i,
                side=side,
                atr_4h=atr_d,
                path=path_base,
                horizons=PRIMARY_HORIZONS_12_24,
                ticket_override=ticket,
                strict_mark_gap_unsupported=True,
            )
            res_adv = price_x0_shared_48h(
                tape,
                bar_idx=i,
                side=side,
                atr_4h=atr_d,
                path=path_adv,
                horizons=PRIMARY_HORIZONS_12_24,
                ticket_override=ticket,
                strict_mark_gap_unsupported=True,
            )

            if row in parity_rows:
                for h in PRIMARY_HORIZONS_12_24:
                    spec_h = ExitPolicySpec("X0", h)
                    dir_b = run_episode_lifecycle(
                        tape,
                        bar_idx=i,
                        side=side,
                        atr_4h=atr_d,
                        exit_spec=spec_h,
                        path=path_base,
                        ticket_override=ticket,
                        strict_mark_gap_unsupported=True,
                    )
                    _assert_episode_parity(
                        res_base[h], dir_b, ctx=f"{tape.asset}@{t_ms}:s={side}:h={h}:BASE"
                    )
                    dir_a = run_episode_lifecycle(
                        tape,
                        bar_idx=i,
                        side=side,
                        atr_4h=atr_d,
                        exit_spec=spec_h,
                        path=path_adv,
                        ticket_override=ticket,
                        strict_mark_gap_unsupported=True,
                    )
                    _assert_episode_parity(
                        res_adv[h], dir_a, ctx=f"{tape.asset}@{t_ms}:s={side}:h={h}:ADVERSE"
                    )
                    parity_checked += 2
                    if dir_b.stopped:
                        parity_stopped += 1
                    if dir_b.capacity_clipped:
                        parity_cap_clipped += 1
                    if row in cap_bound_rows:
                        parity_cap_bound += 1

            # Map 12H -> (col 2 or 6), 24H -> (col 3 or 7)
            for h, col_offset in ((12, 1), (24, 2)):
                col = 1 + s_idx * 4 + col_offset
                ob = res_base[h]
                oa = res_adv[h]
                feasible[row, col] = bool(ob.feasible)
                filled[row, col] = bool(ob.filled)
                stopped[row, col] = bool(ob.stopped)
                blocked_slots[row, col] = int(ob.blocked_slots)
                unresolved_tail[row, col] = bool(ob.unresolved_tail or oa.unresolved_tail)
                resolution_ms[row, col] = -1 if unresolved_tail[row, col] else int(ob.resolution_ms)
                if ob.unsupported_reason is None and oa.unsupported_reason is None:
                    base_net_r[row, col] = float(ob.net_r)
                    adverse_net_r[row, col] = float(oa.net_r)
                    base_gross_r[row, col] = float(ob.gross_r)

        contractual_purge_ok = (t_ms + V15_PURGE_MS) <= tape.last_close_ms
        cols_ok = list(PRIMARY_ACTION_COLS)
        valid[row] = bool(
            contractual_purge_ok
            and (not row_has_gap)
            and (not unresolved_tail[row, cols_ok].any())
            and np.isfinite(base_net_r[row, cols_ok]).all()
            and np.isfinite(adverse_net_r[row, cols_ok]).all()
            and np.isfinite(base_gross_r[row, cols_ok]).all()
        )

    arrays: dict[str, np.ndarray] = {
        "time": grid.time.astype(np.int64, copy=False),
        "prior_close": grid.prior_close.astype(np.float64, copy=False),
        "atr_4h": grid.atr_4h.astype(np.float64, copy=False),
        "valid": valid,
        "mark_gap_flag": mark_gap_flag,
        "actions": np.asarray(V15_ACTIONS, dtype=str),
        "feasible": feasible,
        "base_net_r": base_net_r,
        "adverse_net_r": adverse_net_r,
        "base_gross_r": base_gross_r,
        "blocked_slots": blocked_slots,
        "filled": filled,
        "stopped": stopped,
        "resolution_ms": resolution_ms,
        "unresolved_tail": unresolved_tail,
    }
    oos_mask = arrays["time"] >= OOS_START_MS
    stats = {
        "asset": tape.asset,
        "shift_hours": grid.shift_hours,
        "n_clocks": int(n),
        "oos_clocks_2023_2026": int(oos_mask.sum()),
        "valid_clocks_all": int(valid.sum()),
        "oos_valid_clocks_2023_2026": int((oos_mask & valid).sum()),
        "parity_checks_passed": True,
        "parity_samples_checked": int(parity_checked),
        "parity_cap_bound_checked": int(parity_cap_bound),
        "parity_cap_clipped_checked": int(parity_cap_clipped),
        "parity_stopped_checked": int(parity_stopped),
    }
    return arrays, stats


def ensure_x0_25_5x_cache(
    asset: str,
    *,
    cache_dir: Path = RISK_REVAL_CACHE_DIR,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
    force_rebuild: bool = False,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Build or load isolated 0h 2.5%/5x X0(12H, 24H) cache for ``asset``."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    npz_path = cache_dir / f"{asset}_0h.npz"
    meta_path = cache_dir / f"{asset}_0h_meta.json"
    if not force_rebuild and npz_path.is_file() and meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("config_digest") == config.digest() and _sha256_file(npz_path) == meta.get("sha256"):
            with np.load(npz_path, allow_pickle=False) as fh:
                return {k: fh[k] for k in fh.files}, meta

    tape, _ = load_dev_tape(asset)
    grid = build_clock_grid_4h(tape, shift_hours=0)
    t0 = time.monotonic()
    arrays, stats = build_x0_12_24_cache_arrays(tape, grid, config=config)
    tmp_npz = cache_dir / f".{asset}_0h.npz.tmp"
    with tmp_npz.open("wb") as fh:
        np.savez_compressed(fh, **arrays)
    os.replace(tmp_npz, npz_path)
    meta = {
        "contract_version": V15_RISK_REVAL_CONTRACT_VERSION,
        "config_digest": config.digest(),
        "config": config.as_dict(),
        "horizons_hours": list(PRIMARY_HORIZONS_12_24),
        "longest_contractual_resolution_ms": V15_PURGE_MS,
        "sha256": _sha256_file(npz_path),
        "build_runtime_s": round(time.monotonic() - t0, 2),
        "stats": stats,
    }
    write_json_strict(meta_path, meta)
    return arrays, meta


def _build_m2_cont_rej_vector(asset: str, grid: ClockGrid4H) -> np.ndarray:
    """Build strictly causal M2_CONT_REJ side array aligned to ``grid.time``."""
    mech_rows, _ = load_readonly_mech_rows(asset)
    if len(mech_rows) != grid.n_clocks:
        raise ResearchError(f"MECH rows ({len(mech_rows)}) != grid clocks ({grid.n_clocks})")
    mech_actions, _ = generate_mechanism_actions(mech_rows)
    m2_map = mech_actions["M2_CONT_REJ"]
    return np.asarray([int(m2_map.get(int(t), 0)) for t in grid.time.tolist()], dtype=np.int8)


def _collect_targeted_adaptive_pairs(
    grid: ClockGrid4H,
    streams: Mapping[str, np.ndarray],
    target_matrix: Mapping[str, Sequence[str]],
    shift_targets: Sequence[tuple[str, str]],
    oos_full_day_mask: np.ndarray,
) -> set[tuple[int, int]]:
    """Collect active pairs for target adaptive streams + 19-shift destinations for leading cores."""
    years = _utc_year_array(grid.time)
    needed: set[tuple[int, int]] = set()
    fold_rows = {yr: np.flatnonzero(oos_full_day_mask & (years == yr)) for yr in OOS_FOLD_YEARS}
    shift_streams = {sid for sid, mgr in shift_targets if mgr in ADAPTIVE_SPECS}

    for sid, mgrs in target_matrix.items():
        if not any(m in ADAPTIVE_SPECS for m in mgrs):
            continue
        s_arr = streams[sid]
        do_shifts = sid in shift_streams
        for rows_yr in fold_rows.values():
            m = len(rows_yr)
            if m == 0:
                continue
            sides_yr = s_arr[rows_yr]
            for loc in np.flatnonzero(sides_yr != 0).tolist():
                side = int(sides_yr[loc])
                needed.add((int(rows_yr[loc]), side))
                if do_shifts:
                    for d in ACTIVITY_MATCH_SHIFTS_DAYS:
                        dst_loc = (loc + d * CLOCKS_PER_DAY) % m
                        needed.add((int(rows_yr[dst_loc]), side))
    return needed


def _extract_baseline_l2_view(
    base_asset: Mapping[str, Any],
    sid: str,
    mgr: str,
) -> dict[str, Any] | None:
    st = base_asset["L2"].get(sid)
    if st is None or mgr not in st["managers"]:
        return None
    out: dict[str, Any] = {}
    for cname in ("BASE_PROXY", "ADVERSE_PROXY"):
        mc = st["managers"][mgr][cname]
        out[cname] = {
            "vs_cash": mc["vs_cash"],
            "active_only": mc["active_only"],
            "vs_19shift_null": mc.get("vs_19shift_null"),
            "stub_2026": mc["by_fold"].get("2026"),
        }
    return out


def _extract_baseline_l3_view(
    base_asset: Mapping[str, Any],
    sid: str,
    mgr: str,
) -> dict[str, Any] | None:
    st = base_asset["L3"]["streams"].get(sid)
    if st is None or mgr not in st:
        return None
    out: dict[str, Any] = {}
    for cname in ("BASE_PROXY", "ADVERSE_PROXY"):
        out[cname] = extract_baseline_l3_summary(st[mgr][cname])
    out["adverse_lbwo_leads"] = st[mgr].get("adverse_lbwo_leads")
    return out


def evaluate_asset_exit_revalidation(
    asset: str,
    *,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
    cache_dir: Path = RISK_REVAL_CACHE_DIR,
    baseline_exit_report: Mapping[str, Any] | None = None,
    include_cont_gate: bool = True,
) -> dict[str, Any]:
    """Run targeted EXIT revalidation + V15-CONT gate + lifecycle parity for one asset."""
    check_host_memory()
    t0 = time.monotonic()
    baseline = baseline_exit_report or load_baseline_exit_report()
    base_asset = baseline["assets"][asset]

    print(f"[RISK-REVAL:EXIT] {asset}: building/loading 2.5%/5x X0 cache...", flush=True)
    x0_arrays, x0_meta = ensure_x0_25_5x_cache(asset, cache_dir=cache_dir, config=config)
    print(f"[RISK-REVAL:EXIT] {asset}: X0 cache ready (parity={x0_meta['stats']['parity_checks_passed']}); running L2+L3...", flush=True)
    tape, _ = load_dev_tape(asset)
    grid = build_clock_grid_4h(tape, shift_hours=0)
    bundle: StreamBundle = build_asset_streams(asset, tape, grid, x0_arrays)

    # Add M2_CONT_REJ (not in default StreamBundle)
    streams: dict[str, np.ndarray] = dict(bundle.streams)
    streams["M2_CONT_REJ"] = _build_m2_cont_rej_vector(asset, grid)
    train_sel_map: dict[str, dict[int, int]] = dict(bundle.train_selected_x0_horizon)
    train_sel_map["M2_CONT_REJ"] = {yr: 24 for yr in OOS_FOLD_YEARS}

    t_arr = grid.time
    oos_full_day_mask = (t_arr >= OOS_START_MS) & (t_arr < OOS_FULL_DAY_END_EXCL_MS)
    oos_indices = np.flatnonzero(oos_full_day_mask)
    oos_times = t_arr[oos_indices]
    oos_years = _utc_year_array(oos_times)

    target_matrix = TARGET_EXIT_MATRIX[asset]
    shift_targets = LEADING_19SHIFT_TARGETS[asset]
    shift_target_set = set(shift_targets)

    needed_pairs = _collect_targeted_adaptive_pairs(
        grid, streams, target_matrix, shift_targets, oos_full_day_mask
    )
    adaptive_outcomes, adaptive_parity = build_adaptive_outcomes(
        tape,
        grid,
        needed_pairs,
        config=config,
        parity_samples_per_manager=12,
    )

    path_base = make_v15_path(asset, cost=BASE_PROXY_COST, config=config)
    path_adv = make_v15_path(asset, cost=ADVERSE_PROXY_COST, config=config)

    # L2 + L3 evaluation over targeted stream x exit matrix
    oos_all_indices = np.flatnonzero(t_arr >= OOS_START_MS)

    def _build_signals(sid: str, mgr: str) -> list[L3Signal]:
        sides = streams[sid]
        tsel = train_sel_map[sid]
        sigs: list[L3Signal] = []
        for row in oos_all_indices.tolist():
            s = int(sides[row])
            if s == 0:
                continue
            t_ms = int(t_arr[row])
            if mgr == "X0@12H":
                es = X0_12H
            elif mgr == "X0@24H":
                es = X0_24H
            elif mgr == "X0_TRAIN_SEL":
                es = exit_spec_for_train_selected_x0(tsel, t_ms)
            else:
                es = ADAPTIVE_SPECS[mgr]
            sigs.append(
                L3Signal(
                    decision_ms=t_ms,
                    bar_idx=int(grid.bar_idx[row]),
                    side=s,
                    exit_spec=es,
                    atr_4h=grid.atr_4h_dec[row],
                    ch12_high=grid.ch12_high_dec[row],
                    ch12_low=grid.ch12_low_dec[row],
                )
            )
        return sigs

    # Run L3 peer baselines first
    l3_peers: dict[str, dict[str, L3AccountResult]] = {"BASE_PROXY": {}, "ADVERSE_PROXY": {}}
    peer_specs = [
        ("PEER:CASH", []),
        ("PEER:MOMENTUM_24H_12H", _build_signals("MOMENTUM_24H", "X0@12H")),
    ]
    for p_key, p_sigs in peer_specs:
        for cname, path_c in (("BASE_PROXY", path_base), ("ADVERSE_PROXY", path_adv)):
            l3_peers[cname][p_key] = run_l3_account(
                tape,
                p_sigs,
                path_c,
                policy_name=f"{p_key}:{cname}",
                start_ms=OOS_START_MS,
                end_exclusive_ms=DEV_CUTOFF_MS,
                engine="fast",
            )

    cash_wk_adv = l3_peers["ADVERSE_PROXY"]["PEER:CASH"].weekly_returns
    mom_wk_adv = l3_peers["ADVERSE_PROXY"]["PEER:MOMENTUM_24H_12H"].weekly_returns

    peers_out: dict[str, Any] = {}
    for p_key in ("PEER:CASH", "PEER:MOMENTUM_24H_12H"):
        base_p = base_asset["L3"]["peers"].get(p_key)
        peers_out[p_key] = {
            "reval_25_5x": {
                cname: summarize_l3_risk_diagnostics(
                    l3_peers[cname][p_key],
                    path=path_base if cname == "BASE_PROXY" else path_adv,
                    config=config,
                )
                for cname in ("BASE_PROXY", "ADVERSE_PROXY")
            },
            "baseline_10_3x": (
                {
                    cname: extract_baseline_l3_summary(base_p[cname])
                    for cname in ("BASE_PROXY", "ADVERSE_PROXY")
                }
                if base_p
                else None
            ),
        }

    # Evaluate target streams
    streams_out: dict[str, Any] = {}
    l3_parity_res: dict[str, Any] | None = None

    for sid, mgrs in target_matrix.items():
        sides = streams[sid]
        tsel = train_sel_map[sid]
        l2_vecs: dict[tuple[str, str], np.ndarray] = {}
        l3_runs: dict[tuple[str, str], L3AccountResult] = {}

        # Ensure X0@24H vector exists for paired vs_X0@24H contrast when needed
        needed_l2_mgrs = list(dict.fromkeys([*mgrs, "X0@24H"]))
        for mgr in needed_l2_mgrs:
            for cname in ("BASE_PROXY", "ADVERSE_PROXY"):
                l2_vecs[(mgr, cname)] = _stream_manager_r_vector(
                    grid,
                    sides,
                    mgr,
                    cname,
                    indices=oos_indices,
                    x0_arrays=x0_arrays,
                    adaptive_outcomes=adaptive_outcomes,
                    train_sel_by_year=tsel,
                )

        mgr_reports: dict[str, Any] = {}
        for mgr in mgrs:
            sigs = _build_signals(sid, mgr)
            for cname, path_c in (("BASE_PROXY", path_base), ("ADVERSE_PROXY", path_adv)):
                l3_runs[(mgr, cname)] = run_l3_account(
                    tape,
                    sigs,
                    path_c,
                    policy_name=f"{sid}:{mgr}:{cname}",
                    start_ms=OOS_START_MS,
                    end_exclusive_ms=DEV_CUTOFF_MS,
                    engine="fast",
                )

            # Verify full L3 fast vs direct lifecycle.replay parity on M1_COMP_BO_Q40:X3 BASE_PROXY
            if sid == "M1_COMP_BO_Q40" and mgr == "X3":
                l3_direct = run_l3_account(
                    tape,
                    sigs,
                    path_base,
                    policy_name=f"{sid}:{mgr}:BASE_PROXY:LIFECYCLE_CHECK",
                    start_ms=OOS_START_MS,
                    end_exclusive_ms=DEV_CUTOFF_MS,
                    allow_flat_skip=True,
                    engine="lifecycle",
                )
                l3_fast = l3_runs[(mgr, "BASE_PROXY")]
                if (
                    l3_direct.metrics["final_nav"] != l3_fast.metrics["final_nav"]
                    or l3_direct.metrics["filled_trades"] != l3_fast.metrics["filled_trades"]
                    or l3_direct.metrics["displaced_signals"] != l3_fast.metrics["displaced_signals"]
                    or l3_direct.metrics["gross_usdt"] != l3_fast.metrics["gross_usdt"]
                    or l3_direct.metrics["fees_usdt"] != l3_fast.metrics["fees_usdt"]
                ):
                    raise ResearchError(
                        f"L3 fast vs lifecycle parity mismatch on {asset} {sid}:{mgr}: "
                        f"fast={l3_fast.metrics['final_nav']} vs direct={l3_direct.metrics['final_nav']}"
                    )
                l3_parity_res = {
                    "policy": f"{sid}:{mgr}:BASE_PROXY",
                    "passed": True,
                    "final_nav": l3_direct.metrics["final_nav"],
                    "filled_trades": l3_direct.metrics["filled_trades"],
                    "max_dd_diff": abs(
                        l3_direct.metrics["max_drawdown"] - l3_fast.metrics["max_drawdown"]
                    ),
                }

            # Assemble L2 metrics
            l2_out: dict[str, Any] = {}
            for cname in ("BASE_PROXY", "ADVERSE_PROXY"):
                v_m = l2_vecs[(mgr, cname)]
                v_24 = l2_vecs[("X0@24H", cname)]
                ok_m = np.isfinite(v_m)
                ok_24 = ok_m & np.isfinite(v_24)
                act_mask = ok_m & (sides[oos_indices] != 0)
                stub_mask = ok_m & (oos_years == 2026)
                stub_act_mask = act_mask & (oos_years == 2026)

                null_19 = None
                if (sid, mgr) in shift_target_set:
                    null_19 = evaluate_19shift_null(
                        grid,
                        sides,
                        mgr,
                        cname,
                        oos_full_day_mask=oos_full_day_mask,
                        x0_arrays=x0_arrays,
                        adaptive_outcomes=adaptive_outcomes,
                        train_sel_by_year=tsel,
                    )

                l2_out[cname] = {
                    "vs_cash": block_stats(oos_times[ok_m], v_m[ok_m]),
                    "active_only": block_stats(oos_times[act_mask], v_m[act_mask]),
                    "vs_X0@24H": (
                        block_stats(oos_times[ok_24], v_m[ok_24] - v_24[ok_24])
                        if mgr != "X0@24H"
                        else None
                    ),
                    "vs_19shift_null": null_19,
                    "stub_2026": {
                        "vs_cash": block_stats(oos_times[stub_mask], v_m[stub_mask]),
                        "active_mean_r": (
                            float(np.mean(v_m[stub_act_mask])) if stub_act_mask.any() else None
                        ),
                        "active_n": int(stub_act_mask.sum()),
                    },
                }

            # Assemble L3 metrics + LBWO leads
            adv_wk = l3_runs[(mgr, "ADVERSE_PROXY")].weekly_returns
            leads_adv: dict[str, Any] = {
                "vs_CASH": leave_best_week_out_lead(adv_wk, cash_wk_adv),
                "vs_MOMENTUM_24H_12H": leave_best_week_out_lead(adv_wk, mom_wk_adv),
            }
            if ("X0@24H", "ADVERSE_PROXY") in l3_runs and mgr != "X0@24H":
                leads_adv["vs_X0@24H"] = leave_best_week_out_lead(
                    adv_wk, l3_runs[("X0@24H", "ADVERSE_PROXY")].weekly_returns
                )

            l3_out = {
                "BASE_PROXY": summarize_l3_risk_diagnostics(
                    l3_runs[(mgr, "BASE_PROXY")], path=path_base, config=config
                ),
                "ADVERSE_PROXY": summarize_l3_risk_diagnostics(
                    l3_runs[(mgr, "ADVERSE_PROXY")], path=path_adv, config=config
                ),
                "adverse_lbwo_leads": leads_adv,
            }

            mgr_reports[mgr] = {
                "L2_25_5x": l2_out,
                "L2_10_3x": _extract_baseline_l2_view(base_asset, sid, mgr),
                "L3_25_5x": l3_out,
                "L3_10_3x": _extract_baseline_l3_view(base_asset, sid, mgr),
            }

        streams_out[sid] = {
            "train_selected_x0_by_year": {str(k): v for k, v in tsel.items()},
            "managers": mgr_reports,
        }

    # V15-CONT gate diagnostic under 2.5%/5x
    cont_gate_25: dict[str, Any] | None = None
    cont_gate_10 = base_asset.get("v15_cont_gate_diagnostic")
    if include_cont_gate:
        print(f"[RISK-REVAL:EXIT] {asset}: computing V15-CONT gate diagnostic...", flush=True)
        cont_gate_25 = compute_v15_cont_gate_diagnostic(tape, grid, bundle, config=config)
    print(f"[RISK-REVAL:EXIT] {asset}: complete in {time.monotonic() - t0:.1f}s", flush=True)

    return {
        "asset": asset,
        "runtime_s": round(time.monotonic() - t0, 2),
        "x0_cache_meta": x0_meta,
        "adaptive_parity": adaptive_parity,
        "l3_direct_lifecycle_parity": l3_parity_res,
        "peers": peers_out,
        "streams": streams_out,
        "v15_cont_gate_25_5x": cont_gate_25,
        "v15_cont_gate_10_3x": cont_gate_10,
    }


def run_exit_revalidation(
    *,
    assets: tuple[str, ...] = SUPPORTED_ASSETS,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
    cache_dir: Path = RISK_REVAL_CACHE_DIR,
    include_cont_gate: bool = True,
) -> dict[str, Any]:
    """Run EXIT revalidation sequentially across assets."""
    t0 = time.monotonic()
    baseline = load_baseline_exit_report()
    out_assets: dict[str, Any] = {}
    for asset in assets:
        out_assets[asset] = evaluate_asset_exit_revalidation(
            asset,
            config=config,
            cache_dir=cache_dir,
            baseline_exit_report=baseline,
            include_cont_gate=include_cont_gate,
        )
    return {
        "runtime_s": round(time.monotonic() - t0, 2),
        "config": config.as_dict(),
        "assets": out_assets,
    }


__all__ = [
    "LEADING_19SHIFT_TARGETS",
    "TARGET_EXIT_MATRIX",
    "build_x0_12_24_cache_arrays",
    "ensure_x0_25_5x_cache",
    "evaluate_asset_exit_revalidation",
    "run_exit_revalidation",
]
