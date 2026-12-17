"""Evaluation engine for PKG-R22-V15-SHORT-EXT-72H.

Computes matched-calendar L2 & L3 economics across all 7 entry families x 10 exit policies
(5 matched 24H baselines + 5 72H upper-cap exits), holding-time & exit-bucket attribution,
X2 partial/runner attribution, displacement & funding attribution, 19-shift intact full-day
ACTIVITY_MATCHED null checks (7d & 14d block SEs), SOL Nov 2023 mark-gap raw vs gap-free
sensitivity, native lifecycle.replay parity verification, and per-asset upgrade verdicts.
"""

from __future__ import annotations

import gc
import math
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise
from typing import Any

import numpy as np

from .._common import ZERO, ResearchError, exact
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    OOS_FOLD_STARTS_MS,
    OOS_START_MS,
    V15_ACTION_TO_IDX,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import (
    L3AccountResult,
    L3Signal,
    _infeasible_result,
    price_x0_shared_48h,
    size_v15_entry,
)
from .s2_v15_exit_eval import (
    ACTIVITY_MATCH_SHIFTS_DAYS,
    CLOCKS_PER_DAY,
    block_stats,
    leave_best_week_out_lead,
    summarize_x2_attribution,
)
from .s2_v15_risk_reval_contracts import (
    check_host_memory,
    return_to_dd_ratio,
    summarize_l3_risk_diagnostics,
)
from .s2_v15_short72_contracts import (
    ALL_EXITS,
    BASE_24H_EXITS,
    COSTS,
    ENTRY_FAMILIES,
    ENTRY_PEER_MAP,
    EXIT_SPECS,
    EXT_72H_EXITS,
    L3_PEERS,
    MANDATORY_NULL_ENTRIES,
    MATCHED_24H_EXIT_MAP,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PEER_CASH,
    PEER_CONST,
    PEER_MOM,
    PURGE_72H_MS,
    SHORT72_CONFIG,
    V15_JOINT_24H_REFS,
    X0_12H_EXT,
    X0_24H_EXT,
    Short72AssetInputs,
    begin_shard,
    finish_shard,
    load_short72_asset_inputs,
    make_short72_paths,
)
from .s2_v15_short72_exec import (
    assert_short72_episode_parity,
    price_episode_short72_fast,
    run_episode_short72_lifecycle,
    run_l3_account_short72,
)

BASE_COST, ADV_COST = COSTS


# ---------------------------------------------------------------------------
# Holding-Time & Exit-Bucket Attribution (Proves 72H Is a Cap, Not Forced Hold)
# ---------------------------------------------------------------------------


def classify_exit_category(ep: EpisodeResult) -> str:
    """Classify one filled episode into STOP, TIME_CAP, or DYNAMIC."""
    if ep.stopped:
        return "STOP"
    if ep.exit_reason == "TIME":
        return "TIME_CAP"
    return "DYNAMIC"


def classify_exit_time_bucket(ep: EpisodeResult, *, cap_hours: int) -> str:
    """Classify one filled episode into mutually exclusive holding-time buckets.

    For 72H exits (and uniformly for <=24H exits):
      - ``eq_cap``: reached the time cap (``exit_reason == "TIME"``)
      - ``le_24h``: non-cap exit with ``holding_ms <= 24H``
      - ``gt_24h_le_48h``: non-cap exit with ``24H < holding_ms <= 48H``
      - ``gt_48h_lt_72h``: non-cap exit with ``holding_ms > 48H`` (strictly before 72H cap)
    """
    if ep.exit_reason == "TIME":
        return "eq_cap"
    h24 = 24 * MS_1H
    h48 = 48 * MS_1H
    if ep.holding_ms <= h24:
        return "le_24h"
    if ep.holding_ms <= h48:
        return "gt_24h_le_48h"
    if cap_hours > 48:
        return "gt_48h_lt_72h"
    return "le_24h"


def summarize_holding_and_exits(
    episodes: Sequence[EpisodeResult], *, cap_hours: int
) -> dict[str, Any]:
    """Compute realized holding-hour quantiles, exit-category shares, exit-time buckets, and funding."""
    filled = [e for e in episodes if e.filled]
    n_filled = len(filled)
    raw_reasons = Counter(e.exit_reason for e in filled)
    cat_counts: Counter[str] = Counter()
    bucket_counts: Counter[str] = Counter()
    hold_hours: list[float] = []
    funding_usdt_total = ZERO
    funding_r_vals: list[float] = []

    for ep in filled:
        cat_counts[classify_exit_category(ep)] += 1
        bucket_counts[classify_exit_time_bucket(ep, cap_hours=cap_hours)] += 1
        hold_hours.append(float(ep.holding_ms) / float(MS_1H))
        funding_usdt_total += ep.funding_usdt
        if ep.budget > ZERO:
            funding_r_vals.append(float(ep.funding_usdt / ep.budget))

    bucket_keys = ("le_24h", "gt_24h_le_48h", "gt_48h_lt_72h", "eq_cap")
    cat_keys = ("STOP", "DYNAMIC", "TIME_CAP")
    if sum(bucket_counts[k] for k in bucket_keys) != n_filled:
        raise ResearchError("Exit-time bucket counts do not partition filled trades")
    if sum(cat_counts[k] for k in cat_keys) != n_filled:
        raise ResearchError("Exit-category counts do not partition filled trades")

    if hold_hours:
        arr_h = np.asarray(hold_hours, dtype=np.float64)
        hold_stats: dict[str, float | None] = {
            "mean": float(np.mean(arr_h)),
            "median": float(np.median(arr_h)),
            "p90": float(np.percentile(arr_h, 90)),
            "min": float(np.min(arr_h)),
            "max": float(np.max(arr_h)),
        }
    else:
        hold_stats = {"mean": None, "median": None, "p90": None, "min": None, "max": None}

    return {
        "n_filled": n_filled,
        "holding_hours": hold_stats,
        "exit_category_counts": {k: int(cat_counts[k]) for k in cat_keys},
        "exit_category_shares": {
            k: (float(cat_counts[k] / n_filled) if n_filled else None) for k in cat_keys
        },
        "exit_time_bucket_counts": {k: int(bucket_counts[k]) for k in bucket_keys},
        "exit_time_bucket_shares": {
            k: (float(bucket_counts[k] / n_filled) if n_filled else None) for k in bucket_keys
        },
        "exit_reasons_filled": dict(raw_reasons),
        "funding_usdt_total": float(funding_usdt_total),
        "funding_usdt_mean": (float(funding_usdt_total / Decimal(n_filled)) if n_filled else None),
        "funding_r_mean": (float(np.mean(funding_r_vals)) if funding_r_vals else None),
    }


# ---------------------------------------------------------------------------
# Intact Full-Day 19-Shift Circular Null Helper
# ---------------------------------------------------------------------------


def build_19shift_source_indices(oos_times_ms: np.ndarray) -> np.ndarray:
    """Build ``(19, N_oos)`` source-position table rotating complete intents by 4..40 UTC days within folds."""
    offsets = CLOCKS_PER_DAY * np.asarray(ACTIVITY_MATCH_SHIFTS_DAYS, dtype=np.int64)[:, None]
    fold_bounds = (*OOS_FOLD_STARTS_MS, OOS_72H_FULL_DAY_END_EXCL_MS)
    blocks: list[np.ndarray] = []
    for lo, hi in pairwise(fold_bounds):
        locs = np.flatnonzero((oos_times_ms >= lo) & (oos_times_ms < hi))
        m = len(locs)
        if m == 0 or m % CLOCKS_PER_DAY != 0:
            raise ResearchError(f"Fold [{lo}, {hi}) has {m} clocks (not a full-day multiple of 6)")
        src = locs[(np.arange(m, dtype=np.int64)[None, :] - offsets) % m]
        blocks.append(src)
    return np.column_stack(blocks)


