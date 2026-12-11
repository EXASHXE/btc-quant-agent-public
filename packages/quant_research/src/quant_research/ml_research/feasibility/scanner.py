"""Outcome-blind, occupancy-free candidate event scanner and fold eligibility engine (M01 / M03)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..._common import ResearchError, digest, jsonable
from ...ml_data.joins import asof_join_frame
from ...records import LookaheadError
from .contracts import (
    AUX_CLOCK_PREFIXES,
    CANONICAL_FOLDS,
    CV_START_MS,
    FORBIDDEN_OUTCOME_OR_RAW_PRICE_COLUMNS,
    HIGHER_FRAME_STALENESS_MS,
    HOLDOUT_CUTOFF_MS,
    CandidateRuleSpec,
    FeatureAblationSpec,
    FoldSpec,
    global_block_id,
    next_eligible_5m_open_ms,
)


@dataclass(frozen=True, slots=True)
class SymbolScanResult:
    """Outcome-blind candidate event stream and funnel telemetry for one symbol."""

    symbol: str
    events: pd.DataFrame
    funnel: dict[str, Any]
    clock_audit: dict[str, Any]


def _assert_outcome_blind_columns(df: pd.DataFrame, label: str) -> None:
    """Fail closed if any raw OHLCV price or forward-return/outcome column is supplied."""
    bad = sorted(FORBIDDEN_OUTCOME_OR_RAW_PRICE_COLUMNS.intersection(df.columns))
    if bad:
        raise ResearchError(
            f"Outcome-blind scanner ({label}) received forbidden raw-price/outcome columns: {bad}"
        )


def _validate_causal_1h_frame(df: pd.DataFrame, symbol: str, expected_bar_width_ms: int) -> pd.DataFrame:
    """Validate strictly causal closed-bar clock invariants on a 1h feature frame."""
    _assert_outcome_blind_columns(df, f"{symbol}/1h")
    required = (
        "open_ms",
        "close_ms",
        "available_ms",
        "bar_width_ms",
        "bb_width_pct_rank_60",
        "vol_compression_ratio_6_60",
        "donchian_pos_20",
        "log_return_1",
        "atr_pct_14",
    )
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ResearchError(f"{symbol}/1h frame missing required feature/clock columns: {missing}")
    if df.empty:
        return df.copy()

    work = df.sort_values(["available_ms"], kind="mergesort").reset_index(drop=True)
    open_ms = work["open_ms"].to_numpy(dtype="int64", copy=False)
    close_ms = work["close_ms"].to_numpy(dtype="int64", copy=False)
    avail_ms = work["available_ms"].to_numpy(dtype="int64", copy=False)
    bw_ms = work["bar_width_ms"].to_numpy(dtype="int64", copy=False)

    if (open_ms >= close_ms).any():
        raise LookaheadError(f"{symbol}/1h has open_ms >= close_ms")
    if (avail_ms < close_ms).any():
        raise LookaheadError(f"{symbol}/1h has available_ms < close_ms (causal lookahead)")
    if (avail_ms >= HOLDOUT_CUTOFF_MS).any():
        raise ResearchError(
            f"{symbol}/1h violates sealed holdout cutoff (>= {HOLDOUT_CUTOFF_MS})"
        )
    if (bw_ms != expected_bar_width_ms).any():
        raise ResearchError(
            f"{symbol}/1h contains unexpected bar_width_ms != {expected_bar_width_ms}"
        )
    if len(avail_ms) > 1 and (np.diff(avail_ms) <= 0).any():
        raise ResearchError(f"{symbol}/1h available_ms is not strictly increasing")

    # Verify all embedded DATA04 auxiliary clock ages are non-negative when present.
    for pfx in AUX_CLOCK_PREFIXES:
        age_col = f"{pfx}_age_ms"
        if age_col in work.columns:
            ages = pd.to_numeric(work[age_col], errors="coerce")
            valid_ages = ages.dropna()
            if (valid_ages < 0).any():
                raise LookaheadError(
                    f"{symbol}/1h contains negative aux age in {age_col} (lookahead violation)"
                )
    return work


def _attach_higher_frame_context(
    anchor_df: pd.DataFrame,
    ctx_df: pd.DataFrame | None,
    *,
    frame_label: str,
    prefix: str,
    columns: Sequence[str],
    max_staleness_ms: int,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Attach higher-frame (4h / 1d) causal context strictly as-of ctx.available_ms <= anchor.available_ms."""
    if ctx_df is None or ctx_df.empty:
        out = anchor_df.copy()
        for col in columns:
            out[f"{prefix}{col}"] = np.nan
        out[f"{prefix}available_ms"] = pd.Series(pd.NA, index=out.index, dtype="Int64")
        out[f"{prefix}age_ms"] = pd.Series(pd.NA, index=out.index, dtype="Int64")
        out[f"{prefix}is_available"] = False
        return out, {
            "present": False,
            "matched_rows": 0,
            "total_rows": len(out),
            "match_rate": 0.0,
            "max_age_ms": None,
            "clock_violations": 0,
        }

    _assert_outcome_blind_columns(ctx_df, f"ctx_{frame_label}")
    ctx_work = ctx_df.sort_values(["available_ms"], kind="mergesort").reset_index(drop=True)
    ctx_avail = ctx_work["available_ms"].to_numpy(dtype="int64", copy=False)
    if (ctx_avail >= HOLDOUT_CUTOFF_MS).any():
        raise ResearchError(
            f"Higher-frame {frame_label} context violates holdout cutoff (>= {HOLDOUT_CUTOFF_MS})"
        )
    if "close_ms" in ctx_work.columns:
        ctx_close = ctx_work["close_ms"].to_numpy(dtype="int64", copy=False)
        if (ctx_avail < ctx_close).any():
            raise LookaheadError(f"Higher-frame {frame_label} has available_ms < close_ms")

    # Preserve exact joined ctx available_ms as a value column so every candidate verifies ctx_avail <= decision_ms.
    ctx_for_join = ctx_work.loc[:, ["available_ms", *[c for c in columns if c in ctx_work.columns]]].copy()
    ctx_for_join["src_available_ms"] = ctx_for_join["available_ms"].astype("int64")

    joined, cov = asof_join_frame(
        anchor_df,
        ctx_for_join,
        prefix=prefix,
        on="available_ms",
        columns=("src_available_ms", *columns),
        max_staleness_ms=max_staleness_ms,
        allow_exact_matches=True,
        include_age_ms=True,
        include_availability_flag=True,
        delayed_policy="reject",
        event_time_col=None,
    )
    joined = joined.rename(columns={f"{prefix}src_available_ms": f"{prefix}available_ms"})
    joined[f"{prefix}available_ms"] = pd.to_numeric(
        joined[f"{prefix}available_ms"], errors="coerce"
    ).astype("Int64")

    # Explicit causal verification: ctx.available_ms <= anchor.available_ms on every matched row.
    matched = joined[f"{prefix}is_available"].fillna(False).astype("bool")
    violations = 0
    if matched.any():
        diff = (
            joined.loc[matched, "available_ms"].astype("int64")
            - joined.loc[matched, f"{prefix}available_ms"].astype("int64")
        )
        violations = int((diff < 0).sum())
        if violations > 0:
            raise LookaheadError(
                f"Higher-frame {frame_label} context leaked future available_ms on {violations} rows"
            )

    return joined, {
        "present": True,
        "matched_rows": cov.matched_rows,
        "total_rows": cov.total_anchor_rows,
        "match_rate": round(cov.match_rate, 6),
        "max_staleness_ms": max_staleness_ms,
        "max_age_ms": cov.observed_max_age_ms,
        "clock_violations": violations,
    }


