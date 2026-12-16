"""L2 contrasts, 19-shift ACTIVITY_MATCHED null repricing, L3 runner, X2 attribution,
2026 M1 drawdown decomposition, SOL mark-gap audit, and P1 V15-CONT gate diagnostic.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import numpy as np

from .._common import ZERO, ResearchError, exact
from .s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_FOLD_STARTS_MS,
    OOS_FOLD_YEARS,
    OOS_START_MS,
    STUB_2026_START_MS,
    V15_ACTION_TO_IDX,
    V15_PURGE_MS,
    X0_4H,
    X0_12H,
    X0_24H,
    X1_SPEC,
    X2_SPEC,
    X3_SPEC,
    EpisodeResult,
    ExitPolicySpec,
    V15AssetPath,
    V15ExecutionConfig,
    make_v15_path,
)
from .s2_v15_exec_kernel import (
    L3AccountResult,
    L3Signal,
    price_adaptive_episode_fast,
    price_x0_shared_48h,
    run_episode_lifecycle,
    run_l3_account,
    size_v15_entry,
)
from .s2_v15_exec_tape import ClockGrid4H, Tape5m, to_dec
from .s2_v15_exit_streams import StreamBundle, exit_spec_for_train_selected_x0

BLOCK_7D_MS = 7 * MS_DAY
BLOCK_14D_MS = 14 * MS_DAY

# Exact V1.5 19 intact full-day circular shifts: 4, 6, 8, ..., 40 UTC days
ACTIVITY_MATCH_SHIFTS_DAYS: tuple[int, ...] = tuple(range(4, 42, 2))
CLOCKS_PER_DAY = 6  # 24H / 4H

# Intact full-day OOS end (2026-04-29T00:00:00Z exclusive => 2026-01-01..2026-04-28 = 118 full UTC days,
# 7,284 OOS clocks total matching H6 common support with zero unresolved 48H tails)
OOS_FULL_DAY_END_EXCL_MS = int(datetime(2026, 4, 29, tzinfo=UTC).timestamp()) * 1000

EXIT_MANAGERS: tuple[str, ...] = ("X0@12H", "X0@24H", "X0_TRAIN_SEL", "X1", "X2", "X3")
ADAPTIVE_SPECS: dict[str, ExitPolicySpec] = {
    "X1": X1_SPEC,
    "X2": X2_SPEC,
    "X3": X3_SPEC,
}


# ---------------------------------------------------------------------------
# Contiguous-Block Cluster-Sandwich Inference (7d Primary + 14d Sensitivity)
# ---------------------------------------------------------------------------


def _block_se_single(times_ms: np.ndarray, values: np.ndarray, block_ms: int) -> tuple[int, float | None]:
    n = len(values)
    if n == 0:
        return 0, None
    mu = float(np.mean(values))
    block_ids = times_ms // block_ms
    _, inv = np.unique(block_ids, return_inverse=True)
    g = int(inv.max()) + 1
    if g <= 1:
        return g, None
    block_sums = np.bincount(inv, weights=values - mu)
    se = float(math.sqrt((g / (g - 1)) * float(np.dot(block_sums, block_sums))) / n)
    return g, se


def block_stats(times_ms: np.ndarray, values: np.ndarray) -> dict[str, Any]:
    """Mean and 7d (primary) + 14d (sensitivity) contiguous UTC block cluster-sandwich SEs."""
    n = int(len(values))
    if n == 0:
        return {
            "n": 0,
            "mean": None,
            "blocks_7d": 0,
            "se_7d": None,
            "t_7d": None,
            "blocks_14d": 0,
            "se_14d": None,
            "t_14d": None,
        }
    mu = float(np.mean(values))
    g7, se7 = _block_se_single(times_ms, values, BLOCK_7D_MS)
    g14, se14 = _block_se_single(times_ms, values, BLOCK_14D_MS)
    return {
        "n": n,
        "mean": mu,
        "blocks_7d": g7,
        "se_7d": se7,
        "t_7d": (mu / se7) if (se7 is not None and se7 > 0.0) else None,
        "blocks_14d": g14,
        "se_14d": se14,
        "t_14d": (mu / se14) if (se14 is not None and se14 > 0.0) else None,
    }


def _utc_year_array(times_ms: np.ndarray) -> np.ndarray:
    out = np.empty(len(times_ms), dtype=np.int32)
    for yr in (2022, 2023, 2024, 2025, 2026):
        lo = int(datetime(yr, 1, 1, tzinfo=UTC).timestamp()) * 1000
        hi = int(datetime(yr + 1, 1, 1, tzinfo=UTC).timestamp()) * 1000
        out[(times_ms >= lo) & (times_ms < hi)] = yr
    return out


# ---------------------------------------------------------------------------
# Adaptive Manager (X1/X2/X3) Outcome Table Builder + Native Lifecycle Parity
# ---------------------------------------------------------------------------


def _assert_adaptive_parity(fast: EpisodeResult, direct: EpisodeResult, *, ctx: str) -> None:
    for field in (
        "feasible",
        "filled",
        "stopped",
        "unresolved_tail",
        "mark_gap_exposed",
        "unsupported_reason",
        "exit_reason",
        "budget",
        "planned_qty",
        "filled_qty",
        "entry_vwap",
        "stop",
        "first_fill_ms",
        "resolution_ms",
        "blocked_slots",
        "gross_usdt",
        "fees_usdt",
        "impact_usdt",
        "funding_usdt",
        "net_usdt",
        "gross_r",
        "net_r",
        "x2_diag",
    ):
        vf, vd = getattr(fast, field), getattr(direct, field)
        if vf != vd:
            raise ResearchError(f"Adaptive parity mismatch ({ctx}) on {field}: fast={vf!r} != direct={vd!r}")


@exact
def build_adaptive_outcomes(
    tape: Tape5m,
    grid: ClockGrid4H,
    needed_pairs: set[tuple[int, int]],
    *,
    config: V15ExecutionConfig | None = None,
    parity_samples_per_manager: int = 12,
) -> tuple[dict[str, dict[str, dict[tuple[int, int], EpisodeResult]]], dict[str, Any]]:
    """Price X1, X2, X3 on all needed ``(row_idx, side)`` under BASE & identical-ticket ADVERSE.

    Verifies bit-for-bit Decimal parity against direct ``run_episode_lifecycle`` on sampled pairs.
    Returns ``(outcomes[manager][cost_name][(row_idx, side)], parity_report)``.
    """
    cfg = config or V15ExecutionConfig()
    path_base = make_v15_path(tape.asset, cost=BASE_PROXY_COST, config=cfg)
    path_adv = make_v15_path(tape.asset, cost=ADVERSE_PROXY_COST, config=cfg)

    sorted_pairs = sorted(needed_pairs)
    n_pairs = len(sorted_pairs)
    parity_idx: set[int] = set()
    if n_pairs > 0 and parity_samples_per_manager > 0:
        step = max(1, n_pairs // parity_samples_per_manager)
        for p_i in range(0, n_pairs, step):
            parity_idx.add(p_i)
        parity_idx.add(n_pairs - 1)

    outcomes: dict[str, dict[str, dict[tuple[int, int], EpisodeResult]]] = {
        m: {"BASE_PROXY": {}, "ADVERSE_PROXY": {}} for m in ("X1", "X2", "X3")
    }
    parity_counts: dict[str, int] = {"X1": 0, "X2": 0, "X3": 0}

    for idx_p, (row, side) in enumerate(sorted_pairs):
        i = int(grid.bar_idx[row])
        t_ms = int(grid.time[row])
        atr_d = grid.atr_4h_dec[row]
        sig_close = grid.prior_close_dec[row]
        ch_hi = grid.ch12_high_dec[row]
        ch_lo = grid.ch12_low_dec[row]
        sig_mark = tape.mark_price(i - 1, "close", allow_perp_proxy=False)

        stop_px, qty, _budget, rej = size_v15_entry(
            asset=tape.asset,
            decision_ms=t_ms,
            perp_close=sig_close,
            mark_close=sig_mark,
            atr_4h=atr_d,
            side=side,
            nav=cfg.initial_cash,
            path=path_base,
        )
        ticket = (stop_px, qty) if (rej is None and stop_px is not None and qty > ZERO) else None
        do_parity = idx_p in parity_idx

        for m_name, spec in ADAPTIVE_SPECS.items():
            rb = price_adaptive_episode_fast(
                tape,
                bar_idx=i,
                side=side,
                atr_4h=atr_d,
                exit_spec=spec,
                path=path_base,
                ch12_high=ch_hi,
                ch12_low=ch_lo,
                ticket_override=ticket,
                strict_mark_gap_unsupported=True,
            )
            ra = price_adaptive_episode_fast(
                tape,
                bar_idx=i,
                side=side,
                atr_4h=atr_d,
                exit_spec=spec,
                path=path_adv,
                ch12_high=ch_hi,
                ch12_low=ch_lo,
                ticket_override=ticket,
                strict_mark_gap_unsupported=True,
            )
            if do_parity:
                db = run_episode_lifecycle(
                    tape,
                    bar_idx=i,
                    side=side,
                    atr_4h=atr_d,
                    exit_spec=spec,
                    path=path_base,
                    ch12_high=ch_hi,
                    ch12_low=ch_lo,
                    ticket_override=ticket,
                    strict_mark_gap_unsupported=True,
                )
                _assert_adaptive_parity(rb, db, ctx=f"{tape.asset}@{t_ms}:{m_name}:s={side}:BASE")
                da = run_episode_lifecycle(
                    tape,
                    bar_idx=i,
                    side=side,
                    atr_4h=atr_d,
                    exit_spec=spec,
                    path=path_adv,
                    ch12_high=ch_hi,
                    ch12_low=ch_lo,
                    ticket_override=ticket,
                    strict_mark_gap_unsupported=True,
                )
                _assert_adaptive_parity(ra, da, ctx=f"{tape.asset}@{t_ms}:{m_name}:s={side}:ADVERSE")
                parity_counts[m_name] += 2

            outcomes[m_name]["BASE_PROXY"][(row, side)] = rb
            outcomes[m_name]["ADVERSE_PROXY"][(row, side)] = ra

    return outcomes, {
        "unique_pairs_priced": n_pairs,
        "parity_checked_by_manager": parity_counts,
        "all_passed": True,
        "mismatches": 0,
    }


def _lookup_r(
    row: int,
    side: int,
    manager: str,
    cost_name: str,
    *,
    x0_arrays: Mapping[str, np.ndarray],
    adaptive_outcomes: Mapping[str, Mapping[str, Mapping[tuple[int, int], EpisodeResult]]],
    train_sel_h: int = 12,
) -> float | None:
    """Return realized net R (0.0 for FLAT/nonfill) or None if unsupported (mark gap / tail)."""
    if side == 0:
        return 0.0
    eff_mgr = f"X0@{train_sel_h}H" if manager == "X0_TRAIN_SEL" else manager
    if eff_mgr in ("X0@12H", "X0@24H"):
        h = 12 if eff_mgr == "X0@12H" else 24
        act_name = f"{'LONG' if side == 1 else 'SHORT'}_{h}H"
        col = V15_ACTION_TO_IDX[act_name]
        arr = x0_arrays["base_net_r"] if cost_name == "BASE_PROXY" else x0_arrays["adverse_net_r"]
        val = float(arr[row, col])
        return val if math.isfinite(val) else None
    ep = adaptive_outcomes[eff_mgr][cost_name].get((row, side))
    if ep is None or ep.unsupported_reason is not None:
        return None
    return float(ep.net_r)


# ---------------------------------------------------------------------------
# 19-Shift Intact Full-Day Circular ACTIVITY_MATCHED Null (Retrospective L2 Only)
# ---------------------------------------------------------------------------


def collect_needed_adaptive_pairs(
    grid: ClockGrid4H,
    streams: Mapping[str, np.ndarray],
    oos_full_day_mask: np.ndarray,
    *,
    shifts_days: Sequence[int] = ACTIVITY_MATCH_SHIFTS_DAYS,
) -> set[tuple[int, int]]:
    """Collect the exact union of ``(row_idx, side)`` needed for candidate streams + all 19 shifts."""
    years = _utc_year_array(grid.time)
    needed: set[tuple[int, int]] = set()

    # Pre-index OOS intact full-day rows per fold year
    fold_rows: dict[int, np.ndarray] = {}
    for yr in OOS_FOLD_YEARS:
        fold_rows[yr] = np.flatnonzero(oos_full_day_mask & (years == yr))

    for sid, s_arr in streams.items():
        if sid == "MOMENTUM_24H":
            # Momentum only uses X0@12H (already in X0 cache) unless evaluated as peer for BTC H5
            if grid.asset != "BTCUSDT":
                continue
        for yr, rows_yr in fold_rows.items():
            m = len(rows_yr)
            if m == 0:
                continue
            sides_yr = s_arr[rows_yr]
            active_local = np.flatnonzero(sides_yr != 0)
            for loc in active_local.tolist():
                side = int(sides_yr[loc])
                # Candidate origin itself
                needed.add((int(rows_yr[loc]), side))
                # All 19 intact full-day circular shift destinations
                for d in shifts_days:
                    dst_loc = (loc + d * CLOCKS_PER_DAY) % m
                    needed.add((int(rows_yr[dst_loc]), side))
    return needed


def evaluate_19shift_null(
    grid: ClockGrid4H,
    sides: np.ndarray,
    manager: str,
    cost_name: str,
    *,
    oos_full_day_mask: np.ndarray,
    x0_arrays: Mapping[str, np.ndarray],
    adaptive_outcomes: Mapping[str, Mapping[str, Mapping[tuple[int, int], EpisodeResult]]],
    train_sel_by_year: Mapping[int, int],
    shifts_days: Sequence[int] = ACTIVITY_MATCH_SHIFTS_DAYS,
) -> dict[str, Any]:
    """Retrospective L2 19-shift intact full-day circular ACTIVITY_MATCHED null control.

    Rotates complete intents ``(side, manager, cap)`` including flats by ``4, 6, ..., 40``
    UTC days within each OOS fold on intact full-day grids, rebuilding destination anchors
    and management at every destination clock.
    """
    years = _utc_year_array(grid.time)
    n_shifts = len(shifts_days)

    common_times: list[int] = []
    cand_vals: list[float] = []
    null_mean_vals: list[float] = []
    paired_diffs: list[float] = []
    shift_matrix_rows: list[list[float]] = []

    total_oos_clocks = 0
    excluded_cand = 0
    excluded_shift = 0
    cand_settle_active = 0
    cand_active_total = 0
    null_settle_active = 0
    null_active_total = 0

    for yr in OOS_FOLD_YEARS:
        rows_yr = np.flatnonzero(oos_full_day_mask & (years == yr))
        m = len(rows_yr)
        if m == 0:
            continue
        if m % CLOCKS_PER_DAY != 0:
            raise ResearchError(f"Fold {yr} grid ({m} clocks) is not an intact full-day multiple of 6")
        total_oos_clocks += m
        h_yr = train_sel_by_year.get(yr, 12)
        sides_yr = sides[rows_yr]

        for loc in range(m):
            row_dst = int(rows_yr[loc])
            t_dst = int(grid.time[row_dst])
            is_settle = ((t_dst // MS_1H) % 24) in (0, 8, 16)
            s_cand = int(sides_yr[loc])
            vc = _lookup_r(
                row_dst,
                s_cand,
                manager,
                cost_name,
                x0_arrays=x0_arrays,
                adaptive_outcomes=adaptive_outcomes,
                train_sel_h=h_yr,
            )
            if vc is None:
                excluded_cand += 1
                continue

            sh_vals: list[float] = []
            sh_ok = True
            sh_act_here = 0
            for d in shifts_days:
                src_loc = (loc - d * CLOCKS_PER_DAY) % m
                s_sh = int(sides_yr[src_loc])
                vsh = _lookup_r(
                    row_dst,
                    s_sh,
                    manager,
                    cost_name,
                    x0_arrays=x0_arrays,
                    adaptive_outcomes=adaptive_outcomes,
                    train_sel_h=h_yr,
                )
                if vsh is None:
                    sh_ok = False
                    break
                sh_vals.append(vsh)
                if s_sh != 0:
                    sh_act_here += 1

            if not sh_ok:
                excluded_shift += 1
                continue

            nm = sum(sh_vals) / n_shifts
            common_times.append(t_dst)
            cand_vals.append(vc)
            null_mean_vals.append(nm)
            paired_diffs.append(vc - nm)
            shift_matrix_rows.append(sh_vals)

            if s_cand != 0:
                cand_active_total += 1
                if is_settle:
                    cand_settle_active += 1
            null_active_total += sh_act_here
            if is_settle:
                null_settle_active += sh_act_here

    t_arr = np.asarray(common_times, dtype=np.int64)
    c_arr = np.asarray(cand_vals, dtype=np.float64)
    n_arr = np.asarray(null_mean_vals, dtype=np.float64)
    d_arr = np.asarray(paired_diffs, dtype=np.float64)
    st_diff = block_stats(t_arr, d_arr)
    st_cand = block_stats(t_arr, c_arr)

    if shift_matrix_rows:
        sm = np.asarray(shift_matrix_rows, dtype=np.float64)
        shift_means = [float(x) for x in sm.mean(axis=0).tolist()]
        cand_mean = float(c_arr.mean())
        null_mean = float(n_arr.mean())
        beats_n = sum(1 for x in shift_means if cand_mean > x)
        # Rank 1 = highest among 20 (cand + 19 shifts)
        rank_of_20 = 1 + sum(1 for x in shift_means if x > cand_mean)
        null_min = min(shift_means)
        null_med = float(np.median(shift_means))
        null_max = max(shift_means)
    else:
        shift_means = []
        cand_mean = None
        null_mean = None
        beats_n = 0
        rank_of_20 = None
        null_min = null_med = null_max = None

    return {
        "total_oos_clocks": total_oos_clocks,
        "common_support_n": len(common_times),
        "exclusions_n": total_oos_clocks - len(common_times),
        "excluded_cand_unsupported": excluded_cand,
        "excluded_shift_unsupported": excluded_shift,
        "shifts_days": list(shifts_days),
        "funding_phase_balance": {
            "cand_active_clocks": cand_active_total,
            "cand_settlement_00_08_16_share": (
                cand_settle_active / cand_active_total if cand_active_total else None
            ),
            "null_mean_active_clocks": null_active_total / n_shifts,
            "null_settlement_00_08_16_share": (
                null_settle_active / null_active_total if null_active_total else None
            ),
        },
        "cand_mean_r": cand_mean,
        "cand_se_7d": st_cand["se_7d"],
        "cand_t_7d": st_cand["t_7d"],
        "null_mean_r": null_mean,
        "null_min_r": null_min,
        "null_median_r": null_med,
        "null_max_r": null_max,
        "null_shift_means": shift_means,
        "cand_rank_of_20": rank_of_20,
        "beats_shifts_of_19": beats_n,
        "paired_lift_r": st_diff["mean"],
        "se_7d": st_diff["se_7d"],
        "t_7d": st_diff["t_7d"],
        "se_14d": st_diff["se_14d"],
        "t_14d": st_diff["t_14d"],
        "blocks_7d": st_diff["blocks_7d"],
        "blocks_14d": st_diff["blocks_14d"],
    }


# ---------------------------------------------------------------------------
# Paired L2 Series Helper & Interaction Attribution
# ---------------------------------------------------------------------------


def _stream_manager_r_vector(
    grid: ClockGrid4H,
    sides: np.ndarray,
    manager: str,
    cost_name: str,
    *,
    indices: np.ndarray,
    x0_arrays: Mapping[str, np.ndarray],
    adaptive_outcomes: Mapping[str, Mapping[str, Mapping[tuple[int, int], EpisodeResult]]],
    train_sel_by_year: Mapping[int, int],
) -> np.ndarray:
    years = _utc_year_array(grid.time)
    out = np.full(len(indices), np.nan, dtype=np.float64)
    for k, row in enumerate(indices.tolist()):
        v = _lookup_r(
            row,
            int(sides[row]),
            manager,
            cost_name,
            x0_arrays=x0_arrays,
            adaptive_outcomes=adaptive_outcomes,
            train_sel_h=train_sel_by_year.get(int(years[row]), 12),
        )
        if v is not None:
            out[k] = v
    return out


def summarize_x2_attribution(
    grid: ClockGrid4H,
    sides: np.ndarray,
    oos_indices: np.ndarray,
    x2_outcomes_base: Mapping[tuple[int, int], EpisodeResult],
) -> dict[str, Any]:
    """Detailed X2 attribution: triggers, skips by reason, partial fills, runner exits & VWAP slippage."""
    intended = 0
    supported = 0
    filled = 0
    settled = 0
    projected = 0
    skip_counts: Counter[str] = Counter()
    partial_triggered = 0
    partial_filled = 0
    stopped_before_partial = 0
    time_exit_before_partial = 0
    runner_armed = 0
    runner_exit_counts: Counter[str] = Counter()
    all_runner_slip_bps: list[float] = []
    floor_runner_slip_bps: list[float] = []
    trigger_slip_bps: list[float] = []
    net_r_triggered: list[float] = []
    net_r_skipped: list[float] = []
    net_r_untriggered: list[float] = []

    for row in oos_indices.tolist():
        s = int(sides[row])
        if s == 0:
            continue
        intended += 1
        ep = x2_outcomes_base.get((row, s))
        if ep is None or ep.unsupported_reason is not None:
            continue
        supported += 1
        if not ep.filled:
            continue
        filled += 1
        d = ep.x2_diag
        if d is None:
            continue
        if d.settled_qty > ZERO:
            settled += 1
        if d.projected:
            projected += 1
        if d.skip_reason is not None:
            skip_counts[d.skip_reason] += 1
            net_r_skipped.append(float(ep.net_r))
            continue
        if d.partial_triggered:
            partial_triggered += 1
            net_r_triggered.append(float(ep.net_r))
            if d.partial_filled_qty > ZERO:
                partial_filled += 1
            if d.runner_armed:
                runner_armed += 1
                runner_exit_counts[d.runner_exit_reason or "UNKNOWN"] += 1
                if d.runner_vwap_slippage_bps is not None:
                    sv = float(d.runner_vwap_slippage_bps)
                    all_runner_slip_bps.append(sv)
                    if d.runner_exit_reason in ("RUNNER_FLOOR", "RUNNER_BOTH"):
                        floor_runner_slip_bps.append(sv)
                if d.runner_trigger_slippage_bps is not None:
                    trigger_slip_bps.append(float(d.runner_trigger_slippage_bps))
        else:
            net_r_untriggered.append(float(ep.net_r))
            if ep.stopped:
                stopped_before_partial += 1
            elif ep.exit_reason == "TIME":
                time_exit_before_partial += 1

    return {
        "intended_active": intended,
        "supported_active": supported,
        "filled": filled,
        "settled": settled,
        "projected_count": projected,
        "projected_rate_of_settled": (projected / settled) if settled else None,
        "skip_total": int(sum(skip_counts.values())),
        "skip_by_reason": dict(skip_counts),
        "partial_triggered": partial_triggered,
        "partial_trigger_rate_of_eligible": (
            partial_triggered / (settled - sum(skip_counts.values()))
            if (settled - sum(skip_counts.values())) > 0
            else None
        ),
        "partial_filled": partial_filled,
        "stopped_before_partial": stopped_before_partial,
        "time_exit_before_partial": time_exit_before_partial,
        "runner_armed": runner_armed,
        "runner_exits_by_reason": dict(runner_exit_counts),
        "runner_vwap_slippage_all_bps": {
            "n": len(all_runner_slip_bps),
            "mean": float(np.mean(all_runner_slip_bps)) if all_runner_slip_bps else None,
            "median": float(np.median(all_runner_slip_bps)) if all_runner_slip_bps else None,
        },
        "runner_vwap_slippage_floor_exits_bps": {
            "n": len(floor_runner_slip_bps),
            "mean": float(np.mean(floor_runner_slip_bps)) if floor_runner_slip_bps else None,
            "median": float(np.median(floor_runner_slip_bps)) if floor_runner_slip_bps else None,
            "p90": float(np.quantile(floor_runner_slip_bps, 0.90)) if floor_runner_slip_bps else None,
        },
        "runner_trigger_to_open_slippage_bps": {
            "n": len(trigger_slip_bps),
            "mean": float(np.mean(trigger_slip_bps)) if trigger_slip_bps else None,
            "median": float(np.median(trigger_slip_bps)) if trigger_slip_bps else None,
        },
        "mean_net_r_partial_triggered": float(np.mean(net_r_triggered)) if net_r_triggered else None,
        "mean_net_r_skipped": float(np.mean(net_r_skipped)) if net_r_skipped else None,
        "mean_net_r_untriggered": float(np.mean(net_r_untriggered)) if net_r_untriggered else None,
    }


# ---------------------------------------------------------------------------
# L3 Leave-Best-Week-Out Comparison Helper
# ---------------------------------------------------------------------------


def leave_best_week_out_lead(
    cand_wk: Mapping[int, float], peer_wk: Mapping[int, float]
) -> dict[str, Any]:
    """Compute paired weekly L3 return lead and leave-best-week-out lead."""
    common_wks = sorted(set(cand_wk) & set(peer_wk))
    if not common_wks:
        return {"weeks": 0, "full_lead": 0.0, "lbwo_lead": 0.0, "best_week_id": None, "best_week_diff": 0.0}
    diffs = {w: cand_wk[w] - peer_wk[w] for w in common_wks}
    best_w = max(common_wks, key=lambda w: diffs[w])

    c_full = 1.0
    p_full = 1.0
    c_lbwo = 1.0
    p_lbwo = 1.0
    for w in common_wks:
        c_full *= 1.0 + cand_wk[w]
        p_full *= 1.0 + peer_wk[w]
        if w != best_w:
            c_lbwo *= 1.0 + cand_wk[w]
            p_lbwo *= 1.0 + peer_wk[w]

    return {
        "weeks": len(common_wks),
        "full_return_lead": (c_full - 1.0) - (p_full - 1.0),
        "lbwo_return_lead": (c_lbwo - 1.0) - (p_lbwo - 1.0),
        "best_week_id": int(best_w),
        "best_week_diff": float(diffs[best_w]),
    }


# ---------------------------------------------------------------------------
# 2026 Jan–Apr M1 Drawdown Decomposition (Zero Stub-Specific Tuning)
# ---------------------------------------------------------------------------


def _kitagawa_decompose(
    groups_pre: Sequence[str],
    vals_pre: Sequence[float],
    groups_stub: Sequence[str],
    vals_stub: Sequence[float],
) -> dict[str, Any]:
    """Exact additive Oaxaca/Kitagawa mix vs within-regime deterioration decomposition."""
    n_pre = len(vals_pre)
    n_stub = len(vals_stub)
    if n_pre == 0 or n_stub == 0:
        return {"supported": False}
    all_g = sorted(set(groups_pre) | set(groups_stub))
    by_pre: dict[str, list[float]] = defaultdict(list)
    by_stub: dict[str, list[float]] = defaultdict(list)
    for g, v in zip(groups_pre, vals_pre, strict=True):
        by_pre[g].append(v)
    for g, v in zip(groups_stub, vals_stub, strict=True):
        by_stub[g].append(v)

    mean_pre = float(np.mean(vals_pre))
    mean_stub = float(np.mean(vals_stub))
    total_diff = mean_stub - mean_pre

    mix_eff = 0.0
    within_eff = 0.0
    inter_eff = 0.0
    cells: dict[str, Any] = {}
    for g in all_g:
        vp = by_pre.get(g, [])
        vs = by_stub.get(g, [])
        p0 = len(vp) / n_pre
        p1 = len(vs) / n_stub
        mu0 = float(np.mean(vp)) if vp else 0.0
        mu1 = float(np.mean(vs)) if vs else 0.0
        mix_g = (p1 - p0) * mu0
        within_g = p0 * (mu1 - mu0)
        inter_g = (p1 - p0) * (mu1 - mu0)
        mix_eff += mix_g
        within_eff += within_g
        inter_eff += inter_g
        cells[g] = {
            "pre_n": len(vp),
            "pre_share": p0,
            "pre_mean_r": mu0 if vp else None,
            "stub_n": len(vs),
            "stub_share": p1,
            "stub_mean_r": mu1 if vs else None,
            "delta_mean_r": (mu1 - mu0) if (vp and vs) else None,
        }

    return {
        "supported": True,
        "pre_2023_2025_mean_r": mean_pre,
        "stub_2026_mean_r": mean_stub,
        "total_change_r": total_diff,
        "mix_effect_r": mix_eff,
        "within_regime_effect_r": within_eff,
        "interaction_effect_r": inter_eff,
        "cells": cells,
    }


def decompose_2026_m1_drawdown(
    grid: ClockGrid4H,
    bundle: StreamBundle,
    x0_arrays: Mapping[str, np.ndarray],
    l3_results_base: Mapping[str, L3AccountResult],
    oos_full_day_mask: np.ndarray,
) -> dict[str, Any]:
    """Decompose Jan–Apr 2026 M1 drawdown (mix vs within-regime, side, failed breakouts, stops, friction, displacement)."""
    t_arr = grid.time
    vol_24h = bundle.trailing_24h_vol

    # Strictly pre-2026 training median volatility (zero stub peeking!)
    pre_2026_mask = (t_arr >= OOS_START_MS) & (t_arr < STUB_2026_START_MS) & np.isfinite(vol_24h)
    vol_med = float(np.median(vol_24h[pre_2026_mask])) if pre_2026_mask.any() else None

    pre_mask = oos_full_day_mask & (t_arr >= OOS_START_MS) & (t_arr < STUB_2026_START_MS)
    stub_mask = oos_full_day_mask & (t_arr >= STUB_2026_START_MS)

    out: dict[str, Any] = {
        "pre_2026_vol_24h_median": vol_med,
        "streams": {},
    }

    for sid in ("M1_COMP_BO_GV", "M1_COMP_BO_Q40", "M1_PEER_UNCOND_BO"):
        sides = bundle.streams[sid]
        stream_out: dict[str, Any] = {}
        for h in (12, 24):
            hk = f"X0@{h}H"
            l_col = V15_ACTION_TO_IDX[f"LONG_{h}H"]
            s_col = V15_ACTION_TO_IDX[f"SHORT_{h}H"]
            l4_col = V15_ACTION_TO_IDX["LONG_4H"]
            s4_col = V15_ACTION_TO_IDX["SHORT_4H"]

            def _extract_period(pmask: np.ndarray):
                rows = np.flatnonzero(pmask & (sides != 0))
                net_r_l: list[float] = []
                adv_r_l: list[float] = []
                gross_r_l: list[float] = []
                fric_r_l: list[float] = []
                stopped_l: list[bool] = []
                failed_4h_l: list[bool] = []
                side_grp: list[str] = []
                vol_side_grp: list[str] = []
                by_side_r: dict[str, list[float]] = {"LONG": [], "SHORT": []}
                row_to_r: dict[int, float] = {}

                for r_i in rows.tolist():
                    sd = int(sides[r_i])
                    col = l_col if sd == 1 else s_col
                    col4 = l4_col if sd == 1 else s4_col
                    nr = float(x0_arrays["base_net_r"][r_i, col])
                    ar = float(x0_arrays["adverse_net_r"][r_i, col])
                    gr = float(x0_arrays["base_gross_r"][r_i, col])
                    g4 = float(x0_arrays["base_gross_r"][r_i, col4])
                    if not (math.isfinite(nr) and math.isfinite(ar) and math.isfinite(gr)):
                        continue
                    net_r_l.append(nr)
                    adv_r_l.append(ar)
                    gross_r_l.append(gr)
                    fric_r_l.append(gr - nr)  # fees + impact - funding drag
                    stopped_l.append(bool(x0_arrays["stopped"][r_i, col]))
                    failed_4h_l.append(bool(math.isfinite(g4) and g4 <= 0.0))
                    s_lbl = "LONG" if sd == 1 else "SHORT"
                    v_lbl = (
                        "HIGH_VOL"
                        if (vol_med is not None and math.isfinite(vol_24h[r_i]) and vol_24h[r_i] >= vol_med)
                        else "LOW_VOL"
                    )
                    side_grp.append(s_lbl)
                    vol_side_grp.append(f"{v_lbl}_{s_lbl}")
                    by_side_r[s_lbl].append(nr)
                    row_to_r[int(t_arr[r_i])] = nr

                n_tr = len(net_r_l)
                return {
                    "n": n_tr,
                    "mean_net_r": float(np.mean(net_r_l)) if n_tr else None,
                    "sum_net_r": float(np.sum(net_r_l)) if n_tr else 0.0,
                    "mean_adverse_r": float(np.mean(adv_r_l)) if n_tr else None,
                    "mean_gross_r": float(np.mean(gross_r_l)) if n_tr else None,
                    "mean_friction_plus_funding_drag_r": float(np.mean(fric_r_l)) if n_tr else None,
                    "stop_rate": float(np.mean(stopped_l)) if n_tr else None,
                    "failed_breakout_4h_rate": float(np.mean(failed_4h_l)) if n_tr else None,
                    "win_rate": float(np.mean([x > 0.0 for x in net_r_l])) if n_tr else None,
                    "by_side": {
                        sl: {
                            "n": len(vs),
                            "mean_net_r": float(np.mean(vs)) if vs else None,
                            "sum_net_r": float(np.sum(vs)) if vs else 0.0,
                        }
                        for sl, vs in by_side_r.items()
                    },
                    "_raw": (side_grp, vol_side_grp, net_r_l, row_to_r),
                }

            p_pre = _extract_period(pre_mask)
            p_stub = _extract_period(stub_mask)
            sg0, vsg0, nr0, map0 = p_pre.pop("_raw")
            sg1, vsg1, nr1, map1 = p_stub.pop("_raw")

            # L3 displacement decomposition for this stream @ h
            l3_key = f"{sid}:{hk}"
            l3_disp: dict[str, Any] = {}
            l3_acc = l3_results_base.get(l3_key)
            if l3_acc is not None:
                for p_name, t_lo, t_hi, r_map in (
                    ("pre_2023_2025", OOS_START_MS, STUB_2026_START_MS, map0),
                    ("stub_2026", STUB_2026_START_MS, DEV_CUTOFF_MS, map1),
                ):
                    adm = [tr for tr in l3_acc.trades if t_lo <= tr.decision_ms < t_hi and tr.filled]
                    disp = [ms for ms in l3_acc.displaced_ms if t_lo <= ms < t_hi]
                    disp_l2_r = [r_map[ms] for ms in disp if ms in r_map]
                    adm_l2_r = [r_map[tr.decision_ms] for tr in adm if tr.decision_ms in r_map]
                    l3_disp[p_name] = {
                        "admitted_filled": len(adm),
                        "displaced": len(disp),
                        "l3_sum_net_usdt": float(sum((tr.net_usdt for tr in adm), ZERO)),
                        "admitted_mean_l2_r": float(np.mean(adm_l2_r)) if adm_l2_r else None,
                        "displaced_mean_l2_r": float(np.mean(disp_l2_r)) if disp_l2_r else None,
                    }

            stream_out[hk] = {
                "pre_2023_2025": p_pre,
                "stub_2026": p_stub,
                "kitagawa_by_side": _kitagawa_decompose(sg0, nr0, sg1, nr1),
                "kitagawa_by_vol_x_side": _kitagawa_decompose(vsg0, nr0, vsg1, nr1),
                "l3_displacement": l3_disp,
            }
        out["streams"][sid] = stream_out
    return out


# ---------------------------------------------------------------------------
# SOL Nov 2023 Mark-Gap Audit & Impact Disclosure
# ---------------------------------------------------------------------------


def audit_mark_gap_exposure(
    asset: str,
    tape: Tape5m,
    grid: ClockGrid4H,
    bundle: StreamBundle,
    x0_arrays: Mapping[str, np.ndarray],
    l3_by_cost: Mapping[str, Mapping[str, L3AccountResult]],
) -> dict[str, Any]:
    """Explicitly audit and disclose mark-gap exposure across L2 and L3 (critical for SOL Nov 2023)."""
    gap_windows = [
        {
            "open_ms": lo,
            "close_ms": hi,
            "open_utc": datetime.fromtimestamp(lo / 1000, UTC).isoformat(),
            "close_utc": datetime.fromtimestamp(hi / 1000, UTC).isoformat(),
            "bars_5m": (hi - lo) // MS_5M,
        }
        for lo, hi in tape.mark_gap_windows()
    ]
    oos_mask = (grid.time >= OOS_START_MS) & (grid.time < OOS_FULL_DAY_END_EXCL_MS)
    gap_flag = x0_arrays["mark_gap_flag"]
    oos_gap_clocks = int((oos_mask & gap_flag).sum())

    # L2 unsupported count per horizon on OOS
    l2_excl_by_h: dict[str, int] = {}
    for h in (4, 12, 24, 48):
        col = V15_ACTION_TO_IDX[f"LONG_{h}H"]
        l2_excl_by_h[f"{h}H"] = int((oos_mask & ~np.isfinite(x0_arrays["base_net_r"][:, col])).sum())

    # Active stream clocks touching mark gap on OOS (for 24H)
    col24 = V15_ACTION_TO_IDX["LONG_24H"]
    gap24_oos = oos_mask & ~np.isfinite(x0_arrays["base_net_r"][:, col24])
    stream_gap_hits = {
        sid: int(((s_arr != 0) & gap24_oos).sum()) for sid, s_arr in bundle.streams.items()
    }

    # L3 exposed trades across all accounts & cost profiles
    l3_exposed: list[dict[str, Any]] = []
    for cost_name, acc_map in l3_by_cost.items():
        for pol_key, res in acc_map.items():
            if res.mark_gap_exposed_trades:
                net_pnl = res.metrics["net_pnl_usdt"]
                gap_pnl = res.metrics["mark_gap_exposed_net_usdt"]
                init_nav = res.metrics["initial_nav"]
                l3_exposed.append(
                    {
                        "policy": pol_key,
                        "cost_name": cost_name,
                        "exposed_count": len(res.mark_gap_exposed_trades),
                        "exposed_trades": [
                            {
                                "decision_ms": tr.decision_ms,
                                "decision_utc": datetime.fromtimestamp(tr.decision_ms / 1000, UTC).isoformat(),
                                "side": tr.side,
                                "exit_reason": tr.exit_reason,
                                "net_usdt": float(tr.net_usdt),
                                "net_r": float(tr.net_r),
                            }
                            for tr in res.mark_gap_exposed_trades
                        ],
                        "net_return_with_gap_trades": net_pnl / init_nav,
                        "approx_return_ex_gap_trades": (net_pnl - gap_pnl) / init_nav,
                        "gap_pnl_usdt": gap_pnl,
                    }
                )

    return {
        "asset": asset,
        "mark_gap_windows": gap_windows,
        "oos_48h_mark_gap_clocks": oos_gap_clocks,
        "oos_l2_unsupported_by_horizon": l2_excl_by_h,
        "oos_active_stream_24h_gap_hits": stream_gap_hits,
        "l3_accounts_with_exposure": len(l3_exposed),
        "l3_exposure_details": l3_exposed,
    }


# ---------------------------------------------------------------------------
# P1 V15-CONT Gate Diagnostic: Mature Training age x sign(open_R) Buckets
# ---------------------------------------------------------------------------


@exact
def compute_v15_cont_gate_diagnostic(
    tape: Tape5m,
    grid: ClockGrid4H,
    bundle: StreamBundle,
    *,
    config: V15ExecutionConfig | None = None,
) -> dict[str, Any]:
    """Compute mature training-only ``age x sign(open_R)`` one-step continuation bucket means & SEs.

    Follows Q4 of S2_HYBRID_ML_PLAN.md / ADJUDICATION_V15.md strictly:
      - Hard-stop-only shadow paths to 24H via exact X0@{4, 8, 12, 16, 20, 24}H checkpoints.
      - At each age in {4, 8, 12, 16, 20}H with live unstopped exposure, compute:
          open_R = (marked_nav_at_cp - cash0) / original_budget
          dV_raw = net_r(age + 4H) - net_r(age)
          dB = blocked_slots(age + 4H) - blocked_slots(age)
          dV = dV_raw - rho * dB
        where rho = max(0, total_net_R / scheduled_clocks) from single-slot 12H momentum peer
        strictly inside the mature training window!
      - Checks whether mature training buckets exhibit BOTH a positive mean > +1 SE AND a
        negative mean < -1 SE (the P1 gate for launching PKG-R22-V15-CONT).
    """
    cfg = config or V15ExecutionConfig()
    path_base = make_v15_path(tape.asset, cost=BASE_PROXY_COST, config=cfg)
    path_adv = make_v15_path(tape.asset, cost=ADVERSE_PROXY_COST, config=cfg)
    horizons_q4 = (4, 8, 12, 16, 20, 24)
    ages = (4, 8, 12, 16, 20)

    # Full mature training window strictly before final 2026-stub fold (< 2026-01-01 - PURGE),
    # plus per-fold rho logging across 2023/2024/2025/2026!
    t_arr = grid.time
    mom_sides = bundle.streams["MOMENTUM_24H"]

    rho_by_fold: dict[str, dict[str, Any]] = {}
    for yr, bnd in zip(OOS_FOLD_YEARS, OOS_FOLD_STARTS_MS, strict=True):
        # Single-slot 12H momentum peer strictly inside mature training [2022-01-01, bnd - PURGE)
        train_end_ms = bnd - V15_PURGE_MS
        train_rows = np.flatnonzero((t_arr >= int(t_arr[0])) & (t_arr < train_end_ms))
        sigs = [
            L3Signal(
                decision_ms=int(t_arr[r]),
                bar_idx=int(grid.bar_idx[r]),
                side=int(mom_sides[r]),
                exit_spec=X0_12H,
                atr_4h=grid.atr_4h_dec[r],
            )
            for r in train_rows.tolist()
            if int(mom_sides[r]) != 0 and grid.atr_4h_dec[r] is not None
        ]
        l3_mom = run_l3_account(
            tape,
            sigs,
            path_base,
            policy_name=f"mom12_train_{yr}",
            start_ms=int(t_arr[0]),
            end_exclusive_ms=train_end_ms,
        )
        total_net_r = float(sum((tr.net_r for tr in l3_mom.trades if tr.filled), ZERO))
        sched_n = len(train_rows)
        rho_val = max(0.0, total_net_r / sched_n) if sched_n > 0 else 0.0
        rho_by_fold[str(yr)] = {
            "train_end_ms": train_end_ms,
            "scheduled_clocks": sched_n,
            "mom12_filled_trades": l3_mom.metrics["filled_trades"],
            "mom12_total_net_r": total_net_r,
            "rho": rho_val,
            "rho_is_zero": bool(rho_val == 0.0),
        }

    # Evaluate Q4 shadow-path buckets on the full mature training set (< 2026-01-01 - PURGE)
    # across both ALL valid clocks (long+short) AND M1_COMP_BO_GV + M1_PEER_UNCOND_BO (+ BTC M3)
    train_cutoff = STUB_2026_START_MS - V15_PURGE_MS
    rho_2026 = rho_by_fold["2026"]["rho"]
    train_indices = np.flatnonzero(t_arr < train_cutoff)

    # Collect per-population bucket observations: pop -> cost -> (age, sign) -> list[(origin_ms, dV, dV_raw)]
    populations = ["ALL_CLOCKS_LS", "M1_COMP_BO_GV", "M1_PEER_UNCOND_BO"]
    if tape.asset == "BTCUSDT":
        populations.append("M3_DISLOC_FADE")

    buckets: dict[str, dict[str, dict[tuple[int, str], list[tuple[int, float, float]]]]] = {
        pop: {
            "BASE_PROXY": {(a, sgn): [] for a in ages for sgn in ("POS", "NONPOS")},
            "ADVERSE_PROXY": {(a, sgn): [] for a in ages for sgn in ("POS", "NONPOS")},
        }
        for pop in populations
    }

    for row in train_indices.tolist():
        i = int(grid.bar_idx[row])
        t_ms = int(t_arr[row])
        atr_d = grid.atr_4h_dec[row]
        if atr_d is None or atr_d <= ZERO:
            continue
        sig_close = grid.prior_close_dec[row]
        sig_mark = tape.mark_price(i - 1, "close", allow_perp_proxy=False)
        if sig_mark is None:
            continue

        # Pre-check which sides belong to which populations at this row
        gv_s = int(bundle.streams["M1_COMP_BO_GV"][row])
        bo_s = int(bundle.streams["M1_PEER_UNCOND_BO"][row])
        m3_s = int(bundle.streams["M3_DISLOC_FADE"][row]) if tape.asset == "BTCUSDT" else 0

        for side in (1, -1):
            stop_px, qty, _bud, rej = size_v15_entry(
                asset=tape.asset,
                decision_ms=t_ms,
                perp_close=sig_close,
                mark_close=sig_mark,
                atr_4h=atr_d,
                side=side,
                nav=cfg.initial_cash,
                path=path_base,
            )
            if rej is not None or stop_px is None or qty <= ZERO:
                continue
            ticket = (stop_px, qty)
            res_b = price_x0_shared_48h(
                tape,
                bar_idx=i,
                side=side,
                atr_4h=atr_d,
                path=path_base,
                horizons=horizons_q4,
                ticket_override=ticket,
                strict_mark_gap_unsupported=True,
            )
            res_a = price_x0_shared_48h(
                tape,
                bar_idx=i,
                side=side,
                atr_4h=atr_d,
                path=path_adv,
                horizons=horizons_q4,
                ticket_override=ticket,
                strict_mark_gap_unsupported=True,
            )

            pops_here = ["ALL_CLOCKS_LS"]
            if gv_s == side:
                pops_here.append("M1_COMP_BO_GV")
            if bo_s == side:
                pops_here.append("M1_PEER_UNCOND_BO")
            if tape.asset == "BTCUSDT" and m3_s == side:
                pops_here.append("M3_DISLOC_FADE")

            for cost_name, res_map in (("BASE_PROXY", res_b), ("ADVERSE_PROXY", res_a)):
                for age in ages:
                    ep_e = res_map[age]
                    ep_h = res_map[age + 4]
                    # Fork exists ONLY if shadow path was still live (unstopped, TIME exit) at checkpoint `age`!
                    if (
                        ep_e.unsupported_reason is not None
                        or ep_h.unsupported_reason is not None
                        or not ep_e.filled
                        or ep_e.stopped
                        or ep_e.exit_reason != "TIME"
                    ):
                        continue
                    # Exact strictly causal open_R at checkpoint close_k_cp (<= age close, zero off-grid lookahead!)
                    k_cp = i + age * 12 - 1
                    if k_cp >= tape.n_bars or not tape.mark_valid[k_cp]:
                        continue
                    close_cp_ms = int(tape.time[k_cp]) + MS_5M
                    mark_cp = to_dec(tape.m_close[k_cp])
                    assert ep_e.entry_vwap is not None and ep_e.first_fill_ms is not None
                    exe_c = path_base.execution if cost_name == "BASE_PROXY" else path_adv.execution
                    p_in, f_in = exe_c.quote(ep_e.entry_vwap, side)
                    entry_cost = ep_e.filled_qty * (abs(p_in - ep_e.entry_vwap) + f_in)
                    # Sum strictly realized funding coupons in (first_fill_ms, close_cp_ms]
                    f_cp_lo = int(np.searchsorted(tape.ft, ep_e.first_fill_ms, side="right"))
                    f_cp_hi = int(np.searchsorted(tape.ft, close_cp_ms, side="right"))
                    signed_q = Decimal(side) * ep_e.filled_qty
                    fund_to_cp = ZERO
                    for fj in range(f_cp_lo, f_cp_hi):
                        ft_j = int(tape.ft[fj])
                        # Bar whose close is latest completed mark <= ft_j
                        kf = (ft_j - 1 - tape.first_open_ms) // MS_5M
                        mk_idx = kf if (int(tape.time[kf]) + MS_5M == ft_j) else max(0, kf - 1)
                        mk_f = tape.mark_price(mk_idx, "close", allow_perp_proxy=True)
                        assert mk_f is not None
                        fund_to_cp += -signed_q * mk_f * to_dec(tape.f_rate[fj])
                    open_pnl_exact = (
                        signed_q * (mark_cp - ep_e.entry_vwap) + fund_to_cp - entry_cost
                    )
                    open_r = float(open_pnl_exact / ep_e.budget)
                    sgn_bucket = "POS" if open_r > 0.0 else "NONPOS"

                    dv_raw = float(ep_h.net_r - ep_e.net_r)
                    db = float(ep_h.blocked_slots - ep_e.blocked_slots)
                    dv = dv_raw - rho_2026 * db
                    for pop in pops_here:
                        buckets[pop][cost_name][(age, sgn_bucket)].append((t_ms, dv, dv_raw))

    summary: dict[str, Any] = {
        "asset": tape.asset,
        "mature_train_cutoff_ms": train_cutoff,
        "rho_by_fold": rho_by_fold,
        "rho_used_for_2026_train_buckets": rho_2026,
        "populations": {},
    }

    for pop in populations:
        pop_res: dict[str, Any] = {}
        for cost_name in ("BASE_PROXY", "ADVERSE_PROXY"):
            cell_table: dict[str, Any] = {}
            has_pos_gt_1se = False
            has_neg_lt_m1se = False
            for age in ages:
                for sgn in ("POS", "NONPOS"):
                    obs = buckets[pop][cost_name][(age, sgn)]
                    if obs:
                        ts = np.asarray([x[0] for x in obs], dtype=np.int64)
                        dvs = np.asarray([x[1] for x in obs], dtype=np.float64)
                        raws = np.asarray([x[2] for x in obs], dtype=np.float64)
                        st = block_stats(ts, dvs)
                        st_raw = block_stats(ts, raws)
                        t7 = st["t_7d"]
                        if t7 is not None and t7 > 1.0:
                            has_pos_gt_1se = True
                        if t7 is not None and t7 < -1.0:
                            has_neg_lt_m1se = True
                    else:
                        st = block_stats(np.empty(0, np.int64), np.empty(0, np.float64))
                        st_raw = st
                    cell_table[f"{age}H_{sgn}"] = {
                        "age_hours": age,
                        "open_r_sign": sgn,
                        "n": st["n"],
                        "mean_dv": st["mean"],
                        "se_7d": st["se_7d"],
                        "t_7d": st["t_7d"],
                        "se_14d": st["se_14d"],
                        "mean_dv_raw": st_raw["mean"],
                    }
            pop_res[cost_name] = {
                "buckets": cell_table,
                "has_positive_gt_1se": has_pos_gt_1se,
                "has_negative_lt_minus_1se": has_neg_lt_m1se,
                "clears_v15_cont_gate": bool(has_pos_gt_1se and has_neg_lt_m1se),
            }
        summary["populations"][pop] = pop_res

    return summary


# ---------------------------------------------------------------------------
# Full Per-Asset V1.5-EXIT Evaluation Orchestrator
# ---------------------------------------------------------------------------


def evaluate_asset_exit_study(
    asset: str,
    tape: Tape5m,
    grid: ClockGrid4H,
    x0_arrays: Mapping[str, np.ndarray],
    bundle: StreamBundle,
    *,
    config: V15ExecutionConfig | None = None,
    parity_samples_per_manager: int = 12,
) -> dict[str, Any]:
    """Run complete L2 (with 19-shift nulls & interactions), L3, X2 attribution, 2026 decomposition,
    mark-gap audit, and V15-CONT gate diagnostic for one asset independently."""
    cfg = config or V15ExecutionConfig()
    path_base = make_v15_path(asset, cost=BASE_PROXY_COST, config=cfg)
    path_adv = make_v15_path(asset, cost=ADVERSE_PROXY_COST, config=cfg)

    t_arr = grid.time
    oos_full_day_mask = (t_arr >= OOS_START_MS) & (t_arr < OOS_FULL_DAY_END_EXCL_MS)
    oos_indices = np.flatnonzero(oos_full_day_mask)
    oos_times = t_arr[oos_indices]

    # 1) Price X1/X2/X3 on exact union of active clocks + 19 circular shift destinations
    needed_pairs = collect_needed_adaptive_pairs(grid, bundle.streams, oos_full_day_mask)
    print(f"[V15-EXIT:{asset}] Pricing {len(needed_pairs)} unique adaptive (clock, side) pairs...", flush=True)
    adaptive_outcomes, adaptive_parity = build_adaptive_outcomes(
        tape,
        grid,
        needed_pairs,
        config=cfg,
        parity_samples_per_manager=parity_samples_per_manager,
    )
    print(f"[V15-EXIT:{asset}] Adaptive pricing & parity done ({adaptive_parity['parity_checked_by_manager']}). Computing L2 & 19-shift nulls...", flush=True)

    # Determine evaluated candidate streams for this asset
    eval_streams = [
        "M1_COMP_BO_GV",
        "M1_COMP_BO_Q40",
        "M1_PEER_UNCOND_BO",
    ]
    if asset == "BTCUSDT":
        eval_streams.extend(
            ["M3_DISLOC_FADE", "M3_PEER_PRICE_FADE", "BTC_H5_SIGN_12H", "BTC_H5_SIGN_24H"]
        )

    # 2) L2 Evaluation: every stream x manager x cost (vs CASH, vs X0@24H, vs X0_TRAIN_SEL, vs 19-shift null)
    l2_series: dict[tuple[str, str, str], np.ndarray] = {}  # (stream, manager, cost) -> float64[7284]
    l2_results: dict[str, Any] = {}
    x2_attribution: dict[str, Any] = {}

    for sid in eval_streams + (["MOMENTUM_24H"] if asset == "BTCUSDT" else []):
        sides = bundle.streams[sid]
        tsel = bundle.train_selected_x0_horizon[sid]
        for mgr in EXIT_MANAGERS:
            for cname in ("BASE_PROXY", "ADVERSE_PROXY"):
                l2_series[(sid, mgr, cname)] = _stream_manager_r_vector(
                    grid,
                    sides,
                    mgr,
                    cname,
                    indices=oos_indices,
                    x0_arrays=x0_arrays,
                    adaptive_outcomes=adaptive_outcomes,
                    train_sel_by_year=tsel,
                )

    for sid in eval_streams:
        sides = bundle.streams[sid]
        tsel = bundle.train_selected_x0_horizon[sid]
        stream_l2: dict[str, Any] = {
            "peer": bundle.peer_map.get(sid),
            "oos_intended_active": int((sides[oos_indices] != 0).sum()),
            "train_selected_x0_by_year": {str(k): v for k, v in tsel.items()},
            "managers": {},
        }
        for mgr in EXIT_MANAGERS:
            mgr_out: dict[str, Any] = {}
            for cname in ("BASE_PROXY", "ADVERSE_PROXY"):
                v_m = l2_series[(sid, mgr, cname)]
                v_x24 = l2_series[(sid, "X0@24H", cname)]
                v_xts = l2_series[(sid, "X0_TRAIN_SEL", cname)]

                ok_m = np.isfinite(v_m)
                ok_24 = ok_m & np.isfinite(v_x24)
                ok_ts = ok_m & np.isfinite(v_xts)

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
                # Active-only summary (conditional on side != 0)
                act_mask = ok_m & (sides[oos_indices] != 0)
                # Per-fold L2 breakdown (2023 / 2024 / 2025 / 2026-stub)
                oos_years = _utc_year_array(oos_times)
                by_fold: dict[str, Any] = {}
                for yr in OOS_FOLD_YEARS:
                    ym = oos_years == yr
                    ok_ym = ok_m & ym
                    ok_24_ym = ok_24 & ym
                    act_ym = act_mask & ym
                    by_fold[str(yr)] = {
                        "clocks": int(ym.sum()),
                        "supported": int(ok_ym.sum()),
                        "active": int(act_ym.sum()),
                        "vs_cash": block_stats(oos_times[ok_ym], v_m[ok_ym]),
                        "vs_X0@24H": block_stats(oos_times[ok_24_ym], v_m[ok_24_ym] - v_x24[ok_24_ym]),
                        "active_mean_r": float(np.mean(v_m[act_ym])) if act_ym.any() else None,
                    }
                mgr_out[cname] = {
                    "vs_cash": block_stats(oos_times[ok_m], v_m[ok_m]),
                    "active_only": block_stats(oos_times[act_mask], v_m[act_mask]),
                    "vs_X0@24H": block_stats(oos_times[ok_24], v_m[ok_24] - v_x24[ok_24]),
                    "vs_X0_TRAIN_SEL": block_stats(oos_times[ok_ts], v_m[ok_ts] - v_xts[ok_ts]),
                    "vs_19shift_null": null_19,
                    "by_fold": by_fold,
                }
            stream_l2["managers"][mgr] = mgr_out
        l2_results[sid] = stream_l2

        # X2 attribution on BASE_PROXY
        x2_attribution[sid] = summarize_x2_attribution(
            grid, sides, oos_indices, adaptive_outcomes["X2"]["BASE_PROXY"]
        )

    # 3) Entry x Exit Interaction Attribution (candidate exit lift minus peer exit lift)
    interactions: dict[str, Any] = {}
    for sid in eval_streams:
        peer_id = bundle.peer_map.get(sid)
        if peer_id is None:
            continue
        inter_s: dict[str, Any] = {"candidate": sid, "peer": peer_id, "by_manager": {}}
        for mgr in ("X0@12H", "X1", "X2", "X3"):
            m_inter: dict[str, Any] = {}
            for cname in ("BASE_PROXY", "ADVERSE_PROXY"):
                c_m = l2_series[(sid, mgr, cname)]
                c_24 = l2_series[(sid, "X0@24H", cname)]
                p_m = l2_series[(peer_id, mgr, cname)]
                p_24 = l2_series[(peer_id, "X0@24H", cname)]
                ok = np.isfinite(c_m) & np.isfinite(c_24) & np.isfinite(p_m) & np.isfinite(p_24)
                c_lift = c_m[ok] - c_24[ok]
                p_lift = p_m[ok] - p_24[ok]
                diff_of_lifts = c_lift - p_lift
                direct_cand_minus_peer = c_m[ok] - p_m[ok]
                m_inter[cname] = {
                    "cand_exit_lift_vs_X0@24H": block_stats(oos_times[ok], c_lift),
                    "peer_exit_lift_vs_X0@24H": block_stats(oos_times[ok], p_lift),
                    "interaction_cand_minus_peer_exit_lift": block_stats(oos_times[ok], diff_of_lifts),
                    "direct_cand_minus_peer_at_mgr": block_stats(oos_times[ok], direct_cand_minus_peer),
                }
            inter_s["by_manager"][mgr] = m_inter
        interactions[f"{sid}_vs_{peer_id}"] = inter_s

    # 4) Independent Single-Slot L3 Accounts on Matched Common Calendar [2023-01-01, 2026-05-01)
    oos_all_indices = np.flatnonzero(t_arr >= OOS_START_MS)
    years_all = _utc_year_array(t_arr)

    def _build_signals(sid: str, mgr: str) -> list[L3Signal]:
        sides = bundle.streams[sid]
        tsel = bundle.train_selected_x0_horizon[sid]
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

    def _build_constant_signals() -> list[L3Signal]:
        sigs: list[L3Signal] = []
        for row in oos_all_indices.tolist():
            t_ms = int(t_arr[row])
            yr = int(years_all[row])
            sd, h = bundle.constant_peer_by_fold[yr]
            sigs.append(
                L3Signal(
                    decision_ms=t_ms,
                    bar_idx=int(grid.bar_idx[row]),
                    side=sd,
                    exit_spec=X0_24H if h == 24 else X0_12H,
                    atr_4h=grid.atr_4h_dec[row],
                )
            )
        return sigs

    l3_by_cost: dict[str, dict[str, L3AccountResult]] = {"BASE_PROXY": {}, "ADVERSE_PROXY": {}}
    l3_specs: list[tuple[str, list[L3Signal]]] = [
        ("PEER:CASH", []),
        ("PEER:CONSTANT", _build_constant_signals()),
        ("PEER:MOMENTUM_24H_12H", _build_signals("MOMENTUM_24H", "X0@12H")),
    ]
    for sid in eval_streams:
        for mgr in EXIT_MANAGERS:
            l3_specs.append((f"{sid}:{mgr}", _build_signals(sid, mgr)))

    print(f"[V15-EXIT:{asset}] L2 & interactions done. Running {len(l3_specs)*2} L3 single-slot accounts...", flush=True)
    for pol_key, sigs in l3_specs:
        for cname, path_c in (("BASE_PROXY", path_base), ("ADVERSE_PROXY", path_adv)):
            l3_by_cost[cname][pol_key] = run_l3_account(
                tape,
                sigs,
                path_c,
                policy_name=f"{pol_key}:{cname}",
                start_ms=OOS_START_MS,
                end_exclusive_ms=DEV_CUTOFF_MS,
                engine="fast",
            )

    # Verify exact L3 Decimal NAV & displacement parity against direct lifecycle.replay on M1_COMP_BO_GV:X2!
    gv_x2_sigs = _build_signals("M1_COMP_BO_GV", "X2")
    l3_direct_check = run_l3_account(
        tape,
        gv_x2_sigs,
        path_base,
        policy_name="M1_COMP_BO_GV:X2:BASE_PROXY:LIFECYCLE_CHECK",
        start_ms=OOS_START_MS,
        end_exclusive_ms=DEV_CUTOFF_MS,
        allow_flat_skip=True,
        engine="lifecycle",
    )
    l3_fast_ref = l3_by_cost["BASE_PROXY"]["M1_COMP_BO_GV:X2"]
    if (
        l3_direct_check.metrics["final_nav"] != l3_fast_ref.metrics["final_nav"]
        or l3_direct_check.metrics["filled_trades"] != l3_fast_ref.metrics["filled_trades"]
        or l3_direct_check.metrics["displaced_signals"] != l3_fast_ref.metrics["displaced_signals"]
        or l3_direct_check.metrics["gross_usdt"] != l3_fast_ref.metrics["gross_usdt"]
        or l3_direct_check.metrics["fees_usdt"] != l3_fast_ref.metrics["fees_usdt"]
        or l3_direct_check.metrics["funding_usdt"] != l3_fast_ref.metrics["funding_usdt"]
    ):
        raise ResearchError(
            f"L3 fast vs lifecycle.replay parity mismatch on {asset} M1_COMP_BO_GV:X2: "
            f"fast={l3_fast_ref.metrics['final_nav']} vs direct={l3_direct_check.metrics['final_nav']}"
        )
    adaptive_parity["l3_direct_lifecycle_parity"] = {
        "policy": "M1_COMP_BO_GV:X2:BASE_PROXY",
        "passed": True,
        "final_nav": l3_direct_check.metrics["final_nav"],
        "filled_trades": l3_direct_check.metrics["filled_trades"],
        "displaced_signals": l3_direct_check.metrics["displaced_signals"],
        "max_dd_diff": abs(l3_direct_check.metrics["max_drawdown"] - l3_fast_ref.metrics["max_drawdown"]),
    }
    print(f"[V15-EXIT:{asset}] L3 suite + direct lifecycle parity PASSED. Running 2026 DD, gap audit & V15-CONT gate...", flush=True)

    # Assemble L3 report table + leave-best-week-out leads + default-to-X0 verdicts
    l3_report: dict[str, Any] = {"peers": {}, "streams": {}, "adaptive_exit_decisions": []}
    for p_key in ("PEER:CASH", "PEER:CONSTANT", "PEER:MOMENTUM_24H_12H"):
        l3_report["peers"][p_key] = {
            cname: l3_by_cost[cname][p_key].metrics for cname in ("BASE_PROXY", "ADVERSE_PROXY")
        }

    cash_wk_adv = l3_by_cost["ADVERSE_PROXY"]["PEER:CASH"].weekly_returns
    mom_wk_adv = l3_by_cost["ADVERSE_PROXY"]["PEER:MOMENTUM_24H_12H"].weekly_returns

    for sid in eval_streams:
        s_l3: dict[str, Any] = {}
        x24_wk_adv = l3_by_cost["ADVERSE_PROXY"][f"{sid}:X0@24H"].weekly_returns
        xts_wk_adv = l3_by_cost["ADVERSE_PROXY"][f"{sid}:X0_TRAIN_SEL"].weekly_returns
        peer_id = bundle.peer_map.get(sid)

        for mgr in EXIT_MANAGERS:
            pol_key = f"{sid}:{mgr}"
            cand_wk_adv = l3_by_cost["ADVERSE_PROXY"][pol_key].weekly_returns
            leads_adv: dict[str, Any] = {
                "vs_CASH": leave_best_week_out_lead(cand_wk_adv, cash_wk_adv),
                "vs_MOMENTUM_24H_12H": leave_best_week_out_lead(cand_wk_adv, mom_wk_adv),
                "vs_X0@24H": leave_best_week_out_lead(cand_wk_adv, x24_wk_adv),
                "vs_X0_TRAIN_SEL": leave_best_week_out_lead(cand_wk_adv, xts_wk_adv),
            }
            if peer_id is not None and f"{peer_id}:{mgr}" in l3_by_cost["ADVERSE_PROXY"]:
                peer_wk_adv = l3_by_cost["ADVERSE_PROXY"][f"{peer_id}:{mgr}"].weekly_returns
                leads_adv[f"vs_{peer_id}"] = leave_best_week_out_lead(cand_wk_adv, peer_wk_adv)

            s_l3[mgr] = {
                "BASE_PROXY": l3_by_cost["BASE_PROXY"][pol_key].metrics,
                "ADVERSE_PROXY": l3_by_cost["ADVERSE_PROXY"][pol_key].metrics,
                "adverse_lbwo_leads": leads_adv,
            }

            # Evaluate default-to-X0 decision for adaptive exits X1/X2/X3
            if mgr in ("X1", "X2", "X3"):
                l2_adv_vs_24 = l2_results[sid]["managers"][mgr]["ADVERSE_PROXY"]["vs_X0@24H"]["mean"]
                l2_adv_vs_ts = l2_results[sid]["managers"][mgr]["ADVERSE_PROXY"]["vs_X0_TRAIN_SEL"]["mean"]
                l3_adv_ret = l3_by_cost["ADVERSE_PROXY"][pol_key].metrics["net_return"]
                l3_adv_24 = l3_by_cost["ADVERSE_PROXY"][f"{sid}:X0@24H"].metrics["net_return"]
                l3_adv_ts = l3_by_cost["ADVERSE_PROXY"][f"{sid}:X0_TRAIN_SEL"].metrics["net_return"]
                beats_x0_24_both = (
                    l2_adv_vs_24 is not None and l2_adv_vs_24 > 0.0 and l3_adv_ret > l3_adv_24
                )
                beats_x0_ts_both = (
                    l2_adv_vs_ts is not None and l2_adv_vs_ts > 0.0 and l3_adv_ret > l3_adv_ts
                )
                l3_report["adaptive_exit_decisions"].append(
                    {
                        "asset": asset,
                        "stream": sid,
                        "exit": mgr,
                        "adv_l2_vs_X0@24H": l2_adv_vs_24,
                        "adv_l2_vs_X0_TRAIN_SEL": l2_adv_vs_ts,
                        "adv_l3_return": l3_adv_ret,
                        "adv_l3_vs_X0@24H": l3_adv_ret - l3_adv_24,
                        "adv_l3_vs_X0_TRAIN_SEL": l3_adv_ret - l3_adv_ts,
                        "adv_l3_lbwo_vs_X0_TRAIN_SEL": leads_adv["vs_X0_TRAIN_SEL"]["lbwo_return_lead"],
                        "beats_X0@24H_in_both_adv_L2_L3": beats_x0_24_both,
                        "beats_X0_TRAIN_SEL_in_both_adv_L2_L3": beats_x0_ts_both,
                        "decision": "CHALLENGER_CANDIDATE" if (beats_x0_24_both and beats_x0_ts_both) else "DEFAULT_TO_X0",
                    }
                )
        l3_report["streams"][sid] = s_l3

    # 5) 2026 Jan–Apr M1 Drawdown Decomposition
    dd_2026 = decompose_2026_m1_drawdown(
        grid, bundle, x0_arrays, l3_by_cost["BASE_PROXY"], oos_full_day_mask
    )

    # 6) Mark-gap exposure audit (especially SOL Nov 2023)
    mark_gap_audit = audit_mark_gap_exposure(asset, tape, grid, bundle, x0_arrays, l3_by_cost)

    # 7) P1 V15-CONT gate diagnostic (mature training age x sign(open_R) buckets)
    cont_gate = compute_v15_cont_gate_diagnostic(tape, grid, bundle, config=cfg)

    return {
        "asset": asset,
        "oos_calendar_l2_full_days_ms": [int(OOS_START_MS), int(OOS_FULL_DAY_END_EXCL_MS)],
        "oos_calendar_l3_ms": [int(OOS_START_MS), int(DEV_CUTOFF_MS)],
        "oos_l2_clocks": int(len(oos_indices)),
        "eval_streams": eval_streams,
        "adaptive_parity": adaptive_parity,
        "calibration_log": bundle.calibration_log,
        "h5_meta": bundle.h5_meta,
        "mech_source": bundle.mech_source,
        "L2": l2_results,
        "interactions": interactions,
        "X2_attribution": x2_attribution,
        "L3": l3_report,
        "drawdown_2026_m1": dd_2026,
        "mark_gap_audit": mark_gap_audit,
        "v15_cont_gate_diagnostic": cont_gate,
    }


__all__ = [
    "ACTIVITY_MATCH_SHIFTS_DAYS",
    "EXIT_MANAGERS",
    "OOS_FULL_DAY_END_EXCL_MS",
    "audit_mark_gap_exposure",
    "block_stats",
    "build_adaptive_outcomes",
    "collect_needed_adaptive_pairs",
    "compute_v15_cont_gate_diagnostic",
    "decompose_2026_m1_drawdown",
    "evaluate_19shift_null",
    "evaluate_asset_exit_study",
    "leave_best_week_out_lead",
    "summarize_x2_attribution",
]
