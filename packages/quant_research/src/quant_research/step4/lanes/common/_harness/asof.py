"""Causal alignment, V2 UTC bar resampling, versioned as-of joins, and multi-clock panels."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Literal

import numpy as np
import pandas as pd

from ....dev_loader import (
    DEV_CUTOFF_MS,
    DatasetSchemaBinding,
    HoldoutBoundaryError,
    SchemaBindingError,
    verify_dataframe_schema,
)
from .constants import (
    FIVE_MIN_MS,
    V2_BAR_FRAMES_MS,
    V2_FLOW_COLUMNS,
    _assert_strict_lt_wall_array,
)


def assert_causal_alignment(
    feature_available_ms: pd.Series | np.ndarray | Sequence[int] | float,
    decision_ms: pd.Series | np.ndarray | Sequence[int] | float,
    *,
    label: str = "feature",
    allow_null_feature: bool = True,
) -> None:
    """Raise AssertionError if any matched row has feature.available_ms > decision_ms."""
    fav = np.asarray(feature_available_ms, dtype="float64")
    dec = np.asarray(decision_ms, dtype="float64")
    if fav.ndim == 0 and dec.ndim == 0:
        if np.isnan(fav):
            if allow_null_feature:
                return
            raise AssertionError(f"Causal alignment failed for {label}: available_ms is NaN")
        if fav > dec:
            raise AssertionError(
                f"Causal alignment violation for {label}: available_ms={int(fav)} > "
                f"decision_ms={int(dec)} (leak={int(fav - dec)} ms)"
            )
        return
    fav, dec = np.broadcast_arrays(fav, dec)
    if np.isnan(dec).any():
        raise AssertionError(f"Causal alignment failed for {label}: decision_ms contains NaN")
    if not allow_null_feature and np.isnan(fav).any():
        raise AssertionError(f"Causal alignment failed for {label}: available_ms contains NaN")
    valid = ~np.isnan(fav)
    violations = valid & (fav > dec)
    if violations.any():
        count = int(violations.sum())
        max_leak = int(np.max(fav[violations] - dec[violations]))
        raise AssertionError(
            f"Causal alignment violation for {label}: {count} rows have "
            f"available_ms > decision_ms (max_leak={max_leak} ms)"
        )


def causal_asof_join(
    decisions_df: pd.DataFrame,
    features_df: pd.DataFrame,
    *,
    decision_col: str = "decision_ms",
    feature_avail_col: str = "available_ms",
    feature_cols: Sequence[str] | None = None,
    tolerance_ms: int | None = None,
    feature_avail_out_col: str = "feature_available_ms",
    suffix: str = "_feat",
    label: str = "feature",
    allow_null_feature: bool = True,
) -> pd.DataFrame:
    """Backward as-of join enforcing feature.available_ms <= decision_ms."""
    if decision_col not in decisions_df.columns:
        raise ValueError(f"Missing decision column '{decision_col}'")
    if feature_avail_col not in features_df.columns:
        raise ValueError(f"Missing feature availability column '{feature_avail_col}'")

    left = decisions_df.copy()
    left["_orig_pos"] = np.arange(len(left), dtype="int64")
    left[decision_col] = pd.to_numeric(left[decision_col], errors="raise").astype("int64")
    left_sorted = left.sort_values(decision_col, kind="mergesort")

    if feature_cols is None:
        keep_cols = [c for c in features_df.columns if c != feature_avail_col]
    else:
        keep_cols = [c for c in feature_cols if c != feature_avail_col]

    right = features_df[[feature_avail_col, *keep_cols]].copy()
    right[feature_avail_col] = pd.to_numeric(right[feature_avail_col], errors="raise").astype(
        "int64"
    )
    right[feature_avail_out_col] = right[feature_avail_col]
    right = right.sort_values(feature_avail_col, kind="mergesort").drop_duplicates(
        subset=[feature_avail_col], keep="last"
    )

    merged = pd.merge_asof(
        left_sorted,
        right,
        left_on=decision_col,
        right_on=feature_avail_col,
        direction="backward",
        tolerance=tolerance_ms,
        suffixes=("", suffix),
    )
    if (
        feature_avail_col != feature_avail_out_col
        and feature_avail_col in merged.columns
        and feature_avail_col not in decisions_df.columns
    ):
        # Avoid shadowing caller's original available_ms if decisions_df already had it.
        merged = merged.drop(columns=[feature_avail_col])
    assert_causal_alignment(
        merged[feature_avail_out_col],
        merged[decision_col],
        label=label,
        allow_null_feature=allow_null_feature,
    )
    return (
        merged.sort_values("_orig_pos", kind="mergesort")
        .drop(columns=["_orig_pos"])
        .reset_index(drop=True)
    )


def build_causal_bars_v2(
    raw_5m_df: pd.DataFrame,
    target_frame: Literal["5m", "15m", "1h", "4h", "1d"] = "1h",
    *,
    allow_nonpositive_prices: bool = False,
    min_stale_run_bars: int = 2,
    decision_ms: int | None = None,
    schema_binding: DatasetSchemaBinding | None = None,
    emit_missing_windows: bool = False,
) -> pd.DataFrame:
    """Build exact UTC [start, end) bars from raw 5m constituents with zero fabrication.

    Contract:
    - Exact consecutive 5m constituents required for every valid bar.
    - Never synthesizes missing high/low extrema or forward-fills missing bars.
    - available_ms = max(end_ms, max constituent available_ms).
    - Strict < DEV_CUTOFF_MS on all admitted inputs, outputs, and decision_ms.
    - Flags gaps, duplicates, off-grid rows, invalid OHLC/flows, and causal stale tails.
    - Bit-for-bit prefix parity under future row perturbation.
    """
    if target_frame not in V2_BAR_FRAMES_MS:
        raise ValueError(
            f"Unsupported target_frame={target_frame!r}; expected one of {tuple(V2_BAR_FRAMES_MS)}"
        )
    if decision_ms is not None and int(decision_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
        )

    frame_ms = V2_BAR_FRAMES_MS[target_frame]
    expected_n = frame_ms // FIVE_MIN_MS
    present_flows = [c for c in V2_FLOW_COLUMNS if c in raw_5m_df.columns]
    base_cols = [
        "open_ms",
        "close_ms",
        "available_ms",
        "open",
        "high",
        "low",
        "close",
        *present_flows,
        "constituent_count",
        "expected_constituents",
        "missing_constituents",
        "has_gap",
        "has_duplicate",
        "has_offgrid_ts",
        "has_invalid_ohlc",
        "has_invalid_flow",
        "wall_excluded",
        "bar_valid",
        "preceding_gap_ms",
        "is_zero_volume",
        "is_flat_bar",
        "consecutive_flat_or_zero_vol",
        "is_stale_tail",
    ]
    if raw_5m_df.empty:
        return pd.DataFrame(columns=base_cols)

    if schema_binding is not None:
        verify_dataframe_schema(
            raw_5m_df,
            schema_binding,
            strict_types=False,
            check_wall=True,
            require_all_bound_cols=False,
        )

    required_ohlc = ("open_ms", "open", "high", "low", "close")
    missing_req = [c for c in required_ohlc if c not in raw_5m_df.columns]
    if missing_req:
        raise SchemaBindingError(
            f"raw_5m_df missing required columns (never synthesize extrema): {missing_req}"
        )

    df = raw_5m_df.copy()
    open_ms = pd.to_numeric(df["open_ms"], errors="raise").to_numpy(dtype="int64")
    if "close_ms" in df.columns:
        close_ms = pd.to_numeric(df["close_ms"], errors="raise").to_numpy(dtype="int64")
    else:
        close_ms = open_ms + FIVE_MIN_MS
    if "available_ms" in df.columns:
        avail_ms = pd.to_numeric(df["available_ms"], errors="raise").to_numpy(dtype="int64")
    else:
        avail_ms = close_ms.copy()

    _assert_strict_lt_wall_array(open_ms, label="raw_5m.open_ms")
    _assert_strict_lt_wall_array(avail_ms, label="raw_5m.available_ms")

    df["open_ms"] = open_ms
    df["_close_ms"] = close_ms
    df["_avail_ms"] = avail_ms

    if decision_ms is not None:
        df = df.loc[df["_avail_ms"] <= int(decision_ms)].copy()
        if df.empty:
            return pd.DataFrame(columns=base_cols)

    df = df.sort_values(["open_ms", "_avail_ms"], kind="mergesort").reset_index(drop=True)
    open_ms = df["open_ms"].to_numpy(dtype="int64")
    close_ms = df["_close_ms"].to_numpy(dtype="int64")
    avail_ms = df["_avail_ms"].to_numpy(dtype="int64")

    o = pd.to_numeric(df["open"], errors="coerce").to_numpy(dtype="float64")
    h = pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype="float64")
    lo = pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype="float64")
    c = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype="float64")

    bucket = (open_ms // frame_ms) * frame_ms
    df["_bucket"] = bucket

    dup_row = df["open_ms"].duplicated(keep=False).to_numpy(dtype=bool)
    offgrid_row = (
        ((open_ms - bucket) % FIVE_MIN_MS != 0)
        | (close_ms != open_ms + FIVE_MIN_MS)
        | (avail_ms < close_ms)
    )
    finite_ohlc = np.isfinite(o) & np.isfinite(h) & np.isfinite(lo) & np.isfinite(c)
    pos_ok = np.ones(len(df), dtype=bool) if allow_nonpositive_prices else (
        (o > 0.0) & (h > 0.0) & (lo > 0.0) & (c > 0.0)
    )
    consist_ok = (
        (h >= np.maximum(o, c) - 1e-12)
        & (lo <= np.minimum(o, c) + 1e-12)
        & (h >= lo - 1e-12)
    )
    bad_ohlc_row = ~(finite_ohlc & pos_ok & consist_ok)

    bad_flow_row = np.zeros(len(df), dtype=bool)
    for fcol in present_flows:
        fvals = pd.to_numeric(df[fcol], errors="coerce").to_numpy(dtype="float64")
        df[fcol] = fvals
        bad_flow_row |= (~np.isfinite(fvals)) | (fvals < 0.0)

    df["_open"] = o
    df["_high"] = h
    df["_low"] = lo
    df["_close"] = c
    df["_dup"] = dup_row
    df["_offgrid"] = offgrid_row
    df["_bad_ohlc"] = bad_ohlc_row
    df["_bad_flow"] = bad_flow_row
    df["_ongrid_ts"] = np.where(offgrid_row, -1, open_ms)

    grp = df.groupby("_bucket", sort=True)
    buckets = grp.ngroup()
    _ = buckets  # ensure sort order

    agg_dict: dict[str, tuple[str, Any]] = {
        "open": ("_open", "first"),
        "high": ("_high", "max"),
        "low": ("_low", "min"),
        "close": ("_close", "last"),
        "max_constituent_avail_ms": ("_avail_ms", "max"),
        "has_duplicate": ("_dup", "any"),
        "has_offgrid_ts": ("_offgrid", "any"),
        "has_invalid_ohlc": ("_bad_ohlc", "any"),
        "has_invalid_flow": ("_bad_flow", "any"),
        "first_open_ms": ("open_ms", "first"),
        "last_open_ms": ("open_ms", "last"),
    }
    for fcol in present_flows:
        agg_dict[fcol] = (fcol, "sum")

    out = grp.agg(**agg_dict).reset_index().rename(columns={"_bucket": "open_ms"})

    # Count distinct valid on-grid 5m constituents per UTC window.
    valid_grid_df = df.loc[~df["_offgrid"], ["_bucket", "open_ms"]]
    nunique_map = (
        valid_grid_df.groupby("_bucket")["open_ms"].nunique().to_dict()
        if not valid_grid_df.empty
        else {}
    )
    out["close_ms"] = out["open_ms"].astype("int64") + int(frame_ms)
    out["constituent_count"] = (
        out["open_ms"].map(lambda b: int(nunique_map.get(int(b), 0))).astype("int64")
    )
    out["expected_constituents"] = int(expected_n)
    out["missing_constituents"] = (
        out["expected_constituents"] - out["constituent_count"]
    ).clip(lower=0)
    out["has_gap"] = (
        (out["constituent_count"] != expected_n)
        | (out["first_open_ms"] != out["open_ms"])
        | (out["last_open_ms"] != out["close_ms"] - FIVE_MIN_MS)
    )
    out["available_ms"] = np.maximum(
        out["close_ms"].to_numpy(dtype="int64"),
        out["max_constituent_avail_ms"].to_numpy(dtype="int64"),
    )
    out["wall_excluded"] = out["available_ms"] >= DEV_CUTOFF_MS
    out["bar_valid"] = (
        (~out["has_duplicate"])
        & (~out["has_gap"])
        & (~out["has_offgrid_ts"])
        & (~out["has_invalid_ohlc"])
        & (~out["has_invalid_flow"])
        & (~out["wall_excluded"])
    )

    # Never expose fabricated/partial prices or flow sums on invalid windows.
    invalid_mask = ~out["bar_valid"]
    for col in ("open", "high", "low", "close", *present_flows):
        out.loc[invalid_mask, col] = np.nan

    if emit_missing_windows and len(out) > 1:
        full_grid = np.arange(
            int(out["open_ms"].iloc[0]),
            int(out["open_ms"].iloc[-1]) + frame_ms,
            frame_ms,
            dtype="int64",
        )
        if len(full_grid) > len(out):
            grid_df = pd.DataFrame({"open_ms": full_grid})
            out = grid_df.merge(out, on="open_ms", how="left")
            miss = out["close_ms"].isna()
            out.loc[miss, "close_ms"] = out.loc[miss, "open_ms"] + frame_ms
            out.loc[miss, "available_ms"] = out.loc[miss, "close_ms"]
            out.loc[miss, "constituent_count"] = 0
            out.loc[miss, "expected_constituents"] = expected_n
            out.loc[miss, "missing_constituents"] = expected_n
            out.loc[miss, "has_gap"] = True
            out.loc[miss, "has_duplicate"] = False
            out.loc[miss, "has_offgrid_ts"] = False
            out.loc[miss, "has_invalid_ohlc"] = False
            out.loc[miss, "has_invalid_flow"] = False
            out.loc[miss, "wall_excluded"] = out.loc[miss, "available_ms"] >= DEV_CUTOFF_MS
            out.loc[miss, "bar_valid"] = False
            for int_col in (
                "open_ms",
                "close_ms",
                "available_ms",
                "constituent_count",
                "expected_constituents",
                "missing_constituents",
            ):
                out[int_col] = out[int_col].astype("int64")
            for bool_col in (
                "has_gap",
                "has_duplicate",
                "has_offgrid_ts",
                "has_invalid_ohlc",
                "has_invalid_flow",
                "wall_excluded",
                "bar_valid",
            ):
                out[bool_col] = out[bool_col].astype(bool)

    if decision_ms is not None:
        out = out.loc[out["available_ms"] <= int(decision_ms)].reset_index(drop=True)

    # Strictly causal preceding-gap and stale-tail flags (preserves prefix parity).
    prev_close = out["close_ms"].shift(1)
    gap_ms = (out["open_ms"] - prev_close).fillna(0).clip(lower=0).astype("int64")
    out["preceding_gap_ms"] = gap_ms

    if "volume" in present_flows:
        is_zero_vol = out["bar_valid"] & (out["volume"].fillna(0.0) <= 0.0)
    else:
        is_zero_vol = pd.Series(False, index=out.index)
    is_flat = (
        out["bar_valid"]
        & (out["high"] <= out["low"] + 1e-15)
        & ((out["open"] - out["close"]).abs() <= 1e-15)
    )
    stale_hit = (is_zero_vol | is_flat).to_numpy(dtype=bool)
    run_counts = np.zeros(len(out), dtype="int64")
    cur = 0
    for i, hit in enumerate(stale_hit):
        if hit:
            cur += 1
        else:
            cur = 0
        run_counts[i] = cur
    out["is_zero_volume"] = is_zero_vol.astype(bool)
    out["is_flat_bar"] = is_flat.astype(bool)
    out["consecutive_flat_or_zero_vol"] = run_counts
    out["is_stale_tail"] = run_counts >= int(min_stale_run_bars)

    return out[base_cols].reset_index(drop=True)


def resolve_asof_versions(
    features_df: pd.DataFrame,
    *,
    decision_ms: int,
    avail_col: str = "available_ms",
    obs_time_col: str | None = None,
    entity_col: str | None = None,
    version_col: str | None = None,
) -> pd.DataFrame:
    """Return the exact point-in-time versioned snapshot known at <= decision_ms (< W)."""
    dec = int(decision_ms)
    if dec >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={dec} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
        )
    if features_df.empty:
        return features_df.copy()
    if avail_col not in features_df.columns:
        raise ValueError(f"features_df missing availability column '{avail_col}'")

    f = features_df.copy()
    av = pd.to_numeric(f[avail_col], errors="raise").to_numpy(dtype="int64")
    _assert_strict_lt_wall_array(av, label=f"features.{avail_col}")
    f[avail_col] = av
    visible = f.loc[f[avail_col] <= dec].copy()
    if visible.empty:
        return visible.reset_index(drop=True)

    sort_cols: list[str] = []
    if entity_col is not None:
        sort_cols.append(entity_col)
    if obs_time_col is not None:
        sort_cols.append(obs_time_col)
    sort_cols.append(avail_col)
    if version_col is not None and version_col in visible.columns:
        sort_cols.append(version_col)
    visible = visible.sort_values(sort_cols, kind="mergesort")

    if obs_time_col is not None:
        dedup_cols = [entity_col, obs_time_col] if entity_col is not None else [obs_time_col]
        visible = visible.drop_duplicates(subset=dedup_cols, keep="last")
    return visible.reset_index(drop=True)


def causal_asof_join_v2(
    decisions_df: pd.DataFrame,
    features_df: pd.DataFrame,
    *,
    decision_col: str = "decision_ms",
    feature_avail_col: str = "available_ms",
    entity_col: str | None = None,
    obs_time_col: str | None = None,
    version_col: str | None = None,
    feature_cols: Sequence[str] | None = None,
    tolerance_ms: int | None = None,
    feature_avail_out_col: str = "feature_available_ms",
    suffix: str = "_feat",
    label: str = "feature",
    allow_null_feature: bool = True,
) -> pd.DataFrame:
    """V2 backward as-of join enforcing strict < W, cross-sectional entities, and known revisions."""
    if decision_col not in decisions_df.columns:
        raise ValueError(f"Missing decision column '{decision_col}'")
    if feature_avail_col not in features_df.columns:
        raise ValueError(f"Missing feature availability column '{feature_avail_col}'")
    if decisions_df.empty:
        return decisions_df.copy()

    dec_vals = pd.to_numeric(decisions_df[decision_col], errors="raise").to_numpy(dtype="int64")
    _assert_strict_lt_wall_array(dec_vals, label=f"decisions.{decision_col}")
    if not features_df.empty:
        fav_vals = pd.to_numeric(features_df[feature_avail_col], errors="raise").to_numpy(
            dtype="int64"
        )
        _assert_strict_lt_wall_array(fav_vals, label=f"features.{feature_avail_col}")

    # Fast path when no multi-revision obs_time_col disambiguation is needed.
    if obs_time_col is None:
        if entity_col is None:
            out = causal_asof_join(
                decisions_df,
                features_df,
                decision_col=decision_col,
                feature_avail_col=feature_avail_col,
                feature_cols=feature_cols,
                tolerance_ms=tolerance_ms,
                feature_avail_out_col=feature_avail_out_col,
                suffix=suffix,
                label=label,
                allow_null_feature=allow_null_feature,
            )
            matched_av = out[feature_avail_out_col].dropna().to_numpy(dtype="int64")
            _assert_strict_lt_wall_array(matched_av, label=f"{label}.{feature_avail_out_col}")
            return out

        parts: list[pd.DataFrame] = []
        dec_work = decisions_df.copy()
        dec_work["_orig_pos_v2"] = np.arange(len(dec_work), dtype="int64")
        f_cols = (
            [c for c in features_df.columns if c not in (feature_avail_col, entity_col)]
            if feature_cols is None
            else [c for c in feature_cols if c not in (feature_avail_col, entity_col)]
        )
        for ent, d_grp in dec_work.groupby(entity_col, sort=False):
            f_grp = features_df.loc[features_df[entity_col] == ent]
            if f_grp.empty:
                empty_r = d_grp.copy()
                empty_r[feature_avail_out_col] = np.nan
                for fc in f_cols:
                    col_name = f"{fc}{suffix}" if fc in empty_r.columns else fc
                    empty_r[col_name] = np.nan
                parts.append(empty_r)
            else:
                joined_g = causal_asof_join(
                    d_grp,
                    f_grp,
                    decision_col=decision_col,
                    feature_avail_col=feature_avail_col,
                    feature_cols=f_cols,
                    tolerance_ms=tolerance_ms,
                    feature_avail_out_col=feature_avail_out_col,
                    suffix=suffix,
                    label=f"{label}[{ent}]",
                    allow_null_feature=allow_null_feature,
                )
                parts.append(joined_g)
        combined = (
            pd.concat(parts, ignore_index=True)
            .sort_values("_orig_pos_v2", kind="mergesort")
            .drop(columns=["_orig_pos_v2"])
            .reset_index(drop=True)
        )
        assert_causal_alignment(
            combined[feature_avail_out_col],
            combined[decision_col],
            label=label,
            allow_null_feature=allow_null_feature,
        )
        return combined

    # Versioned observation path: for each unique decision_ms, resolve exact known revisions.
    keep_cols = (
        [c for c in features_df.columns if c not in (feature_avail_col, entity_col)]
        if feature_cols is None
        else [c for c in feature_cols if c not in (feature_avail_col, entity_col)]
    )
    rows_out: list[dict[str, Any]] = []
    for row in decisions_df.to_dict(orient="records"):
        dec_ms = int(row[decision_col])
        f_sub = (
            features_df.loc[features_df[entity_col] == row[entity_col]]
            if entity_col is not None
            else features_df
        )
        snap = resolve_asof_versions(
            f_sub,
            decision_ms=dec_ms,
            avail_col=feature_avail_col,
            obs_time_col=obs_time_col,
            entity_col=entity_col,
            version_col=version_col,
        )
        if not snap.empty:
            snap = snap.sort_values([obs_time_col, feature_avail_col], kind="mergesort")
            latest = snap.iloc[-1]
            f_av = int(latest[feature_avail_col])
            if tolerance_ms is not None and (dec_ms - f_av) > int(tolerance_ms):
                latest = None
        else:
            latest = None
        merged_row = dict(row)
        if latest is None:
            merged_row[feature_avail_out_col] = np.nan
            for fc in keep_cols:
                out_c = f"{fc}{suffix}" if fc in merged_row else fc
                merged_row[out_c] = np.nan
        else:
            merged_row[feature_avail_out_col] = int(latest[feature_avail_col])
            for fc in keep_cols:
                out_c = f"{fc}{suffix}" if fc in merged_row else fc
                merged_row[out_c] = latest[fc]
        rows_out.append(merged_row)

    out_df = pd.DataFrame(rows_out)
    assert_causal_alignment(
        out_df[feature_avail_out_col],
        out_df[decision_col],
        label=label,
        allow_null_feature=allow_null_feature,
    )
    return out_df


def build_multiclock_asof_panel(
    raw_5m_df: pd.DataFrame,
    decision_ms_grid: Sequence[int],
    *,
    clocks: Sequence[Literal["5m", "15m", "1h", "4h", "1d"]] = ("5m", "15m", "1h", "4h", "1d"),
    warmup_bars_by_clock: Mapping[str, int] | None = None,
    allow_nonpositive_prices: bool = False,
) -> pd.DataFrame:
    """Align multi-clock resampled bars backward as-of onto decision_ms_grid with aligned warmups."""
    dec_arr = np.asarray(list(decision_ms_grid), dtype="int64")
    _assert_strict_lt_wall_array(dec_arr, label="decision_ms_grid")
    panel = pd.DataFrame({"decision_ms": dec_arr})
    warmups = dict(warmup_bars_by_clock or {})
    ready_cols: list[str] = []

    for clk in clocks:
        bars = build_causal_bars_v2(
            raw_5m_df,
            target_frame=clk,
            allow_nonpositive_prices=allow_nonpositive_prices,
        )
        valid_bars = bars.loc[bars["bar_valid"]].copy().reset_index(drop=True)
        valid_bars[f"valid_bar_count_{clk}"] = np.arange(1, len(valid_bars) + 1, dtype="int64")
        feat_cols = [
            "open_ms",
            "close_ms",
            "open",
            "high",
            "low",
            "close",
            f"valid_bar_count_{clk}",
        ]
        if "volume" in valid_bars.columns:
            feat_cols.append("volume")
        renamed = valid_bars[["available_ms", *feat_cols]].rename(
            columns={
                c: (c if c == f"valid_bar_count_{clk}" else f"{clk}_{c}")
                for c in feat_cols
            }
        )
        out_fcols = [c for c in renamed.columns if c != "available_ms"]
        panel = causal_asof_join_v2(
            panel,
            renamed,
            decision_col="decision_ms",
            feature_avail_col="available_ms",
            feature_cols=out_fcols,
            feature_avail_out_col=f"{clk}_available_ms",
            label=f"clock_{clk}",
            allow_null_feature=True,
        )
        min_w = int(warmups.get(clk, 1))
        rcol = f"{clk}_warmup_ready"
        panel[rcol] = panel[f"valid_bar_count_{clk}"].fillna(0) >= min_w
        ready_cols.append(rcol)

    panel["all_clocks_ready"] = (
        panel[ready_cols].all(axis=1) if ready_cols else pd.Series(True, index=panel.index)
    )
    return panel


__all__ = [
    "assert_causal_alignment",
    "build_causal_bars_v2",
    "build_multiclock_asof_panel",
    "causal_asof_join",
    "causal_asof_join_v2",
    "resolve_asof_versions",
]