def generate_symbol_candidates(
    df_1h: pd.DataFrame,
    *,
    symbol: str,
    rule: CandidateRuleSpec | None = None,
    feature_spec: FeatureAblationSpec | None = None,
    ctx_4h: pd.DataFrame | None = None,
    ctx_1d: pd.DataFrame | None = None,
    cv_start_ms: int = CV_START_MS,
    holdout_cutoff_ms: int = HOLDOUT_CUTOFF_MS,
) -> SymbolScanResult:
    """Run the strictly occupancy-free, outcome-free candidate generator for one symbol (M01).

    Candidate generation depends ONLY on closed 1h OHLCV-derived features, causal warmup &
    bar contiguity, and a candidate-anchored 6h cooldown. Position occupancy, exit times,
    forward prices, and labels are NEVER read or simulated here.
    """
    r = rule or CandidateRuleSpec()
    fspec = feature_spec or FeatureAblationSpec()
    sym = symbol.upper()

    work = _validate_causal_1h_frame(df_1h, sym, r.bar_width_ms)
    n = len(work)
    if n == 0:
        return SymbolScanResult(
            symbol=sym,
            events=pd.DataFrame(),
            funnel={"total_bars": 0, "eligible_cv_candidates": 0},
            clock_audit={"rows_checked": 0, "clock_violations": 0},
        )

    open_ms = work["open_ms"].to_numpy(dtype="int64", copy=False)
    close_ms = work["close_ms"].to_numpy(dtype="int64", copy=False)
    avail_ms = work["available_ms"].to_numpy(dtype="int64", copy=False)

    # Contiguity: consecutive bars have open_ms[k] == close_ms[k - 1].
    step_contiguous = np.zeros(n, dtype=bool)
    if n > 1:
        step_contiguous[1:] = open_ms[1:] == close_ms[:-1]

    # Count consecutive contiguous bars ending at each index k (1 = just bar k, 20 = 20 contiguous bars).
    contig_run = np.ones(n, dtype=np.int64)
    for idx in range(1, n):
        contig_run[idx] = contig_run[idx - 1] + 1 if step_contiguous[idx] else 1

    # Prior elapsed closed bars before index idx.
    prior_bars = np.arange(n, dtype=np.int64)

    bb_rank = pd.to_numeric(work["bb_width_pct_rank_60"], errors="coerce").to_numpy(dtype="float64")
    vol_ratio = pd.to_numeric(work["vol_compression_ratio_6_60"], errors="coerce").to_numpy(
        dtype="float64"
    )
    donchian = pd.to_numeric(work["donchian_pos_20"], errors="coerce").to_numpy(dtype="float64")
    ret1 = pd.to_numeric(work["log_return_1"], errors="coerce").to_numpy(dtype="float64")
    atr_pct = pd.to_numeric(work["atr_pct_14"], errors="coerce").to_numpy(dtype="float64")

    # Funnel counters strictly within the CV window [cv_start_ms, holdout_cutoff_ms).
    in_cv_window = (avail_ms >= cv_start_ms) & (avail_ms < holdout_cutoff_ms)

    warmup_ok = prior_bars >= r.warmup_bars_min
    contig_ok = (contig_run >= r.contiguous_prior_bars_min) & step_contiguous

    # Compression predicate evaluated strictly at t - 1 (with both inputs finite and contiguous t-1 -> t).
    prev_bb_rank = np.full(n, np.nan, dtype="float64")
    prev_vol_ratio = np.full(n, np.nan, dtype="float64")
    if n > 1:
        prev_bb_rank[1:] = bb_rank[:-1]
        prev_vol_ratio[1:] = vol_ratio[:-1]

    comp_finite = np.isfinite(prev_bb_rank) & np.isfinite(prev_vol_ratio)
    comp_pass = comp_finite & (
        (prev_bb_rank <= r.bb_width_pct_rank_60_max)
        | (prev_vol_ratio <= r.vol_compression_ratio_6_60_max)
    )

    rel_finite = np.isfinite(donchian) & np.isfinite(ret1) & np.isfinite(atr_pct)
    long_release = rel_finite & (donchian >= r.donchian_long_min) & (ret1 > 0.0)
    short_release = rel_finite & (donchian <= r.donchian_short_max) & (ret1 < 0.0)
    release_pass = long_release | short_release
    atr_pass = np.isfinite(atr_pct) & (atr_pct >= r.atr_pct_14_min)

    raw_trigger = warmup_ok & contig_ok & comp_pass & release_pass & atr_pass

    # Candidate-anchored 6h cooldown (strictly independent of occupancy / selection / exits).
    emitted_indices: list[int] = []
    cooldown_suppressed_cv = 0
    cooldown_suppressed_warmup = 0
    last_emitted_avail_ms: int | None = None
    warmup_last_6h_carryover = False

    for idx in range(n):
        if not raw_trigger[idx]:
            continue
        cur_avail = int(avail_ms[idx])
        if last_emitted_avail_ms is not None and (cur_avail - last_emitted_avail_ms) < r.cooldown_ms:
            if in_cv_window[idx]:
                cooldown_suppressed_cv += 1
                if last_emitted_avail_ms < cv_start_ms:
                    warmup_last_6h_carryover = True
            else:
                cooldown_suppressed_warmup += 1
            continue
        last_emitted_avail_ms = cur_avail
        if in_cv_window[idx]:
            emitted_indices.append(idx)

    # Slice emitted CV candidate rows first, then attach higher-frame causal context as-of decision_ms.
    # (Attaching context to emitted rows is numerically identical to joining full 1h frame because
    # pd.merge_asof is pointwise backward on available_ms; we verify exact causal clocks on every row.)
    cand_df = work.iloc[emitted_indices].copy().reset_index(drop=True)
    if not cand_df.empty:
        cand_df, ctx4_audit = _attach_higher_frame_context(
            cand_df,
            ctx_4h,
            frame_label="4h",
            prefix="ctx_4h_",
            columns=fspec.a4_regime_4h_asof_raw,
            max_staleness_ms=HIGHER_FRAME_STALENESS_MS["4h"],
        )
        cand_df, ctx1d_audit = _attach_higher_frame_context(
            cand_df,
            ctx_1d,
            frame_label="1d",
            prefix="ctx_1d_",
            columns=fspec.a4_regime_1d_asof_raw,
            max_staleness_ms=HIGHER_FRAME_STALENESS_MS["1d"],
        )

        # Populate immutable candidate metadata & causal execution/horizon clocks.
        idx_arr = np.asarray(emitted_indices, dtype=np.int64)
        sides = np.where(long_release[idx_arr], "LONG", "SHORT")
        directions = np.where(long_release[idx_arr], 1, -1)

        decision_ms_arr = cand_df["available_ms"].to_numpy(dtype="int64", copy=False)
        close_ms_arr = cand_df["close_ms"].to_numpy(dtype="int64", copy=False)
        open_ms_arr = cand_df["open_ms"].to_numpy(dtype="int64", copy=False)

        # Actionable clock = max(anchor.available_ms, joined higher-frame available_ms)
        # Since ctx.available_ms <= anchor.available_ms by verified backward join, actionable_ms == decision_ms.
        actionable_list: list[int] = []
        entry_5m_list: list[int] = []
        horizon_end_list: list[int] = []
        block_id_list: list[int] = []
        event_id_list: list[str] = []
        event_hash_list: list[str] = []
        global_eligible_list: list[bool] = []
        excl_reason_list: list[str | None] = []

        ctx4_avails = cand_df["ctx_4h_available_ms"].tolist()
        ctx1d_avails = cand_df["ctx_1d_available_ms"].tolist()

        for pos in range(len(cand_df)):
            dec_ms = int(decision_ms_arr[pos])
            c4 = None if pd.isna(ctx4_avails[pos]) else int(ctx4_avails[pos])
            c1d = None if pd.isna(ctx1d_avails[pos]) else int(ctx1d_avails[pos])
            act_ms = max(x for x in (dec_ms, c4, c1d) if x is not None)
            if act_ms != dec_ms:
                raise LookaheadError(
                    f"Causal invariant violated: actionable_ms ({act_ms}) != decision_ms ({dec_ms})"
                )
            ent_ms = next_eligible_5m_open_ms(act_ms, exec_frame_ms=r.exec_frame_ms)
            hor_end_ms = ent_ms + r.max_hold_ms
            blk_id = global_block_id(ent_ms)
            side = str(sides[pos])
            ev_id = f"VCR1:{sym}:{dec_ms}:{side}"
            ev_hash = digest(
                jsonable(
                    {
                        "pool_id": r.pool_id,
                        "symbol": sym,
                        "frame": r.signal_frame,
                        "open_ms": int(open_ms_arr[pos]),
                        "close_ms": int(close_ms_arr[pos]),
                        "decision_ms": dec_ms,
                        "side": side,
                    }
                )
            )
            crosses_holdout = hor_end_ms > holdout_cutoff_ms
            actionable_list.append(act_ms)
            entry_5m_list.append(ent_ms)
            horizon_end_list.append(hor_end_ms)
            block_id_list.append(blk_id)
            event_id_list.append(ev_id)
            event_hash_list.append(ev_hash)
            global_eligible_list.append(not crosses_holdout)
            excl_reason_list.append("EXCLUDED_HORIZON_CROSSES_HOLDOUT" if crosses_holdout else None)

        cand_df["event_id"] = event_id_list
        cand_df["event_hash"] = event_hash_list
        cand_df["pool_id"] = r.pool_id
        cand_df["symbol"] = sym
        cand_df["side"] = sides
        cand_df["direction"] = directions
        cand_df["decision_ms"] = decision_ms_arr
        cand_df["availability_delay_ms"] = decision_ms_arr - close_ms_arr
        cand_df["actionable_ms"] = np.asarray(actionable_list, dtype="int64")
        cand_df["next_eligible_5m_open_ms"] = np.asarray(entry_5m_list, dtype="int64")
        cand_df["label_horizon_end_ms"] = np.asarray(horizon_end_list, dtype="int64")
        cand_df["global_block_id"] = np.asarray(block_id_list, dtype="int64")
        cand_df["prev_bb_width_pct_rank_60"] = prev_bb_rank[idx_arr]
        cand_df["prev_vol_compression_ratio_6_60"] = prev_vol_ratio[idx_arr]
        cand_df["global_eligible"] = np.asarray(global_eligible_list, dtype=bool)
        cand_df["global_exclusion_reason"] = excl_reason_list
    else:
        ctx4_audit = {"present": ctx_4h is not None and not ctx_4h.empty, "matched_rows": 0, "total_rows": 0, "match_rate": 0.0, "clock_violations": 0}
        ctx1d_audit = {"present": ctx_1d is not None and not ctx_1d.empty, "matched_rows": 0, "total_rows": 0, "match_rate": 0.0, "clock_violations": 0}

    cv_mask = in_cv_window
    excluded_holdout_cnt = (
        int((~cand_df["global_eligible"]).sum()) if not cand_df.empty else 0
    )
    eligible_cnt = int(cand_df["global_eligible"].sum()) if not cand_df.empty else 0

    funnel = {
        "symbol": sym,
        "total_loaded_1h_bars_incl_warmup": int(n),
        "total_cv_1h_bars": int(cv_mask.sum()),
        "cv_warmup_pass_bars": int((cv_mask & warmup_ok).sum()),
        "cv_contiguity_pass_bars": int((cv_mask & warmup_ok & contig_ok).sum()),
        "cv_compression_finite_bars": int((cv_mask & warmup_ok & contig_ok & comp_finite).sum()),
        "cv_compression_pass_bars": int((cv_mask & warmup_ok & contig_ok & comp_pass).sum()),
        "cv_release_pass_bars": int(
            (cv_mask & warmup_ok & contig_ok & comp_pass & release_pass).sum()
        ),
        "cv_atr_floor_pass_bars": int((cv_mask & raw_trigger).sum()),
        "cv_cooldown_suppressed_bars": int(cooldown_suppressed_cv),
        "warmup_cooldown_suppressed_bars": int(cooldown_suppressed_warmup),
        "warmup_last_6h_cooldown_carryover": bool(warmup_last_6h_carryover),
        "emitted_cv_candidates": len(cand_df),
        "excluded_horizon_crosses_holdout": excluded_holdout_cnt,
        "eligible_cv_candidates": eligible_cnt,
    }

    max_avail_delay = (
        int(cand_df["availability_delay_ms"].max()) if not cand_df.empty else 0
    )
    clock_audit = {
        "rows_checked": int(n),
        "max_1h_available_ms": int(avail_ms.max()),
        "holdout_cutoff_ms": int(holdout_cutoff_ms),
        "holdout_violations": 0,
        "max_candidate_availability_delay_ms": max_avail_delay,
        "entry_before_actionable_violations": (
            int((cand_df["next_eligible_5m_open_ms"] < cand_df["actionable_ms"]).sum())
            if not cand_df.empty
            else 0
        ),
        "ctx_4h": ctx4_audit,
        "ctx_1d": ctx1d_audit,
    }

    return SymbolScanResult(
        symbol=sym,
        events=cand_df,
        funnel=funnel,
        clock_audit=clock_audit,
    )


