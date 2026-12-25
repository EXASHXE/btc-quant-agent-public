"""Normalization contracts for klines, mark/index/premium, funding, and OI/metrics."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from .._common import FUNDING_GRACE, HOUR, ResearchError
from ..funding import Cadence
from ..records import (
    ARCHIVE_FINAL_BAR,
    ARCHIVE_SETTLEMENT_EVENT,
    MODELED_CONSERVATIVE_LAG,
    RECORDED_EVENT_TIME,
    LookaheadError,
)
from .contracts import (
    CANONICAL_COLUMNS,
    DEFAULT_FUNDING_INTERVAL_HOURS,
    FRAME_MS,
    KLINE_DATASETS,
    RECEIVER_OBSERVED,
    RECORDED_AVAILABILITY,
    ConflictPolicy,
    DatasetKind,
    DatasetProvenance,
    DuplicateConflictError,
    FundingCadenceTransition,
    FundingContinuityReport,
    GapSpan,
    MissingnessReport,
    NormalizedFrame,
    PartitionKey,
    TimeUnit,
    normalize_timestamp_series,
)

# Default column alias maps across SQLite, lakehouse c0/c2 Parquet, bline-r2, and Binance Data Vision.
KLINE_COLUMN_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "open_time": "open_ms",
        "open_time_ms": "open_ms",
        "open_timestamp": "open_ms",
        "interval_start_utc": "open_ms",
        "close_time": "close_ms",
        "close_time_ms": "close_ms",
        "close_timestamp": "close_ms",
        "interval_end_utc": "close_ms",
        "event_ts_utc": "event_ms",
        "base_volume": "volume",
        "volume_base": "volume",
        "quote_asset_volume": "quote_volume",
        "volume_quote": "quote_volume",
        "count": "trade_count",
        "trades": "trade_count",
        "number_of_trades": "trade_count",
        "num_trades": "trade_count",
        "event_count": "trade_count",
        "taker_buy_base_volume": "taker_buy_volume",
        "taker_buy_base_asset_volume": "taker_buy_volume",
        "buy_volume_base": "taker_buy_volume",
        "taker_buy_quote_asset_volume": "taker_buy_quote_volume",
        "buy_volume_quote": "taker_buy_quote_volume",
        "sell_volume_base": "taker_sell_volume",
        "sell_volume_quote": "taker_sell_quote_volume",
    }
)

FUNDING_COLUMN_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "calc_time": "funding_time_ms",
        "funding_time": "funding_time_ms",
        "fundingtime": "funding_time_ms",
        "event_ts_utc": "funding_time_ms",
        "timestamp": "funding_time_ms",
        "rate": "funding_rate",
        "last_funding_rate": "funding_rate",
        "fundingrate": "funding_rate",
        "funding_interval_hours": "interval_hours",
        "markprice": "mark_price",
    }
)

OI_METRICS_COLUMN_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "create_time": "create_time_ms",
        "native_create_time": "create_time_ms",
        "native_label_us": "create_time_ms",
        "timestamp": "create_time_ms",
        "event_ts_utc": "create_time_ms",
        "content_upper_us_conservative": "available_ms",
        "base_open_interest": "sum_open_interest",
        "open_interest": "sum_open_interest",
        "open_interest_value": "sum_open_interest_value",
        "open_interest_notional": "sum_open_interest_value",
        "top_position_long_short_ratio": "sum_toptrader_long_short_ratio",
        "top_account_long_short_ratio": "count_toptrader_long_short_ratio",
        "global_long_short_ratio": "count_long_short_ratio",
        "global_account_long_short_ratio": "count_long_short_ratio",
        "taker_long_short_vol_ratio": "sum_taker_long_short_vol_ratio",
        "taker_long_short_volume_ratio": "sum_taker_long_short_vol_ratio",
    }
)

_OPTIONAL_BY_DATASET: Mapping[DatasetKind, tuple[str, ...]] = MappingProxyType(
    {
        "klines": (
            "volume",
            "quote_volume",
            "trade_count",
            "taker_buy_volume",
            "taker_buy_quote_volume",
            "taker_sell_volume",
            "taker_sell_quote_volume",
        ),
        "mark_klines": (),
        "index_klines": (),
        "premium_klines": (),
        "funding": ("interval_hours", "mark_price"),
        "oi_metrics": (
            "sum_open_interest_value",
            "count_toptrader_long_short_ratio",
            "sum_toptrader_long_short_ratio",
            "count_long_short_ratio",
            "sum_taker_long_short_vol_ratio",
        ),
    }
)


def _rename_with_aliases(
    raw: pd.DataFrame,
    base_aliases: Mapping[str, str],
    extra_aliases: Mapping[str, str] | None = None,
) -> pd.DataFrame:
    merged = {k.strip().lower(): v for k, v in base_aliases.items()}
    if extra_aliases:
        for k, v in extra_aliases.items():
            merged[k.strip().lower()] = v
    rename_map: dict[str, str] = {}
    seen_targets: set[str] = set()
    canonical_targets = set(merged.values())
    for orig_col in raw.columns:
        low = str(orig_col).strip().lower()
        if low in canonical_targets:
            rename_map[orig_col] = low
            seen_targets.add(low)
    for orig_col in raw.columns:
        if orig_col in rename_map:
            continue
        low = str(orig_col).strip().lower()
        target = merged.get(low, low)
        if target in seen_targets and target != low:
            rename_map[orig_col] = low
        else:
            rename_map[orig_col] = target
            seen_targets.add(target)
    return raw.rename(columns=rename_map)


def _coerce_float_series(series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(series, errors="coerce").astype("float64")
    return numeric.replace([np.inf, -np.inf], np.nan)


def _coerce_nullable_int_series(series: pd.Series) -> pd.Series:
    numeric = pd.to_numeric(series, errors="coerce")
    numeric = numeric.replace([np.inf, -np.inf], np.nan)
    return numeric.round().astype("Int64")


def _resolve_row_availability(
    df: pd.DataFrame,
    *,
    event_floor_ms: pd.Series,
    fallback_ms: pd.Series,
    fallback_basis: str,
    explicit_basis_override: str | None,
    time_unit: TimeUnit,
    dataset_label: str,
    modeled_available_col: bool = False,
) -> tuple[pd.Series, pd.Series]:
    """Resolve ``available_ms`` and per-row availability basis without clobbering valid timestamps.

    Per-row precedence:
      1. Explicit non-null ``available_ms`` (preserves per-row ``availability_basis`` if present;
         otherwise uses ``RECORDED_AVAILABILITY`` when delayed, ``RECORDED_EVENT_TIME`` or caller
         override when aligned, or ``MODELED_CONSERVATIVE_LAG`` if sourced from a conservative upper
         bound column such as ``content_upper_us_conservative``).
      2. Non-null ``receiver_first_known_at`` -> ``RECEIVER_OBSERVED``.
      3. Modeled fallback (``fallback_ms`` -> ``fallback_basis``) ONLY for rows missing both (1) & (2).

    Rejects any row with ``available_ms < event_floor_ms`` with ``LookaheadError``.
    """
    n = len(df)
    idx = df.index
    resolved = fallback_ms.astype("int64").copy()
    bases = pd.Series([fallback_basis] * n, index=idx, dtype="object")
    assigned = pd.Series(False, index=idx, dtype="bool")

    row_basis_col = df["availability_basis"] if "availability_basis" in df.columns else None

    # 1. Explicit available_ms per row.
    if "available_ms" in df.columns:
        avail_raw = df["available_ms"]
        has_avail = avail_raw.notna()
        if has_avail.any():
            parsed_avail, _ = normalize_timestamp_series(avail_raw.loc[has_avail], unit=time_unit)
            resolved.loc[has_avail] = parsed_avail.to_numpy(dtype="int64")
            assigned.loc[has_avail] = True

            # Determine honest per-row basis for explicitly provided available_ms values.
            floor_sub = event_floor_ms.loc[has_avail].to_numpy(dtype="int64")
            avail_sub = parsed_avail.to_numpy(dtype="int64")
            row_labels: list[str] = []
            basis_vals = (
                row_basis_col.loc[has_avail].tolist()
                if row_basis_col is not None
                else [None] * int(has_avail.sum())
            )
            for a_ms, f_ms, rb in zip(avail_sub, floor_sub, basis_vals, strict=True):
                if rb is not None and not pd.isna(rb) and str(rb).strip():
                    row_labels.append(str(rb).strip())
                elif modeled_available_col:
                    row_labels.append(MODELED_CONSERVATIVE_LAG)
                elif explicit_basis_override is not None:
                    if a_ms > f_ms and explicit_basis_override in {
                        ARCHIVE_FINAL_BAR,
                        ARCHIVE_SETTLEMENT_EVENT,
                        RECORDED_EVENT_TIME,
                    }:
                        row_labels.append(RECORDED_AVAILABILITY)
                    else:
                        row_labels.append(explicit_basis_override)
                elif a_ms > f_ms:
                    row_labels.append(RECORDED_AVAILABILITY)
                else:
                    row_labels.append(
                        RECORDED_EVENT_TIME
                        if dataset_label == "oi_metrics"
                        else fallback_basis
                    )
            bases.loc[has_avail] = row_labels

    # 2. Receiver timestamp per row (only where available_ms was missing).
    if "receiver_first_known_at" in df.columns:
        recv_raw = df["receiver_first_known_at"]
        use_recv = (~assigned) & recv_raw.notna()
        if use_recv.any():
            parsed_recv, _ = normalize_timestamp_series(recv_raw.loc[use_recv], unit=time_unit)
            resolved.loc[use_recv] = parsed_recv.to_numpy(dtype="int64")
            bases.loc[use_recv] = RECEIVER_OBSERVED
            assigned.loc[use_recv] = True

    # 3. Validate row-by-row causality: available_ms must never precede event/close time.
    if (resolved < event_floor_ms.astype("int64")).any():
        bad_mask = resolved < event_floor_ms.astype("int64")
        first_bad = int(np.flatnonzero(bad_mask.to_numpy())[0])
        raise LookaheadError(
            f"{dataset_label} available_ms ({int(resolved.iloc[first_bad])}) precedes "
            f"event/close time ({int(event_floor_ms.iloc[first_bad])}) at row {first_bad}"
        )

    return resolved.astype("int64"), bases


def _summarize_availability_bases(bases: pd.Series) -> tuple[str, dict[str, int]]:
    if bases.empty:
        return "", {}
    counts = dict(sorted(Counter(str(v) for v in bases.tolist()).items()))
    if len(counts) == 1:
        return next(iter(counts)), counts
    return f"MIXED({','.join(counts.keys())})", counts


def _rows_equal(group: pd.DataFrame, value_cols: list[str]) -> bool:
    """Check whether all rows in a duplicate-timestamp group carry identical values (NaN == NaN)."""
    if len(group) <= 1 or not value_cols:
        return True
    first = group.iloc[0]
    for col in value_cols:
        col_vals = group[col]
        ref = first[col]
        ref_na = pd.isna(ref)
        for val in col_vals.iloc[1:]:
            val_na = pd.isna(val)
            if ref_na and val_na:
                continue
            if ref_na != val_na:
                return False
            if val != ref:
                return False
    return True


def _sort_and_deduplicate(
    df: pd.DataFrame,
    ts_col: str,
    *,
    basis_series: pd.Series,
    on_conflict: ConflictPolicy = "raise",
) -> tuple[pd.DataFrame, pd.Series, pd.DataFrame | None, int, int, int, int]:
    """Sort chronologically by ``ts_col`` and handle identical vs conflicting duplicate timestamps.

    Returns ``(clean_df, clean_bases, quarantined_df, out_of_order, identical_dupes_dropped,
    conflicting_timestamps, quarantined_rows)``.
    """
    if on_conflict not in {"raise", "quarantine", "keep_last"}:
        raise ResearchError(f"Unsupported duplicate conflict policy: {on_conflict!r}")
    if df.empty:
        return df.reset_index(drop=True), basis_series.reset_index(drop=True), None, 0, 0, 0, 0

    ts_vals = df[ts_col].to_numpy(dtype="int64", copy=False)
    out_of_order = int(np.sum(np.diff(ts_vals) < 0)) if len(ts_vals) > 1 else 0

    work = df.copy()
    work["__ml_avail_basis__"] = basis_series.to_numpy(dtype="object")
    if out_of_order > 0:
        work = work.sort_values(ts_col, kind="mergesort")

    dup_mask = work.duplicated(subset=[ts_col], keep=False)
    if not dup_mask.any():
        clean_bases = work.pop("__ml_avail_basis__").reset_index(drop=True)
        return work.reset_index(drop=True), clean_bases, None, out_of_order, 0, 0, 0

    value_cols = [c for c in df.columns if c != ts_col]
    identical_dropped = 0
    conflict_ts_list: list[int] = []
    quarantine_indices: list[Any] = []
    drop_indices: list[Any] = []

    dup_work = work.loc[dup_mask]
    for ts_val, group in dup_work.groupby(ts_col, sort=True):
        if _rows_equal(group, value_cols):
            # Exact identical duplicates collapse deterministically to the last copy.
            drop_indices.extend(group.index[:-1].tolist())
            identical_dropped += len(group) - 1
        else:
            conflict_ts_list.append(int(ts_val))
            if on_conflict == "quarantine":
                quarantine_indices.extend(group.index.tolist())
            elif on_conflict == "keep_last":
                drop_indices.extend(group.index[:-1].tolist())

    if conflict_ts_list and on_conflict == "raise":
        sample = ", ".join(str(x) for x in conflict_ts_list[:5])
        raise DuplicateConflictError(
            f"Conflicting duplicate values at {len(conflict_ts_list)} timestamp(s) "
            f"(sample {ts_col}: {sample}); pass on_conflict='quarantine' or 'keep_last' to handle explicitly",
            conflicting_timestamps=tuple(conflict_ts_list),
        )

    quarantined_df: pd.DataFrame | None = None
    if quarantine_indices:
        quarantined_df = work.loc[quarantine_indices].drop(columns=["__ml_avail_basis__"]).reset_index(drop=True)
        drop_indices.extend(quarantine_indices)

    clean = work.drop(index=drop_indices).reset_index(drop=True)
    clean_bases = clean.pop("__ml_avail_basis__").reset_index(drop=True)
    return (
        clean,
        clean_bases,
        quarantined_df,
        out_of_order,
        identical_dropped,
        len(conflict_ts_list),
        0 if quarantined_df is None else len(quarantined_df),
    )


def _detect_fixed_grid_gaps(ts_ms: pd.Series, width_ms: int) -> tuple[int | None, int, tuple[GapSpan, ...]]:
    if ts_ms.empty:
        return 0, 0, ()
    vals = ts_ms.to_numpy(dtype="int64", copy=False)
    if len(vals) == 1:
        return 1, 0, ()
    diffs = np.diff(vals)
    gaps: list[GapSpan] = []
    missing_total = 0
    for idx, delta in enumerate(diffs):
        missing = int((int(delta) + width_ms // 2) // width_ms) - 1
        if missing > 0:
            gaps.append(GapSpan(int(vals[idx]), int(vals[idx + 1]), missing))
            missing_total += missing
    expected = int((int(vals[-1]) - int(vals[0]) + width_ms // 2) // width_ms) + 1
    return expected, missing_total, tuple(gaps)


def _availability_order_diagnostics(
    available_ms: pd.Series, event_floor_ms: pd.Series
) -> tuple[int, int]:
    if available_ms.empty:
        return 0, 0
    avail_arr = available_ms.to_numpy(dtype="int64", copy=False)
    floor_arr = event_floor_ms.to_numpy(dtype="int64", copy=False)
    inversions = int(np.sum(np.diff(avail_arr) < 0)) if len(avail_arr) > 1 else 0
    delayed = int(np.sum(avail_arr > floor_arr))
    return inversions, delayed


def _build_missingness_report(
    df: pd.DataFrame,
    dataset: DatasetKind,
    *,
    present_in_source: set[str],
    expected_grid_count: int | None,
    missing_grid_points: int,
    gaps: tuple[GapSpan, ...],
    identical_duplicates_dropped: int,
    conflicting_duplicate_timestamps: int,
    quarantined_rows: int,
    out_of_order: int,
    availability_inversions: int = 0,
    delayed_availability_rows: int = 0,
    extra_dropped_for_keep_last: int = 0,
) -> MissingnessReport:
    n = len(df)
    null_counts = {col: int(df[col].isna().sum()) for col in df.columns}
    null_rates = {col: (float(cnt / n) if n > 0 else 0.0) for col, cnt in null_counts.items()}
    missing_optional = tuple(
        col for col in _OPTIONAL_BY_DATASET[dataset] if col not in present_in_source
    )
    total_dropped = identical_duplicates_dropped + extra_dropped_for_keep_last
    return MissingnessReport(
        row_count=n,
        expected_grid_count=expected_grid_count,
        missing_grid_points=missing_grid_points,
        gaps=gaps,
        null_counts=MappingProxyType(null_counts),
        null_rates=MappingProxyType(null_rates),
        missing_optional_columns=missing_optional,
        duplicate_timestamps_dropped=total_dropped,
        out_of_order_rows_detected=out_of_order,
        identical_duplicates_dropped=identical_duplicates_dropped,
        conflicting_duplicate_timestamps=conflicting_duplicate_timestamps,
        quarantined_rows=quarantined_rows,
        availability_inversions=availability_inversions,
        delayed_availability_rows=delayed_availability_rows,
    )


def _empty_canonical_df(dataset: DatasetKind) -> pd.DataFrame:
    cols = CANONICAL_COLUMNS[dataset]
    data: dict[str, pd.Series] = {}
    for col in cols:
        if col.endswith("_ms"):
            data[col] = pd.Series(dtype="int64")
        elif col in {"trade_count", "interval_hours"}:
            data[col] = pd.Series(dtype="Int64")
        else:
            data[col] = pd.Series(dtype="float64")
    return pd.DataFrame(data)


def normalize_klines(
    raw: pd.DataFrame,
    partition: PartitionKey,
    *,
    source_backend: str = "memory",
    source_paths: tuple[str, ...] = (),
    time_unit: TimeUnit = "auto",
    column_aliases: Mapping[str, str] | None = None,
    availability_basis: str | None = None,
    inventory_tags: Mapping[str, str] | None = None,
    validate_ohlc: bool = True,
    on_conflict: ConflictPolicy = "raise",
) -> NormalizedFrame:
    """Normalize OHLCV, Spot/Perp, or Mark/Index/Premium klines into the canonical contract."""
    if partition.dataset not in KLINE_DATASETS:
        raise ResearchError(f"normalize_klines cannot handle dataset={partition.dataset!r}")
    width_ms = FRAME_MS[partition.frame]
    tags = dict(inventory_tags or {})
    default_basis = availability_basis or ARCHIVE_FINAL_BAR

    if raw.empty:
        empty = _empty_canonical_df(partition.dataset)
        prov = DatasetProvenance(
            source_backend=source_backend,
            source_paths=source_paths,
            partition=partition,
            availability_basis=default_basis,
            source_time_unit="ms" if time_unit == "auto" else time_unit,
            inventory_tags=tags,
        )
        miss = _build_missingness_report(
            empty,
            partition.dataset,
            present_in_source=set(),
            expected_grid_count=0,
            missing_grid_points=0,
            gaps=(),
            identical_duplicates_dropped=0,
            conflicting_duplicate_timestamps=0,
            quarantined_rows=0,
            out_of_order=0,
        )
        return NormalizedFrame(empty, partition, prov, miss)

    df = _rename_with_aliases(raw, KLINE_COLUMN_ALIASES, column_aliases)

    # Guard contract-denominated volumes (e.g. OKX swap) from being misread as base volume.
    if (
        "volume" not in df.columns
        and "native_volume" in df.columns
        and "native_volume_unit" in df.columns
    ):
        units = set(df["native_volume_unit"].dropna().astype(str).str.lower().unique())
        if units and "contracts" not in units:
            df["volume"] = df["native_volume"]
        else:
            tags.setdefault("volume_unit_note", "native_volume_in_contracts_not_converted")

    # Resolve open_ms and close_ms (exclusive end).
    detected_unit = "ms"
    if "open_ms" in df.columns:
        open_ms, detected_unit = normalize_timestamp_series(df["open_ms"], unit=time_unit)
        if "close_ms" in df.columns:
            close_raw, _ = normalize_timestamp_series(df["close_ms"], unit=time_unit)
            inclusive_mask = close_raw == (open_ms + width_ms - 1)
            close_ms = close_raw.where(~inclusive_mask, close_raw + 1)
        else:
            close_ms = open_ms + width_ms
    elif "close_ms" in df.columns:
        close_ms, detected_unit = normalize_timestamp_series(df["close_ms"], unit=time_unit)
        open_ms = close_ms - width_ms
    elif "event_ms" in df.columns:
        close_ms, detected_unit = normalize_timestamp_series(df["event_ms"], unit=time_unit)
        open_ms = close_ms - width_ms
    else:
        raise ResearchError("Kline input requires open_ms/open_time, close_ms, or event_ts_utc")

    if ((close_ms - open_ms) != width_ms).any():
        raise ResearchError(
            f"Kline bar duration does not match partition frame {partition.frame!r} ({width_ms} ms)"
        )

    available_ms, row_bases = _resolve_row_availability(
        df,
        event_floor_ms=close_ms,
        fallback_ms=close_ms,
        fallback_basis=ARCHIVE_FINAL_BAR,
        explicit_basis_override=availability_basis,
        time_unit=time_unit,
        dataset_label=partition.dataset,
    )

    for price_col in ("open", "high", "low", "close"):
        if price_col not in df.columns:
            raise ResearchError(f"Missing required OHLC column: {price_col!r}")

    out = pd.DataFrame(
        {
            "open_ms": open_ms.astype("int64"),
            "close_ms": close_ms.astype("int64"),
            "available_ms": available_ms.astype("int64"),
            "open": _coerce_float_series(df["open"]),
            "high": _coerce_float_series(df["high"]),
            "low": _coerce_float_series(df["low"]),
            "close": _coerce_float_series(df["close"]),
        }
    )

    if validate_ohlc:
        valid_mask = out[["open", "high", "low", "close"]].notna().all(axis=1)
        if valid_mask.any():
            sub = out.loc[valid_mask]
            min_oc = np.minimum(sub["open"], sub["close"])
            max_oc = np.maximum(sub["open"], sub["close"])
            bad_envelope = (sub["low"] > min_oc + 1e-12) | (sub["high"] + 1e-12 < max_oc)
            if bad_envelope.any():
                raise ResearchError(
                    "Invalid OHLC envelope: low <= min(open, close) <= max(open, close) <= high violated"
                )
            if partition.dataset != "premium_klines" and (sub["low"] <= 0).any():
                raise ResearchError(
                    f"Non-positive prices are invalid for dataset {partition.dataset!r}"
                )

    present_in_source = set(df.columns)
    if partition.dataset == "klines":
        for vol_col in (
            "volume",
            "quote_volume",
            "taker_buy_volume",
            "taker_buy_quote_volume",
            "taker_sell_volume",
            "taker_sell_quote_volume",
        ):
            if vol_col in df.columns:
                series = _coerce_float_series(df[vol_col])
                if (series.dropna() < 0).any():
                    raise ResearchError(f"Negative values found in volume column {vol_col!r}")
                out[vol_col] = series
            else:
                out[vol_col] = np.nan

        if "trade_count" in df.columns:
            tc = _coerce_nullable_int_series(df["trade_count"])
            if (tc.dropna() < 0).any():
                raise ResearchError("Negative values found in trade_count")
            out["trade_count"] = tc
        else:
            out["trade_count"] = pd.Series(pd.NA, index=out.index, dtype="Int64")

        if "taker_sell_volume" not in present_in_source and {
            "volume",
            "taker_buy_volume",
        }.issubset(present_in_source):
            diff = out["volume"] - out["taker_buy_volume"]
            diff = diff.where(diff >= -1e-9, np.nan).clip(lower=0.0)
            out["taker_sell_volume"] = diff
            present_in_source.add("taker_sell_volume")

        if "taker_sell_quote_volume" not in present_in_source and {
            "quote_volume",
            "taker_buy_quote_volume",
        }.issubset(present_in_source):
            qdiff = out["quote_volume"] - out["taker_buy_quote_volume"]
            qdiff = qdiff.where(qdiff >= -1e-6, np.nan).clip(lower=0.0)
            out["taker_sell_quote_volume"] = qdiff
            present_in_source.add("taker_sell_quote_volume")

    out = out.loc[:, list(CANONICAL_COLUMNS[partition.dataset])]
    before_len = len(out)
    out, clean_bases, quarantined, out_of_order, identical_dupes, conflicts, q_rows = (
        _sort_and_deduplicate(out, "open_ms", basis_series=row_bases, on_conflict=on_conflict)
    )
    extra_keep_last = (
        max(0, before_len - len(out) - identical_dupes - q_rows)
        if on_conflict == "keep_last"
        else 0
    )
    if conflicts > 0:
        tags["conflict_policy"] = on_conflict

    expected, missing_pts, gaps = _detect_fixed_grid_gaps(out["open_ms"], width_ms)
    avail_inversions, delayed_rows = _availability_order_diagnostics(
        out["available_ms"], out["close_ms"]
    )
    summary_basis, basis_counts = _summarize_availability_bases(clean_bases)

    prov = DatasetProvenance(
        source_backend=source_backend,
        source_paths=source_paths,
        partition=partition,
        availability_basis=summary_basis or default_basis,
        source_time_unit=detected_unit,
        inventory_tags=tags,
        availability_basis_counts=basis_counts,
    )
    miss = _build_missingness_report(
        out,
        partition.dataset,
        present_in_source=present_in_source,
        expected_grid_count=expected,
        missing_grid_points=missing_pts,
        gaps=gaps,
        identical_duplicates_dropped=identical_dupes,
        conflicting_duplicate_timestamps=conflicts,
        quarantined_rows=q_rows,
        out_of_order=out_of_order,
        availability_inversions=avail_inversions,
        delayed_availability_rows=delayed_rows,
        extra_dropped_for_keep_last=extra_keep_last,
    )
    return NormalizedFrame(out, partition, prov, miss, quarantined=quarantined)


def analyze_funding_continuity(df: pd.DataFrame) -> FundingContinuityReport:
    """Analyze funding settlement cadence transitions and gaps using ``quant_research.funding.Cadence``."""
    if df.empty:
        return FundingContinuityReport(
            settlement_count=0,
            observed_intervals_hours=(),
            inferred_default_interval_hours=DEFAULT_FUNDING_INTERVAL_HOURS,
            transitions=(),
            missing_settlements=0,
            gaps=(),
        )

    cadence = Cadence()
    observed_hours: set[int] = set()
    transitions: list[FundingCadenceTransition] = []
    gaps: list[GapSpan] = []
    missing_total = 0
    last_hours: int | None = None
    prev_ms: int | None = None

    times = df["funding_time_ms"].tolist()
    intervals = (
        df["interval_hours"].tolist() if "interval_hours" in df.columns else [None] * len(times)
    )

    for ts_ms, raw_interval in zip(times, intervals, strict=True):
        declared = None if pd.isna(raw_interval) else int(raw_interval)
        missing = cadence.observe(int(ts_ms), declared)
        if missing > 0 and prev_ms is not None:
            gaps.append(GapSpan(prev_ms, int(ts_ms), missing))
            missing_total += missing

        eff_hours: int | None = declared
        if eff_hours is None and cadence.interval_ms is not None:
            eff_hours = round(cadence.interval_ms / HOUR)
        elif eff_hours is None and prev_ms is not None and missing == 0:
            elapsed = int(ts_ms) - prev_ms
            rounded = round(elapsed / HOUR)
            if 1 <= rounded <= 24 and abs(elapsed - rounded * HOUR) < 2 * FUNDING_GRACE:
                eff_hours = rounded

        if eff_hours is not None:
            observed_hours.add(eff_hours)
            if last_hours is not None and eff_hours != last_hours:
                transitions.append(FundingCadenceTransition(int(ts_ms), last_hours, eff_hours))
            last_hours = eff_hours
        prev_ms = int(ts_ms)

    default_hours = (
        DEFAULT_FUNDING_INTERVAL_HOURS
        if not observed_hours
        else (min(observed_hours) if len(observed_hours) == 1 else DEFAULT_FUNDING_INTERVAL_HOURS)
    )
    if cadence.interval_ms is not None and observed_hours:
        default_hours = round(cadence.interval_ms / HOUR)

    return FundingContinuityReport(
        settlement_count=len(times),
        observed_intervals_hours=tuple(sorted(observed_hours)),
        inferred_default_interval_hours=default_hours,
        transitions=tuple(transitions),
        missing_settlements=missing_total,
        gaps=tuple(gaps),
    )


def normalize_funding(
    raw: pd.DataFrame,
    partition: PartitionKey,
    *,
    source_backend: str = "memory",
    source_paths: tuple[str, ...] = (),
    time_unit: TimeUnit = "auto",
    column_aliases: Mapping[str, str] | None = None,
    availability_basis: str | None = None,
    inventory_tags: Mapping[str, str] | None = None,
    on_conflict: ConflictPolicy = "raise",
) -> NormalizedFrame:
    """Normalize perpetual funding settlements and compute cadence continuity diagnostics."""
    if partition.dataset != "funding":
        raise ResearchError(f"normalize_funding cannot handle dataset={partition.dataset!r}")
    tags = dict(inventory_tags or {})
    default_basis = availability_basis or ARCHIVE_SETTLEMENT_EVENT

    if raw.empty:
        empty = _empty_canonical_df("funding")
        continuity = analyze_funding_continuity(empty)
        prov = DatasetProvenance(
            source_backend=source_backend,
            source_paths=source_paths,
            partition=partition,
            availability_basis=default_basis,
            source_time_unit="ms" if time_unit == "auto" else time_unit,
            inventory_tags=tags,
        )
        miss = _build_missingness_report(
            empty,
            "funding",
            present_in_source=set(),
            expected_grid_count=0,
            missing_grid_points=0,
            gaps=(),
            identical_duplicates_dropped=0,
            conflicting_duplicate_timestamps=0,
            quarantined_rows=0,
            out_of_order=0,
        )
        return NormalizedFrame(empty, partition, prov, miss, funding_continuity=continuity)

    df = _rename_with_aliases(raw, FUNDING_COLUMN_ALIASES, column_aliases)
    if "funding_time_ms" not in df.columns or "funding_rate" not in df.columns:
        raise ResearchError("Funding input requires funding_time_ms/calc_time and funding_rate/rate")

    funding_ms, detected_unit = normalize_timestamp_series(df["funding_time_ms"], unit=time_unit)
    available_ms, row_bases = _resolve_row_availability(
        df,
        event_floor_ms=funding_ms,
        fallback_ms=funding_ms,
        fallback_basis=ARCHIVE_SETTLEMENT_EVENT,
        explicit_basis_override=availability_basis,
        time_unit=time_unit,
        dataset_label="funding",
    )

    out = pd.DataFrame(
        {
            "funding_time_ms": funding_ms.astype("int64"),
            "available_ms": available_ms.astype("int64"),
            "funding_rate": _coerce_float_series(df["funding_rate"]),
        }
    )

    present_in_source = set(df.columns)
    if "interval_hours" in df.columns:
        ih = _coerce_nullable_int_series(df["interval_hours"])
        bad_ih = ih.dropna()
        if ((bad_ih < 1) | (bad_ih > 24)).any():
            raise ResearchError("Funding interval_hours must lie in [1, 24]")
        out["interval_hours"] = ih
    else:
        out["interval_hours"] = pd.Series(pd.NA, index=out.index, dtype="Int64")

    if "mark_price" in df.columns:
        mp = _coerce_float_series(df["mark_price"])
        if (mp.dropna() <= 0).any():
            raise ResearchError("Funding mark_price must be strictly positive when present")
        out["mark_price"] = mp
    else:
        out["mark_price"] = np.nan

    out = out.loc[:, list(CANONICAL_COLUMNS["funding"])]
    before_len = len(out)
    out, clean_bases, quarantined, out_of_order, identical_dupes, conflicts, q_rows = (
        _sort_and_deduplicate(
            out, "funding_time_ms", basis_series=row_bases, on_conflict=on_conflict
        )
    )
    extra_keep_last = (
        max(0, before_len - len(out) - identical_dupes - q_rows)
        if on_conflict == "keep_last"
        else 0
    )
    if conflicts > 0:
        tags["conflict_policy"] = on_conflict

    continuity = analyze_funding_continuity(out)
    expected = len(out) + continuity.missing_settlements
    avail_inversions, delayed_rows = _availability_order_diagnostics(
        out["available_ms"], out["funding_time_ms"]
    )
    summary_basis, basis_counts = _summarize_availability_bases(clean_bases)

    prov = DatasetProvenance(
        source_backend=source_backend,
        source_paths=source_paths,
        partition=partition,
        availability_basis=summary_basis or default_basis,
        source_time_unit=detected_unit,
        inventory_tags=tags,
        availability_basis_counts=basis_counts,
    )
    miss = _build_missingness_report(
        out,
        "funding",
        present_in_source=present_in_source,
        expected_grid_count=expected,
        missing_grid_points=continuity.missing_settlements,
        gaps=continuity.gaps,
        identical_duplicates_dropped=identical_dupes,
        conflicting_duplicate_timestamps=conflicts,
        quarantined_rows=q_rows,
        out_of_order=out_of_order,
        availability_inversions=avail_inversions,
        delayed_availability_rows=delayed_rows,
        extra_dropped_for_keep_last=extra_keep_last,
    )
    return NormalizedFrame(
        out, partition, prov, miss, funding_continuity=continuity, quarantined=quarantined
    )


def normalize_oi_metrics(
    raw: pd.DataFrame,
    partition: PartitionKey,
    *,
    source_backend: str = "memory",
    source_paths: tuple[str, ...] = (),
    time_unit: TimeUnit = "auto",
    column_aliases: Mapping[str, str] | None = None,
    availability_basis: str | None = None,
    conservative_lag_ms: int | None = None,
    inventory_tags: Mapping[str, str] | None = None,
    on_conflict: ConflictPolicy = "raise",
) -> NormalizedFrame:
    """Normalize OI and same-file Long/Short ratio metrics with explicit lag and field semantics."""
    if partition.dataset != "oi_metrics":
        raise ResearchError(f"normalize_oi_metrics cannot handle dataset={partition.dataset!r}")
    tags = dict(inventory_tags or {})
    width_ms = FRAME_MS.get(partition.frame, FRAME_MS["5m"])
    lag = width_ms if conservative_lag_ms is None else int(conservative_lag_ms)
    if lag < 0:
        raise ResearchError("OI conservative_lag_ms must be nonnegative")
    fallback_basis = MODELED_CONSERVATIVE_LAG if lag > 0 else RECORDED_EVENT_TIME

    if raw.empty:
        empty = _empty_canonical_df("oi_metrics")
        prov = DatasetProvenance(
            source_backend=source_backend,
            source_paths=source_paths,
            partition=partition,
            availability_basis=availability_basis or fallback_basis,
            source_time_unit="ms" if time_unit == "auto" else time_unit,
            inventory_tags=tags,
        )
        miss = _build_missingness_report(
            empty,
            "oi_metrics",
            present_in_source=set(),
            expected_grid_count=0,
            missing_grid_points=0,
            gaps=(),
            identical_duplicates_dropped=0,
            conflicting_duplicate_timestamps=0,
            quarantined_rows=0,
            out_of_order=0,
        )
        return NormalizedFrame(empty, partition, prov, miss)

    raw_lower_cols = {str(c).strip().lower() for c in raw.columns}
    modeled_upper_col = (
        "content_upper_us_conservative" in raw_lower_cols
        and "available_ms" not in raw_lower_cols
    )
    df = _rename_with_aliases(raw, OI_METRICS_COLUMN_ALIASES, column_aliases)
    if "create_time_ms" not in df.columns or "sum_open_interest" not in df.columns:
        raise ResearchError(
            "OI/Metrics input requires create_time/create_time_ms and sum_open_interest"
        )

    create_ms, detected_unit = normalize_timestamp_series(df["create_time_ms"], unit=time_unit)
    available_ms, row_bases = _resolve_row_availability(
        df,
        event_floor_ms=create_ms,
        fallback_ms=create_ms + lag,
        fallback_basis=fallback_basis,
        explicit_basis_override=availability_basis,
        time_unit=time_unit,
        dataset_label="oi_metrics",
        modeled_available_col=modeled_upper_col,
    )

    out = pd.DataFrame(
        {
            "create_time_ms": create_ms.astype("int64"),
            "available_ms": available_ms.astype("int64"),
        }
    )

    present_in_source = set(df.columns)
    nonneg_cols = ("sum_open_interest", "sum_open_interest_value", "sum_taker_long_short_vol_ratio")
    positive_ratio_cols = (
        "count_toptrader_long_short_ratio",
        "sum_toptrader_long_short_ratio",
        "count_long_short_ratio",
    )

    for col in nonneg_cols + positive_ratio_cols:
        if col in df.columns:
            series = _coerce_float_series(df[col])
            valid = series.dropna()
            if col in nonneg_cols and (valid < 0).any():
                raise ResearchError(f"Negative values are invalid for OI/metrics column {col!r}")
            if col in positive_ratio_cols and (valid <= 0).any():
                raise ResearchError(f"Non-positive ratio values are invalid for column {col!r}")
            out[col] = series
        else:
            out[col] = np.nan

    out = out.loc[:, list(CANONICAL_COLUMNS["oi_metrics"])]
    before_len = len(out)
    out, clean_bases, quarantined, out_of_order, identical_dupes, conflicts, q_rows = (
        _sort_and_deduplicate(
            out, "create_time_ms", basis_series=row_bases, on_conflict=on_conflict
        )
    )
    extra_keep_last = (
        max(0, before_len - len(out) - identical_dupes - q_rows)
        if on_conflict == "keep_last"
        else 0
    )
    if conflicts > 0:
        tags["conflict_policy"] = on_conflict

    expected, missing_pts, gaps = _detect_fixed_grid_gaps(out["create_time_ms"], width_ms)
    avail_inversions, delayed_rows = _availability_order_diagnostics(
        out["available_ms"], out["create_time_ms"]
    )
    summary_basis, basis_counts = _summarize_availability_bases(clean_bases)

    prov = DatasetProvenance(
        source_backend=source_backend,
        source_paths=source_paths,
        partition=partition,
        availability_basis=summary_basis or (availability_basis or fallback_basis),
        source_time_unit=detected_unit,
        inventory_tags=tags,
        availability_basis_counts=basis_counts,
    )
    miss = _build_missingness_report(
        out,
        "oi_metrics",
        present_in_source=present_in_source,
        expected_grid_count=expected,
        missing_grid_points=missing_pts,
        gaps=gaps,
        identical_duplicates_dropped=identical_dupes,
        conflicting_duplicate_timestamps=conflicts,
        quarantined_rows=q_rows,
        out_of_order=out_of_order,
        availability_inversions=avail_inversions,
        delayed_availability_rows=delayed_rows,
        extra_dropped_for_keep_last=extra_keep_last,
    )
    return NormalizedFrame(out, partition, prov, miss, quarantined=quarantined)


def normalize_frame(
    raw: pd.DataFrame,
    partition: PartitionKey,
    **kwargs: Any,
) -> NormalizedFrame:
    """Dispatch normalization by ``partition.dataset``."""
    if partition.dataset in KLINE_DATASETS:
        return normalize_klines(raw, partition, **kwargs)
    if partition.dataset == "funding":
        return normalize_funding(raw, partition, **kwargs)
    if partition.dataset == "oi_metrics":
        return normalize_oi_metrics(raw, partition, **kwargs)
    raise ResearchError(f"Unsupported dataset kind: {partition.dataset!r}")