def compute_19shift_null_from_payoffs(
    oos_times_ms: np.ndarray,
    oos_sides: np.ndarray,
    payoff_matrix: np.ndarray,  # float64[N_oos, 3]: col 0=FLAT(0), col 1=LONG(+1), col 2=SHORT(-1)
    shift_src_idx: np.ndarray,  # int64[19, N_oos]
) -> dict[str, Any]:
    """Exact vector equivalent of ``evaluate_19shift_null`` with both 7d and 14d block SEs."""
    n = len(oos_times_ms)
    # Map side in {0, +1, -1} -> col in {0, 1, 2}
    cols = np.where(oos_sides == 1, 1, np.where(oos_sides == -1, 2, 0))
    row_idx = np.arange(n, dtype=np.int64)
    cand = payoff_matrix[row_idx, cols]
    shifted = payoff_matrix[row_idx[None, :], cols[shift_src_idx]]  # [19, N_oos]

    if not np.isfinite(cand).all() or not np.isfinite(shifted).all():
        raise ResearchError("Non-finite payoff encountered in 19-shift null evaluation")

    shift_means = shifted.mean(axis=1)
    null_vec = shifted.mean(axis=0)
    cand_mean = float(cand.mean())
    null_mean = float(null_vec.mean())
    st_cand = block_stats(oos_times_ms, cand)
    st_diff = block_stats(oos_times_ms, cand - null_vec)
    rank_of_20 = 1 + int((shift_means > cand_mean).sum())
    beats_n = int((cand_mean > shift_means).sum())

    return {
        "n_clocks": n,
        "shifts_days": list(ACTIVITY_MATCH_SHIFTS_DAYS),
        "cand_mean_r": cand_mean,
        "cand_se_7d": st_cand["se_7d"],
        "cand_t_7d": st_cand["t_7d"],
        "cand_se_14d": st_cand["se_14d"],
        "cand_t_14d": st_cand["t_14d"],
        "null_mean_r": null_mean,
        "null_min_r": float(shift_means.min()),
        "null_median_r": float(np.median(shift_means)),
        "null_max_r": float(shift_means.max()),
        "null_shift_means": [float(x) for x in shift_means.tolist()],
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
# Paired Ticket & Multi-Exit Episode Pricing Helper
# ---------------------------------------------------------------------------


@exact
def _size_base_ticket(
    inputs: Short72AssetInputs,
    row: int,
    side: int,
    path_base: V15AssetPath,
) -> tuple[tuple[Decimal, Decimal] | None, Decimal | None, str | None, bool]:
    """Compute canonical BASE_PROXY entry ``(ticket, stop_px, reject_reason, sig_mark_ok)``.

    Strictly causal: missing mark on the signal bar itself fails closed (matching L3 admission).
    """
    i = int(inputs.grid.bar_idx[row])
    sig_mark_ok = bool(inputs.tape.mark_valid[i - 1])
    sig_mark = inputs.tape.mark_price(i - 1, "close", allow_perp_proxy=False)
    stop_px, qty, _budget, rej = size_v15_entry(
        asset=inputs.asset,
        decision_ms=int(inputs.grid.time[row]),
        perp_close=inputs.grid.prior_close_dec[row],
        mark_close=sig_mark,
        atr_4h=inputs.grid.atr_4h_dec[row],
        side=side,
        nav=SHORT72_CONFIG.initial_cash,
        path=path_base,
    )
    if rej is not None or stop_px is None or qty <= ZERO:
        return None, stop_px, rej or "FILTER", sig_mark_ok
    return (stop_px, qty), stop_px, None, sig_mark_ok


def _make_infeasible_pair(
    inputs: Short72AssetInputs,
    row: int,
    side: int,
    exit_name: str,
    stop_px: Decimal | None,
    rej: str | None,
    sig_mark_ok: bool,
    paths: tuple[V15AssetPath, V15AssetPath],
) -> tuple[EpisodeResult, EpisodeResult]:
    origin_ms = int(inputs.grid.time[row])
    spec = EXIT_SPECS[exit_name]
    sig_close = inputs.grid.prior_close_dec[row]
    budget = SHORT72_CONFIG.initial_cash * SHORT72_CONFIG.risk_fraction
    return tuple(  # type: ignore[return-value]
        _infeasible_result(
            asset=inputs.asset,
            decision_ms=origin_ms,
            side=side,
            exit_spec=spec,  # type: ignore[arg-type]
            path=p,
            budget=budget,
            signal_close=sig_close,
            stop_px=stop_px,
            reason=rej or "FILTER",
            mark_gap_exposed=not sig_mark_ok,
        )
        for p in paths
    )


@exact
def _price_pair_for_exit(
    inputs: Short72AssetInputs,
    row: int,
    side: int,
    exit_name: str,
    ticket_info: tuple[tuple[Decimal, Decimal] | None, Decimal | None, str | None, bool],
    paths: tuple[V15AssetPath, V15AssetPath],
) -> tuple[EpisodeResult, EpisodeResult]:
    """Price one ``(row, side)`` under paired BASE_PROXY and identical-ticket ADVERSE_PROXY."""
    ticket, stop_px, rej, sig_mark_ok = ticket_info
    if ticket is None:
        return _make_infeasible_pair(inputs, row, side, exit_name, stop_px, rej, sig_mark_ok, paths)

    i = int(inputs.grid.bar_idx[row])
    spec = EXIT_SPECS[exit_name]
    atr = inputs.grid.atr_4h_dec[row]
    ch_hi = inputs.grid.ch12_high_dec[row]
    ch_lo = inputs.grid.ch12_low_dec[row]
    res: list[EpisodeResult] = []
    for p in paths:
        ep = price_episode_short72_fast(
            inputs.tape,
            bar_idx=i,
            side=side,
            atr_4h=atr,
            exit_spec=spec,
            path=p,
            ch12_high=ch_hi,
            ch12_low=ch_lo,
            ticket_override=ticket,
            strict_mark_gap_unsupported=False,
        )
        res.append(ep)
    if res[0].planned_qty != res[1].planned_qty or res[0].stop != res[1].stop:
        raise ResearchError(
            f"Paired ticket divergence on {inputs.asset} row={row} side={side} exit={exit_name}"
        )
    origin_ms = int(inputs.grid.time[row])
    for ep in res:
        if ep.unresolved_tail:
            raise ResearchError(
                f"Unresolved tail on {inputs.asset} {origin_ms} side={side} exit={exit_name}"
            )
        if ep.resolution_ms >= DEV_CUTOFF_MS:
            raise ResearchError(
                f"Episode crossed Holdout cutoff on {inputs.asset} {origin_ms} exit={exit_name}"
            )
        if ep.resolution_ms - origin_ms > PURGE_72H_MS:
            raise ResearchError(
                f"Episode exceeded PURGE_72H_MS ({ep.resolution_ms - origin_ms} > {PURGE_72H_MS}) "
                f"on {inputs.asset} {origin_ms} exit={exit_name}"
            )
    return res[0], res[1]


def _verify_pair_lifecycle_parity(
    inputs: Short72AssetInputs,
    row: int,
    side: int,
    exit_name: str,
    ticket_info: tuple[tuple[Decimal, Decimal] | None, Decimal | None, str | None, bool],
    paths: tuple[V15AssetPath, V15AssetPath],
    fast_pair: tuple[EpisodeResult, EpisodeResult],
) -> None:
    ticket, _stop_px, _rej, sig_mark_ok = ticket_info
    if ticket is None:
        return
    i = int(inputs.grid.bar_idx[row])
    spec = EXIT_SPECS[exit_name]
    atr = inputs.grid.atr_4h_dec[row]
    ch_hi = inputs.grid.ch12_high_dec[row]
    ch_lo = inputs.grid.ch12_low_dec[row]
    for p, fast_ep in zip(paths, fast_pair, strict=True):
        direct_ep = run_episode_short72_lifecycle(
            inputs.tape,
            bar_idx=i,
            side=side,
            atr_4h=atr,
            exit_spec=spec,
            path=p,
            ch12_high=ch_hi,
            ch12_low=ch_lo,
            ticket_override=ticket,
            strict_mark_gap_unsupported=not sig_mark_ok,
        )
        assert_short72_episode_parity(
            fast_ep,
            direct_ep,
            ctx=f"{inputs.asset}@{int(inputs.grid.time[row])}:s={side}:{exit_name}:{p.cost.name}",
        )


# ---------------------------------------------------------------------------
# L3 Signal Builders & Summary Helpers
# ---------------------------------------------------------------------------


def _utc_year_array(times_ms: np.ndarray) -> np.ndarray:
    out = np.empty(len(times_ms), dtype=np.int32)
    for yr in (2022, 2023, 2024, 2025, 2026):
        lo = int(datetime(yr, 1, 1, tzinfo=UTC).timestamp()) * 1000
        hi = int(datetime(yr + 1, 1, 1, tzinfo=UTC).timestamp()) * 1000
        out[(times_ms >= lo) & (times_ms < hi)] = yr
    return out


def _build_l3_signals(
    inputs: Short72AssetInputs,
    sides: np.ndarray,
    exit_name: str,
    *,
    suppress_mask: np.ndarray | None = None,
) -> list[L3Signal]:
    spec = EXIT_SPECS[exit_name]
    sigs: list[L3Signal] = []
    for row in inputs.oos_rows.tolist():
        if suppress_mask is not None and bool(suppress_mask[row]):
            continue
        s = int(sides[row])
        if s == 0:
            continue
        sigs.append(
            L3Signal(
                decision_ms=int(inputs.grid.time[row]),
                bar_idx=int(inputs.grid.bar_idx[row]),
                side=s,
                exit_spec=spec,  # type: ignore[arg-type]
                atr_4h=inputs.grid.atr_4h_dec[row],
                ch12_high=inputs.grid.ch12_high_dec[row],
                ch12_low=inputs.grid.ch12_low_dec[row],
            )
        )
    return sigs


def _build_constant_peer_signals(
    inputs: Short72AssetInputs, *, suppress_mask: np.ndarray | None = None
) -> list[L3Signal]:
    years = _utc_year_array(inputs.grid.time)
    sigs: list[L3Signal] = []
    for row in inputs.oos_rows.tolist():
        if suppress_mask is not None and bool(suppress_mask[row]):
            continue
        yr = int(years[row])
        sd, h = inputs.constant_peer_by_fold[yr]
        spec = X0_24H_EXT if h == 24 else X0_12H_EXT
        sigs.append(
            L3Signal(
                decision_ms=int(inputs.grid.time[row]),
                bar_idx=int(inputs.grid.bar_idx[row]),
                side=sd,
                exit_spec=spec,  # type: ignore[arg-type]
                atr_4h=inputs.grid.atr_4h_dec[row],
            )
        )
    return sigs


def _summarize_l3_account(
    acc: L3AccountResult,
    path: V15AssetPath,
    *,
    cap_hours: int,
) -> dict[str, Any]:
    """Summarize L3 risk diagnostics, funding/cost attribution, displacement, and holding buckets."""
    if acc.unresolved_tail_trades != 0:
        raise ResearchError(
            f"Unresolved tail trades ({acc.unresolved_tail_trades}) in L3 {acc.policy_name}"
        )
    diag = summarize_l3_risk_diagnostics(acc, path=path, config=SHORT72_CONFIG)
    m = acc.metrics
    intended = int(m["intended_signals"])
    displaced = int(m["displaced_signals"])
    diag.update(
        {
            "final_nav": float(m["final_nav"]),
            "net_pnl_usdt": float(m["net_pnl_usdt"]),
            "gross_usdt": float(m["gross_usdt"]),
            "fees_usdt": float(m["fees_usdt"]),
            "impact_usdt": float(m["impact_usdt"]),
            "funding_usdt": float(m["funding_usdt"]),
            "turnover_usdt": float(m["turnover_usdt"]),
            "occupancy": float(m["occupancy"]),
            "total_holding_hours": float(m["holding_hours"]),
            "displacement_rate": (float(displaced / intended) if intended > 0 else 0.0),
            "stop_rate_of_filled": m["stop_rate_of_filled"],
            "win_rate_of_filled": m["win_rate_of_filled"],
            "worst_trade_r": float(m["worst_trade_r"]),
            "max_underwater_days": int(m["max_underwater_days"]),
            "mark_gap_exposed_net_usdt": float(m["mark_gap_exposed_net_usdt"]),
            "mark_gap_exposed_timestamps": list(m["mark_gap_exposed_timestamps"]),
            "unresolved_tail_trades": int(acc.unresolved_tail_trades),
            "holding_and_exits": summarize_holding_and_exits(acc.trades, cap_hours=cap_hours),
        }
    )
    return diag


# ---------------------------------------------------------------------------
# Full Per-Asset 72H-Cap Extension Study Orchestrator
# ---------------------------------------------------------------------------


def evaluate_short72_asset(
    asset: str,
    *,
    parity_samples_per_exit: int = 12,
) -> dict[str, Any]:
    """Run complete matched-calendar 24H vs 72H study for one asset independently."""
    start = begin_shard()
    print(f"[SHORT72:{asset}] Loading read-only DEV tape, grid, streams, and 24H caches...", flush=True)
    inputs = load_short72_asset_inputs(asset)
    paths = make_short72_paths(asset)
    path_base, path_adv = paths

    oos_rows = inputs.oos_rows
    oos_times = inputs.grid.time[oos_rows]
    n_oos = len(oos_rows)
    row_to_oos_loc = {int(r): loc for loc, r in enumerate(oos_rows.tolist())}
    clean_oos = ~inputs.mark_gap_72h_flag[oos_rows]
    has_mark_gaps = bool((~clean_oos).any())

    # 1) Collect exact union of active (row, side) pairs across all 7 entry families on matched OOS calendar
    active_pairs: set[tuple[int, int]] = set()
    for entry_name in ENTRY_FAMILIES:
        s_arr = inputs.entry_streams[entry_name]
        for r in oos_rows.tolist():
            sd = int(s_arr[r])
            if sd != 0:
                active_pairs.add((r, sd))
    sorted_active_pairs = sorted(active_pairs)
    print(
        f"[SHORT72:{asset}] Matched OOS clocks={n_oos} (last={datetime.fromtimestamp(int(oos_times[-1])/1000, UTC).isoformat()}); "
        f"unique active (clock, side) pairs={len(sorted_active_pairs)}; mark_gap_72h_clocks={int((~clean_oos).sum())}",
        flush=True,
    )

    # Pre-initialize dense payoff arrays (N_oos, 3) with NaN for unpriced shift cells (col 0 = FLAT = 0.0)
    # X0@12H, X0@24H, X3@24H are initialized directly from verified dense 2.5%/5x caches!
    payoffs: dict[str, dict[str, np.ndarray]] = {}
    for ex in ALL_EXITS:
        payoffs[ex] = {}
        for cname in COSTS:
            arr = np.full((n_oos, 3), np.nan, dtype=np.float64)
            arr[:, 0] = 0.0
            payoffs[ex][cname] = arr

    # Populate dense X0@12H, X0@24H from verified RISK_REVAL cache and X3@24H from V15-JOINT cache
    for h, ex_name in ((12, "X0@12H"), (24, "X0@24H")):
        l_col = V15_ACTION_TO_IDX[f"LONG_{h}H"]
        s_col = V15_ACTION_TO_IDX[f"SHORT_{h}H"]
        payoffs[ex_name][BASE_COST][:, 1] = inputs.x0_cache["base_net_r"][oos_rows, l_col]
        payoffs[ex_name][BASE_COST][:, 2] = inputs.x0_cache["base_net_r"][oos_rows, s_col]
        payoffs[ex_name][ADV_COST][:, 1] = inputs.x0_cache["adverse_net_r"][oos_rows, l_col]
        payoffs[ex_name][ADV_COST][:, 2] = inputs.x0_cache["adverse_net_r"][oos_rows, s_col]

    payoffs["X3@24H"][BASE_COST][:, 1] = inputs.x3_24h_cache["base_net_r"][oos_rows, 0]
    payoffs["X3@24H"][BASE_COST][:, 2] = inputs.x3_24h_cache["base_net_r"][oos_rows, 1]
    payoffs["X3@24H"][ADV_COST][:, 1] = inputs.x3_24h_cache["adverse_net_r"][oos_rows, 0]
    payoffs["X3@24H"][ADV_COST][:, 2] = inputs.x3_24h_cache["adverse_net_r"][oos_rows, 1]

    # Restore SOL mark-gap NaN cells in X0@12H, X0@24H, X3@24H using L3 contemporaneous proxy convention
    for ex_name in ("X0@12H", "X0@24H", "X3@24H"):
        nan_mask = ~np.isfinite(payoffs[ex_name][BASE_COST]) | ~np.isfinite(payoffs[ex_name][ADV_COST])
        for loc, col in np.argwhere(nan_mask):
            if col == 0:
                continue
            r = int(oos_rows[loc])
            sd = 1 if col == 1 else -1
            if not inputs.mark_gap_72h_flag[r]:
                raise ResearchError(
                    f"Unexpected non-gap NaN in verified cache for {asset} {ex_name} row={r} side={sd}"
                )
            tkt = _size_base_ticket(inputs, r, sd, path_base)
            ep_b, ep_a = _price_pair_for_exit(inputs, r, sd, ex_name, tkt, paths)
            payoffs[ex_name][BASE_COST][loc, col] = float(ep_b.net_r)
            payoffs[ex_name][ADV_COST][loc, col] = float(ep_a.net_r)

    # 2) Price ALL active pairs across ALL 10 exits (using shared X0(12, 24, 72) in one pass!)
    # Store BASE_PROXY EpisodeResults for active pairs to compute exact L2 holding/exit/X2/funding attribution
    active_base_eps: dict[str, dict[tuple[int, int], EpisodeResult]] = {ex: {} for ex in ALL_EXITS}
    ticket_cache: dict[
        tuple[int, int], tuple[tuple[Decimal, Decimal] | None, Decimal | None, str | None, bool]
    ] = {}

    # Deterministic parity sample indices + per-category parity coverage
    n_act = len(sorted_active_pairs)
    parity_pos_set: set[int] = set()
    if n_act > 0 and parity_samples_per_exit > 0:
        step = max(1, n_act // parity_samples_per_exit)
        for p_i in range(0, n_act, step):
            parity_pos_set.add(p_i)
        parity_pos_set.add(n_act - 1)

    parity_counts: dict[str, Counter[str]] = {ex: Counter() for ex in ALL_EXITS}
    longest_res_ms = 0
    cache_agreement_checks = 0

    for idx_p, (row, side) in enumerate(sorted_active_pairs):
        if idx_p % 512 == 0:
            check_host_memory()
        loc = row_to_oos_loc[row]
        col = 1 if side == 1 else 2
        i = int(inputs.grid.bar_idx[row])
        origin_ms = int(inputs.grid.time[row])
        atr = inputs.grid.atr_4h_dec[row]
        tkt_info = _size_base_ticket(inputs, row, side, path_base)
        ticket_cache[(row, side)] = tkt_info
        tkt, stop_px, rej, sig_mark_ok = tkt_info
        in_sample = idx_p in parity_pos_set

        # Shared X0(12, 24, 72) in one pass (fail closed if signal bar lacks valid mark or ticket!)
        if tkt is None:
            x0_b = {}
            x0_a = {}
            for h, ex_name in ((12, "X0@12H"), (24, "X0@24H"), (72, "X0@72H")):
                ib, ia = _make_infeasible_pair(
                    inputs, row, side, ex_name, stop_px, rej, sig_mark_ok, paths
                )
                x0_b[h] = ib
                x0_a[h] = ia
        else:
            x0_b = price_x0_shared_48h(
                inputs.tape,
                bar_idx=i,
                side=side,
                atr_4h=atr,
                path=path_base,
                horizons=(12, 24, 72),
                ticket_override=tkt,
                strict_mark_gap_unsupported=False,
            )
            x0_a = price_x0_shared_48h(
                inputs.tape,
                bar_idx=i,
                side=side,
                atr_4h=atr,
                path=path_adv,
                horizons=(12, 24, 72),
                ticket_override=tkt,
                strict_mark_gap_unsupported=False,
            )
        for h, ex_name in ((12, "X0@12H"), (24, "X0@24H"), (72, "X0@72H")):
            ep_b, ep_a = x0_b[h], x0_a[h]
            if ep_b.unresolved_tail or ep_a.unresolved_tail:
                raise ResearchError(f"Unresolved tail on {asset} {origin_ms} {ex_name}")
            if ep_b.resolution_ms >= DEV_CUTOFF_MS or ep_a.resolution_ms >= DEV_CUTOFF_MS:
                raise ResearchError(f"Episode crossed Holdout cutoff on {asset} {origin_ms} {ex_name}")
            longest_res_ms = max(longest_res_ms, ep_b.resolution_ms - origin_ms)
            active_base_eps[ex_name][(row, side)] = ep_b
            if ex_name in ("X0@12H", "X0@24H"):
                # Verify exact agreement with verified 2.5%/5x cache
                if not math.isclose(
                    payoffs[ex_name][BASE_COST][loc, col], float(ep_b.net_r), rel_tol=0.0, abs_tol=1e-12
                ) or not math.isclose(
                    payoffs[ex_name][ADV_COST][loc, col], float(ep_a.net_r), rel_tol=0.0, abs_tol=1e-12
                ):
                    raise ResearchError(f"X0 cache agreement mismatch on {asset} {origin_ms} {ex_name}")
                cache_agreement_checks += 2
            else:
                payoffs[ex_name][BASE_COST][loc, col] = float(ep_b.net_r)
                payoffs[ex_name][ADV_COST][loc, col] = float(ep_a.net_r)
                cat = "GAP" if ep_b.mark_gap_exposed else classify_exit_category(ep_b)
                if tkt is not None and (in_sample or parity_counts[ex_name][cat] < 2):
                    _verify_pair_lifecycle_parity(
                        inputs, row, side, ex_name, tkt_info, paths, (ep_b, ep_a)
                    )
                    parity_counts[ex_name][cat] += 2

        # Adaptive exits: X1@24H, X2@24H, X3@24H, X1@72H, X2@72H, X3@72H, X3_PROT@72H
        for ex_name in ("X1@24H", "X2@24H", "X3@24H", "X1@72H", "X2@72H", "X3@72H", "X3_PROT@72H"):
            ep_b, ep_a = _price_pair_for_exit(inputs, row, side, ex_name, tkt_info, paths)
            longest_res_ms = max(longest_res_ms, ep_b.resolution_ms - origin_ms)
            active_base_eps[ex_name][(row, side)] = ep_b
            if ex_name == "X3@24H":
                if not math.isclose(
                    payoffs[ex_name][BASE_COST][loc, col], float(ep_b.net_r), rel_tol=0.0, abs_tol=1e-12
                ) or not math.isclose(
                    payoffs[ex_name][ADV_COST][loc, col], float(ep_a.net_r), rel_tol=0.0, abs_tol=1e-12
                ):
                    raise ResearchError(f"X3@24H cache agreement mismatch on {asset} {origin_ms}")
                cache_agreement_checks += 2
            else:
                payoffs[ex_name][BASE_COST][loc, col] = float(ep_b.net_r)
                payoffs[ex_name][ADV_COST][loc, col] = float(ep_a.net_r)
                if ex_name == "X3_PROT@72H":
                    cat = (
                        "GAP"
                        if ep_b.mark_gap_exposed
                        else (ep_b.exit_reason if ep_b.exit_reason.startswith("X3P_") else classify_exit_category(ep_b))
                    )
                elif ex_name in ("X2@24H", "X2@72H") and ep_b.x2_diag and ep_b.x2_diag.runner_armed:
                    cat = f"X2_{ep_b.x2_diag.runner_exit_reason or 'RUNNER'}"
                else:
                    cat = "GAP" if ep_b.mark_gap_exposed else classify_exit_category(ep_b)
                if tkt is not None and (in_sample or parity_counts[ex_name][cat] < 2):
                    _verify_pair_lifecycle_parity(
                        inputs, row, side, ex_name, tkt_info, paths, (ep_b, ep_a)
                    )
                    parity_counts[ex_name][cat] += 2

    if longest_res_ms > PURGE_72H_MS:
        raise ResearchError(
            f"Longest contractual resolution {longest_res_ms} ms exceeded PURGE_72H_MS ({PURGE_72H_MS})"
        )
    ep_parity_total = sum(sum(c.values()) for c in parity_counts.values())
    print(
        f"[SHORT72:{asset}] Active pricing complete (longest_res={longest_res_ms / MS_1H:.2f}h, "
        f"episode_parity={ep_parity_total} checks, 0 mismatches). Running L3 suite...",
        flush=True,
    )

    # 3) Run ALL L3 Single-Slot Accounts on the exact matched 72H-safe OOS calendar
    l3_accounts: dict[str, dict[str, L3AccountResult]] = {BASE_COST: {}, ADV_COST: {}}
    l3_summaries: dict[str, dict[str, dict[str, Any]]] = {BASE_COST: {}, ADV_COST: {}}
    l3_clean_weekly: dict[str, dict[str, dict[int, float]]] = {BASE_COST: {}, ADV_COST: {}}
    l3_signal_catalog: dict[str, list[L3Signal]] = {
        PEER_CASH: [],
        PEER_MOM: _build_l3_signals(inputs, inputs.momentum_sides, "X0@12H"),
        PEER_CONST: _build_constant_peer_signals(inputs),
    }
    l3_cap_hours: dict[str, int] = {
        PEER_CASH: 0,
        PEER_MOM: 12,
        PEER_CONST: 24,
    }
    for entry_name in ENTRY_FAMILIES:
        sides = inputs.entry_streams[entry_name]
        for ex_name in ALL_EXITS:
            pol_key = f"{entry_name}:{ex_name}"
            l3_signal_catalog[pol_key] = _build_l3_signals(inputs, sides, ex_name)
            l3_cap_hours[pol_key] = EXIT_SPECS[ex_name].cap_hours

    for idx_pol, (pol_key, sigs) in enumerate(l3_signal_catalog.items()):
        if idx_pol % 15 == 0:
            check_host_memory()
        cap_h = l3_cap_hours[pol_key]
        # Build gap-free signals if needed (only on assets with mark gaps, i.e., SOL)
        sigs_clean: list[L3Signal] | None = None
        if has_mark_gaps:
            if pol_key == PEER_CASH:
                sigs_clean = []
            elif pol_key == PEER_MOM:
                sigs_clean = _build_l3_signals(
                    inputs, inputs.momentum_sides, "X0@12H", suppress_mask=inputs.mark_gap_72h_flag
                )
            elif pol_key == PEER_CONST:
                sigs_clean = _build_constant_peer_signals(
                    inputs, suppress_mask=inputs.mark_gap_72h_flag
                )
            else:
                e_name, ex_name = pol_key.split(":", 1)
                sigs_clean = _build_l3_signals(
                    inputs,
                    inputs.entry_streams[e_name],
                    ex_name,
                    suppress_mask=inputs.mark_gap_72h_flag,
                )

        for cname, path_c in zip(COSTS, paths, strict=True):
            acc = run_l3_account_short72(
                inputs.tape,
                sigs,
                path_c,
                policy_name=f"{pol_key}:{cname}",
                start_ms=OOS_START_MS,
                end_exclusive_ms=DEV_CUTOFF_MS,
                engine="fast",
            )
            l3_accounts[cname][pol_key] = acc
            summ = _summarize_l3_account(acc, path_c, cap_hours=cap_h)
            if has_mark_gaps:
                assert sigs_clean is not None
                if len(sigs_clean) == len(sigs) and not acc.mark_gap_exposed_trades:
                    safe_acc = acc
                else:
                    safe_acc = run_l3_account_short72(
                        inputs.tape,
                        sigs_clean,
                        path_c,
                        policy_name=f"{pol_key}:{cname}:GAP_FREE",
                        start_ms=OOS_START_MS,
                        end_exclusive_ms=DEV_CUTOFF_MS,
                        engine="fast",
                    )
                    if safe_acc.mark_gap_exposed_trades:
                        raise ResearchError(
                            f"Incomplete 72H gap exclusion on {asset} {pol_key}: "
                            f"{len(safe_acc.mark_gap_exposed_trades)} exposed trades remain"
                        )
                summ["gap_free"] = _summarize_l3_account(safe_acc, path_c, cap_hours=cap_h)
                l3_clean_weekly[cname][pol_key] = safe_acc.weekly_returns
            l3_summaries[cname][pol_key] = summ

    # Compute paired LBWO leads for every L3 policy
    v15_refs = V15_JOINT_24H_REFS[asset]
    for cname in COSTS:
        for pol_key in l3_signal_catalog:
            wk_cand = l3_accounts[cname][pol_key].weekly_returns
            refs_to_compare: list[str] = [*L3_PEERS, *v15_refs]
            if ":" in pol_key and not pol_key.startswith("PEER:"):
                e_name, ex_name = pol_key.split(":", 1)
                refs_to_compare.append(f"{e_name}:X3@24H")
                if ex_name in MATCHED_24H_EXIT_MAP:
                    refs_to_compare.append(f"{e_name}:{MATCHED_24H_EXIT_MAP[ex_name]}")
                peer_entry = ENTRY_PEER_MAP.get(e_name)
                if peer_entry is not None:
                    refs_to_compare.append(f"{peer_entry}:{ex_name}")
            lbwo_map: dict[str, dict[str, Any]] = {}
            for ref in dict.fromkeys(refs_to_compare):
                lbwo_map[ref] = leave_best_week_out_lead(
                    wk_cand, l3_accounts[cname][ref].weekly_returns
                )
            l3_summaries[cname][pol_key]["lbwo_leads"] = lbwo_map

            if has_mark_gaps:
                wk_clean_cand = l3_clean_weekly[cname][pol_key]
                lbwo_clean: dict[str, dict[str, Any]] = {}
                for ref in dict.fromkeys(refs_to_compare):
                    lbwo_clean[ref] = leave_best_week_out_lead(
                        wk_clean_cand, l3_clean_weekly[cname][ref]
                    )
                l3_summaries[cname][pol_key]["gap_free"]["lbwo_leads"] = lbwo_clean

    # 4) Native lifecycle.replay Full L3 Account Parity Verification (0 mismatches)
    top_72h_pol = max(
        (f"{e}:{x}" for e in ENTRY_FAMILIES for x in EXT_72H_EXITS),
        key=lambda k: l3_summaries[ADV_COST][k]["net_return"],
    )
    l3_parity_targets = list(
        dict.fromkeys(
            [
                "M1_COMP_BO_Q40:X3@72H",
                "M1_COMP_BO_Q40:X3_PROT@72H",
                "M1_COMP_BO_Q40:X2@72H",
                top_72h_pol,
            ]
        )
    )
    l3_parity_audits: list[dict[str, Any]] = []
    l3_parity_keys = (
        "final_nav",
        "filled_trades",
        "displaced_signals",
        "gross_usdt",
        "fees_usdt",
        "impact_usdt",
        "funding_usdt",
    )
    for pol_key in l3_parity_targets:
        sigs = l3_signal_catalog[pol_key]
        for cname, path_c in zip(COSTS, paths, strict=True):
            check_host_memory()
            fast_acc = l3_accounts[cname][pol_key]
            direct_acc = run_l3_account_short72(
                inputs.tape,
                sigs,
                path_c,
                policy_name=f"{pol_key}:{cname}:LIFECYCLE_CHECK",
                start_ms=OOS_START_MS,
                end_exclusive_ms=DEV_CUTOFF_MS,
                allow_flat_skip=True,
                engine="lifecycle",
            )
            for k in l3_parity_keys:
                if fast_acc.metrics[k] != direct_acc.metrics[k]:
                    raise ResearchError(
                        f"L3 lifecycle parity mismatch on {asset} {pol_key} {cname} field {k}: "
                        f"fast={fast_acc.metrics[k]!r} != direct={direct_acc.metrics[k]!r}"
                    )
            if len(fast_acc.trades) != len(direct_acc.trades):
                raise ResearchError(f"L3 trade count mismatch on {asset} {pol_key} {cname}")
            for ft, dt in zip(fast_acc.trades, direct_acc.trades, strict=True):
                if (
                    ft.decision_ms,
                    ft.exit_reason,
                    ft.holding_ms,
                    ft.net_usdt,
                    ft.gross_usdt,
                    ft.fees_usdt,
                    ft.funding_usdt,
                ) != (
                    dt.decision_ms,
                    dt.exit_reason,
                    dt.holding_ms,
                    dt.net_usdt,
                    dt.gross_usdt,
                    dt.fees_usdt,
                    dt.funding_usdt,
                ):
                    raise ResearchError(
                        f"L3 Decimal trade mismatch on {asset} {pol_key} {cname} at {ft.decision_ms}"
                    )
            l3_parity_audits.append(
                {
                    "policy": pol_key,
                    "cost": cname,
                    "mismatches": 0,
                    "max_dd_diff": abs(
                        fast_acc.metrics["max_drawdown"] - direct_acc.metrics["max_drawdown"]
                    ),
                    **{k: direct_acc.metrics[k] for k in l3_parity_keys},
                }
            )
    print(
        f"[SHORT72:{asset}] L3 suite ({len(l3_signal_catalog)*2} accounts) + "
        f"{len(l3_parity_audits)} native L3 lifecycle parity checks PASSED. Running 19-shift nulls...",
        flush=True,
    )

    # 5) 19-Shift ACTIVITY_MATCHED Null Checks (all positive ADVERSE L3 + mandatory families + cached 24H)
    shift_src_idx = build_19shift_source_indices(oos_times)
    null_targets_by_exit: dict[str, set[str]] = {ex: set() for ex in ALL_EXITS}
    mandatory_set = set(MANDATORY_NULL_ENTRIES[asset])
    for entry_name in ENTRY_FAMILIES:
        for ex_name in ALL_EXITS:
            pol_key = f"{entry_name}:{ex_name}"
            adv_l3_ret = l3_summaries[ADV_COST][pol_key]["net_return"]
            if (
                ex_name in ("X0@12H", "X0@24H", "X3@24H")
                or entry_name in mandatory_set
                or adv_l3_ret > 0.0
            ):
                null_targets_by_exit[ex_name].add(entry_name)

    # Collect and price ONLY the missing (row, side) shift destination cells needed per exit!
    extra_pairs_priced: dict[str, int] = {}
    for ex_name in ("X1@24H", "X2@24H", "X0@72H", "X1@72H", "X2@72H", "X3@72H", "X3_PROT@72H"):
        target_entries = sorted(null_targets_by_exit[ex_name])
        needed_loc_col: set[tuple[int, int]] = set()
        for entry_name in target_entries:
            oos_s = inputs.entry_streams[entry_name][oos_rows]
            cols = np.where(oos_s == 1, 1, np.where(oos_s == -1, 2, 0))
            shifted_cols = cols[shift_src_idx]  # [19, N_oos]
            for col in (1, 2):
                hit_locs = np.flatnonzero((cols == col) | (shifted_cols == col).any(axis=0))
                missing = hit_locs[~np.isfinite(payoffs[ex_name][BASE_COST][hit_locs, col])]
                for loc in missing.tolist():
                    needed_loc_col.add((loc, col))
        sorted_missing = sorted(needed_loc_col)
        extra_pairs_priced[ex_name] = len(sorted_missing)
        for idx_m, (loc, col) in enumerate(sorted_missing):
            if idx_m % 1024 == 0:
                check_host_memory()
            r = int(oos_rows[loc])
            sd = 1 if col == 1 else -1
            if (r, sd) not in ticket_cache:
                ticket_cache[(r, sd)] = _size_base_ticket(inputs, r, sd, path_base)
            tkt_info = ticket_cache[(r, sd)]
            ep_b, ep_a = _price_pair_for_exit(inputs, r, sd, ex_name, tkt_info, paths)
            longest_res_ms = max(longest_res_ms, ep_b.resolution_ms - int(inputs.grid.time[r]))
            payoffs[ex_name][BASE_COST][loc, col] = float(ep_b.net_r)
            payoffs[ex_name][ADV_COST][loc, col] = float(ep_a.net_r)
        print(
            f"[SHORT72:{asset}] Null shift pricing {ex_name}: +{len(sorted_missing)} pairs "
            f"({len(target_entries)} entries)",
            flush=True,
        )

    # 6) Assemble L2 metrics, paired 72H - 24H deltas, X2 attribution, and 19-shift null results
    cells: dict[str, dict[str, Any]] = {}
    for entry_name in ENTRY_FAMILIES:
        oos_s = inputs.entry_streams[entry_name][oos_rows]
        cols = np.where(oos_s == 1, 1, np.where(oos_s == -1, 2, 0))
        row_idx = np.arange(n_oos, dtype=np.int64)
        active_mask = oos_s != 0
        n_active = int(active_mask.sum())

        # Pre-extract per-clock vectors for all 10 exits x 2 costs for clean paired contrasts
        entry_vecs: dict[tuple[str, str], np.ndarray] = {}
        for ex_name in ALL_EXITS:
            for cname in COSTS:
                vec = payoffs[ex_name][cname][row_idx, cols]
                if not np.isfinite(vec).all():
                    raise ResearchError(f"Non-finite L2 active payoff on {asset} {entry_name}:{ex_name}")
                entry_vecs[(ex_name, cname)] = vec

        for ex_name in ALL_EXITS:
            pol_key = f"{entry_name}:{ex_name}"
            spec = EXIT_SPECS[ex_name]
            matched_24 = MATCHED_24H_EXIT_MAP.get(ex_name)
            l2_block: dict[str, Any] = {}

            for cname in COSTS:
                vec = entry_vecs[(ex_name, cname)]
                v_x3_24 = entry_vecs[("X3@24H", cname)]
                st_all = block_stats(oos_times, vec)
                st_act = block_stats(oos_times[active_mask], vec[active_mask])
                st_vs_x3_24 = block_stats(oos_times, vec - v_x3_24)
                st_vs_same_24 = (
                    block_stats(oos_times, vec - entry_vecs[(matched_24, cname)])
                    if matched_24 is not None
                    else None
                )

                null_res: dict[str, Any] | None = None
                gap_free_l2: dict[str, Any] | None = None
                if entry_name in null_targets_by_exit[ex_name]:
                    null_res = compute_19shift_null_from_payoffs(
                        oos_times, oos_s, payoffs[ex_name][cname], shift_src_idx
                    )
                if has_mark_gaps:
                    vec_clean = np.where(clean_oos, vec, 0.0)
                    act_clean = active_mask & clean_oos
                    gf_null = None
                    if entry_name in null_targets_by_exit[ex_name]:
                        safe_mat = np.where(clean_oos[:, None], payoffs[ex_name][cname], 0.0)
                        gf_null = compute_19shift_null_from_payoffs(
                            oos_times, oos_s, safe_mat, shift_src_idx
                        )
                    gap_free_l2 = {
                        "mean_r_per_clock": block_stats(oos_times, vec_clean),
                        "active_only": block_stats(oos_times[act_clean], vec[act_clean]),
                        "vs_X3@24H": block_stats(
                            oos_times, np.where(clean_oos, vec - v_x3_24, 0.0)
                        ),
                        "vs_matched_24H": (
                            block_stats(
                                oos_times,
                                np.where(clean_oos, vec - entry_vecs[(matched_24, cname)], 0.0),
                            )
                            if matched_24 is not None
                            else None
                        ),
                        "null_19shift": gf_null,
                    }

                l2_block[cname] = {
                    "mean_r_per_clock": st_all,
                    "active_only": st_act,
                    "vs_X3@24H": st_vs_x3_24,
                    "vs_matched_24H": st_vs_same_24,
                    "null_19shift": null_res,
                    "gap_free": gap_free_l2,
                }

            # L2 active-episode holding/exit attribution & X2 attribution
            ep_list = [
                active_base_eps[ex_name][(int(r), int(inputs.entry_streams[entry_name][r]))]
                for r in oos_rows.tolist()
                if int(inputs.entry_streams[entry_name][r]) != 0
            ]
            l2_hold = summarize_holding_and_exits(ep_list, cap_hours=spec.cap_hours)
            x2_attr = (
                summarize_x2_attribution(
                    inputs.grid,
                    inputs.entry_streams[entry_name],
                    oos_rows,
                    active_base_eps[ex_name],
                )
                if spec.kind == "X2"
                else None
            )

            cells[pol_key] = {
                "entry": entry_name,
                "exit": ex_name,
                "cap_hours": spec.cap_hours,
                "is_72h": ex_name in EXT_72H_EXITS,
                "matched_24h_exit": matched_24,
                "peer_entry": ENTRY_PEER_MAP.get(entry_name),
                "oos_active_signals": n_active,
                "oos_long_signals": int((oos_s == 1).sum()),
                "oos_short_signals": int((oos_s == -1).sum()),
                "L2": l2_block,
                "L2_holding_and_exits": l2_hold,
                "X2_attribution": x2_attr,
                "L3": {
                    BASE_COST: l3_summaries[BASE_COST][pol_key],
                    ADV_COST: l3_summaries[ADV_COST][pol_key],
                },
            }

    # 7) Economic Screen & Per-Asset Upgrade vs Retain-24H Verdict
    def _screen_failures(pol_key: str, *, clean: bool = False) -> list[str]:
        row = cells[pol_key]
        fails: list[str] = []
        for cname in COSTS:
            l2_c = row["L2"][cname]["gap_free"] if (clean and has_mark_gaps) else row["L2"][cname]
            l3_c = row["L3"][cname]["gap_free"] if (clean and has_mark_gaps) else row["L3"][cname]
            mean_r = l2_c["mean_r_per_clock"]["mean"]
            if mean_r is None or mean_r <= 0.0:
                fails.append(f"{cname} L2<=0")
            n19 = l2_c["null_19shift"]
            if n19 is None:
                fails.append(f"{cname} missing_19shift_null")
            else:
                lift = n19["paired_lift_r"]
                t7 = n19["t_7d"]
                if lift is None or lift <= 0.0:
                    fails.append(f"{cname} null_lift<=0")
                if cname == ADV_COST and (t7 is None or t7 <= 1.0):
                    fails.append("ADV null_t_7d<=1.0")
            for p_ref in L3_PEERS:
                p_l3 = (
                    l3_summaries[cname][p_ref]["gap_free"]
                    if (clean and has_mark_gaps)
                    else l3_summaries[cname][p_ref]
                )
                if l3_c["net_return"] <= p_l3["net_return"]:
                    fails.append(f"{cname} L3<={p_ref}")
                if cname == ADV_COST and l3_c["lbwo_leads"][p_ref]["lbwo_return_lead"] <= 0.0:
                    fails.append(f"ADV LBWO<={p_ref}")
        return fails

    clearing_24h: list[str] = []
    clearing_72h: list[str] = []
    for pol_key, row in cells.items():
        raw_fails = _screen_failures(pol_key, clean=False)
        gf_fails = _screen_failures(pol_key, clean=True) if has_mark_gaps else []
        all_fails = list(raw_fails)
        if has_mark_gaps and gf_fails and not raw_fails:
            all_fails.append("gap_free_sensitivity_fail")
        row["screen"] = {
            "passed": len(all_fails) == 0,
            "failures": all_fails,
            "raw_failures": raw_fails,
            "gap_free_failures": gf_fails,
        }
        if not all_fails:
            if row["is_72h"]:
                clearing_72h.append(pol_key)
            else:
                clearing_24h.append(pol_key)

    # Check each clearing 72H candidate against EVERY V15-JOINT 24H reference for this asset
    def _beats_ref_on_adverse(cand_key: str, ref_key: str, *, clean: bool = False) -> dict[str, Any]:
        c_row, r_row = cells[cand_key], cells[ref_key]
        c_l2 = c_row["L2"][ADV_COST]["gap_free"] if (clean and has_mark_gaps) else c_row["L2"][ADV_COST]
        r_l2 = r_row["L2"][ADV_COST]["gap_free"] if (clean and has_mark_gaps) else r_row["L2"][ADV_COST]
        c_l3 = c_row["L3"][ADV_COST]["gap_free"] if (clean and has_mark_gaps) else c_row["L3"][ADV_COST]
        r_l3 = r_row["L3"][ADV_COST]["gap_free"] if (clean and has_mark_gaps) else r_row["L3"][ADV_COST]
        l2_diff = float(c_l2["mean_r_per_clock"]["mean"] - r_l2["mean_r_per_clock"]["mean"])
        l3_diff = float(c_l3["net_return"] - r_l3["net_return"])
        lbwo_lead = float(c_l3["lbwo_leads"][ref_key]["lbwo_return_lead"])
        dd_diff = float(c_l3["max_drawdown"] - r_l3["max_drawdown"])
        disp_diff = float(c_l3["displacement_rate"] - r_l3["displacement_rate"])
        c_rdd = return_to_dd_ratio(c_l3["net_return"], c_l3["max_drawdown"])
        r_rdd = return_to_dd_ratio(r_l3["net_return"], r_l3["max_drawdown"])
        return {
            "ref": ref_key,
            "adv_l2_diff": l2_diff,
            "adv_l3_return_diff": l3_diff,
            "adv_lbwo_lead": lbwo_lead,
            "adv_max_dd_diff": dd_diff,
            "adv_rdd_cand": c_rdd,
            "adv_rdd_ref": r_rdd,
            "displacement_rate_diff": disp_diff,
            "beats_all_three": bool(l2_diff > 0.0 and l3_diff > 0.0 and lbwo_lead > 0.0),
        }

    upgrade_candidates: list[dict[str, Any]] = []
    for pol_key in sorted(
        clearing_72h,
        key=lambda k: (
            cells[k]["L3"][ADV_COST]["net_return"],
            cells[k]["L2"][ADV_COST]["mean_r_per_clock"]["mean"],
        ),
        reverse=True,
    ):
        vs_refs = {ref: _beats_ref_on_adverse(pol_key, ref, clean=False) for ref in v15_refs}
        vs_refs_gf = (
            {ref: _beats_ref_on_adverse(pol_key, ref, clean=True) for ref in v15_refs}
            if has_mark_gaps
            else None
        )
        beats_all_raw = all(v["beats_all_three"] for v in vs_refs.values())
        beats_all_gf = (
            all(v["beats_all_three"] for v in vs_refs_gf.values())
            if vs_refs_gf is not None
            else True
        )
        if beats_all_raw and beats_all_gf:
            upgrade_candidates.append(
                {
                    "policy": pol_key,
                    "adv_l2_mean": cells[pol_key]["L2"][ADV_COST]["mean_r_per_clock"]["mean"],
                    "adv_l3_return": cells[pol_key]["L3"][ADV_COST]["net_return"],
                    "adv_max_dd": cells[pol_key]["L3"][ADV_COST]["max_drawdown"],
                    "adv_return_to_dd": cells[pol_key]["L3"][ADV_COST]["return_to_dd"],
                    "displacement_rate": cells[pol_key]["L3"][ADV_COST]["displacement_rate"],
                    "stub_2026_return": cells[pol_key]["L3"][ADV_COST]["stub_2026_return"],
                    "stub_2026_max_dd": cells[pol_key]["L3"][ADV_COST]["stub_2026_max_drawdown"],
                    "null_t_7d": cells[pol_key]["L2"][ADV_COST]["null_19shift"]["t_7d"],
                    "null_t_14d": cells[pol_key]["L2"][ADV_COST]["null_19shift"]["t_14d"],
                    "vs_v15_joint_refs": vs_refs,
                    "vs_v15_joint_refs_gap_free": vs_refs_gf,
                }
            )

    best_72h_overall = max(
        (f"{e}:{x}" for e in ENTRY_FAMILIES for x in EXT_72H_EXITS),
        key=lambda k: (
            cells[k]["screen"]["passed"],
            cells[k]["L3"][ADV_COST]["net_return"],
        ),
    )
    best_24h_overall = max(
        (f"{e}:{x}" for e in ENTRY_FAMILIES for x in BASE_24H_EXITS),
        key=lambda k: (
            cells[k]["screen"]["passed"],
            cells[k]["L3"][ADV_COST]["net_return"],
        ),
    )

    if upgrade_candidates:
        champ_72 = upgrade_candidates[0]
        # Flag DD/displacement risk honestly if DD increases by > 10pp or R/DD degrades
        ref_primary = v15_refs[-1]  # Strongest 24H V15-JOINT rule (Q40:X3@24H)
        ref_cmp = champ_72["vs_v15_joint_refs"][ref_primary]
        dd_tolerable = ref_cmp["adv_max_dd_diff"] <= 0.10 and (
            ref_cmp["adv_rdd_cand"] is not None
            and ref_cmp["adv_rdd_ref"] is not None
            and ref_cmp["adv_rdd_cand"] >= ref_cmp["adv_rdd_ref"] * 0.90
        )
        verdict_code = "UPGRADE_TO_72H" if dd_tolerable else "UPGRADE_CANDIDATE_DD_CAUTION"
        recommended_policy = champ_72["policy"] if dd_tolerable else ref_primary
    else:
        verdict_code = "RETAIN_24H"
        recommended_policy = v15_refs[-1]

    verdict = {
        "asset": asset,
        "verdict": verdict_code,
        "recommended_policy": recommended_policy,
        "v15_joint_24h_refs": list(v15_refs),
        "clearing_24h_count": len(clearing_24h),
        "clearing_24h": clearing_24h,
        "clearing_72h_count": len(clearing_72h),
        "clearing_72h": clearing_72h,
        "best_24h_cell": best_24h_overall,
        "best_72h_cell": best_72h_overall,
        "best_72h_vs_v15_joint_refs": {
            ref: _beats_ref_on_adverse(best_72h_overall, ref, clean=False) for ref in v15_refs
        },
        "upgrade_candidates": upgrade_candidates,
    }

    # Explicit SOL/asset mark-gap audit summary
    mark_gap_windows = [
        {
            "open_ms": lo,
            "close_ms": hi,
            "open_utc": datetime.fromtimestamp(lo / 1000, UTC).isoformat(),
            "close_utc": datetime.fromtimestamp(hi / 1000, UTC).isoformat(),
        }
        for lo, hi in inputs.tape.mark_gap_windows()
    ]
    exposed_l3_policies = [
        {
            "policy": pol_key,
            "base_count": l3_summaries[BASE_COST][pol_key]["mark_gap_exposed_count"],
            "base_raw_return": l3_summaries[BASE_COST][pol_key]["net_return"],
            "base_gap_free_return": (
                l3_summaries[BASE_COST][pol_key]["gap_free"]["net_return"] if has_mark_gaps else None
            ),
            "adverse_count": l3_summaries[ADV_COST][pol_key]["mark_gap_exposed_count"],
            "adverse_raw_return": l3_summaries[ADV_COST][pol_key]["net_return"],
            "adverse_gap_free_return": (
                l3_summaries[ADV_COST][pol_key]["gap_free"]["net_return"] if has_mark_gaps else None
            ),
        }
        for pol_key in l3_signal_catalog
        if (
            l3_summaries[BASE_COST][pol_key]["mark_gap_exposed_count"] > 0
            or l3_summaries[ADV_COST][pol_key]["mark_gap_exposed_count"] > 0
        )
    ]

    shard_resources = finish_shard(start)
    print(
        f"[SHORT72:{asset}] DONE verdict={verdict_code} best_72h={best_72h_overall} "
        f"resources={shard_resources}",
        flush=True,
    )

    report = {
        "asset": asset,
        "config": SHORT72_CONFIG.as_dict(),
        "calendar": {
            "oos_start_ms": int(OOS_START_MS),
            "oos_end_exclusive_ms": int(OOS_72H_FULL_DAY_END_EXCL_MS),
            "last_oos_clock_ms": int(oos_times[-1]),
            "last_oos_clock_utc": datetime.fromtimestamp(int(oos_times[-1]) / 1000, UTC).isoformat(),
            "oos_clocks": n_oos,
            "purge_72h_ms": int(PURGE_72H_MS),
            "dev_cutoff_ms": int(DEV_CUTOFF_MS),
            "longest_contractual_resolution_ms": int(longest_res_ms),
            "longest_contractual_resolution_hours": round(float(longest_res_ms / MS_1H), 4),
        },
        "sources": {
            "tape_source": inputs.tape_source,
            "mech_source": inputs.mech_source,
            "x0_cache_sha256": inputs.x0_cache_sha256,
            "x3_24h_cache_sha256": inputs.x3_24h_cache_sha256,
        },
        "q40_causal_audit": inputs.q40_audit,
        "q40_oos_diffs_vs_joint_50h": inputs.q40_oos_diffs_vs_joint_50h,
        "constant_peer_log": inputs.constant_peer_log,
        "parity": {
            "episode_checks_total": int(ep_parity_total),
            "episode_checks_by_exit": {ex: dict(c) for ex, c in parity_counts.items()},
            "episode_mismatches": 0,
            "cache_agreement_checks": int(cache_agreement_checks),
            "l3_lifecycle_audits": l3_parity_audits,
            "l3_mismatches": 0,
            "extra_null_pairs_priced": extra_pairs_priced,
        },
        "mark_gap_audit": {
            "has_natural_mark_gaps": has_mark_gaps,
            "mark_gap_windows": mark_gap_windows,
            "oos_72h_gap_clocks": int((~clean_oos).sum()),
            "exposed_l3_policies_count": len(exposed_l3_policies),
            "exposed_l3_policies": exposed_l3_policies,
        },
        "peers": {
            p_key: {
                BASE_COST: l3_summaries[BASE_COST][p_key],
                ADV_COST: l3_summaries[ADV_COST][p_key],
            }
            for p_key in L3_PEERS
        },
        "cells": cells,
        "verdict": verdict,
        "resources": shard_resources,
    }
    gc.collect()
    return report


__all__ = [
    "build_19shift_source_indices",
    "classify_exit_category",
    "classify_exit_time_bucket",
    "compute_19shift_null_from_payoffs",
    "evaluate_short72_asset",
    "summarize_holding_and_exits",
]