def assign_fold_eligibility(
    events_df: pd.DataFrame,
    *,
    folds: Sequence[FoldSpec] = CANONICAL_FOLDS,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Assign exact timestamp-only train/val eligibility masks with purge & horizon-cutoff exclusions (M03)."""
    out = events_df.copy()
    audit: dict[str, Any] = {"folds": {}, "cross_fold_val_overlap_events": 0}

    if out.empty:
        for f in folds:
            out[f"train_{f.fold}"] = pd.Series(dtype=bool)
            out[f"val_{f.fold}"] = pd.Series(dtype=bool)
            audit["folds"][f.fold] = {
                "train_raw_in_window": 0,
                "train_purged_boundary": 0,
                "train_eligible": 0,
                "val_raw_in_window": 0,
                "val_excluded_horizon_cutoff": 0,
                "val_eligible": 0,
            }
        out["val_fold_assigned"] = pd.Series(dtype="object")
        return out, audit

    dec = out["decision_ms"].to_numpy(dtype="int64", copy=False)
    ent = out["next_eligible_5m_open_ms"].to_numpy(dtype="int64", copy=False)
    hor = out["label_horizon_end_ms"].to_numpy(dtype="int64", copy=False)
    glob_ok = out["global_eligible"].to_numpy(dtype=bool, copy=False)

    val_assigned_count = np.zeros(len(out), dtype=np.int64)
    val_fold_labels = np.full(len(out), None, dtype=object)

    for f in folds:
        in_train_raw = (dec >= f.train_start_ms) & (dec < f.train_end_ms)
        train_ok = (
            in_train_raw
            & glob_ok
            & (ent <= f.train_eligible_end_entry_ms)
            & (hor <= f.train_eligible_end_horizon_ms)
        )
        train_purged = in_train_raw & (~train_ok)

        in_val_raw = (dec >= f.val_start_ms) & (dec < f.val_end_ms)
        val_ok = in_val_raw & glob_ok & (hor <= f.val_end_ms)
        val_excluded_hor = in_val_raw & (~val_ok)

        # Invariant: zero overlap between train_Fk and val_Fk.
        if bool((train_ok & val_ok).any()):
            raise LookaheadError(f"Train/Val overlap detected inside fold {f.fold}")

        out[f"train_{f.fold}"] = train_ok
        out[f"val_{f.fold}"] = val_ok
        val_assigned_count += val_ok.astype(np.int64)
        val_fold_labels[val_ok] = f.fold

        audit["folds"][f.fold] = {
            "train_raw_in_window": int(in_train_raw.sum()),
            "train_purged_boundary": int(train_purged.sum()),
            "train_eligible": int(train_ok.sum()),
            "val_raw_in_window": int(in_val_raw.sum()),
            "val_excluded_horizon_cutoff": int(val_excluded_hor.sum()),
            "val_eligible": int(val_ok.sum()),
        }

    overlap_events = int((val_assigned_count > 1).sum())
    if overlap_events > 0:
        raise LookaheadError(
            f"Validation folds are not disjoint: {overlap_events} events assigned to >1 val fold"
        )
    audit["cross_fold_val_overlap_events"] = overlap_events
    out["val_fold_assigned"] = val_fold_labels
    return out, audit
