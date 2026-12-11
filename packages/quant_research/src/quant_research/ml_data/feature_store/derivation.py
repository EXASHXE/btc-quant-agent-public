"""Causal bar derivation and native/derived kline resolution for the ML feature store."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd

from ..._common import ResearchError
from ...records import LookaheadError
from ..contracts import (
    FRAME_MS,
    KLINE_DATASETS,
    MissingPartitionError,
    NormalizedFrame,
    PartitionKey,
    normalize_frame,
)
from ..normalization import normalize_klines
from ..readers import DataCatalog, research_holdout_start_ms

SUPPORTED_STORE_FRAMES: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")

_CANDIDATE_SOURCE_FRAMES: tuple[str, ...] = ("4h", "1h", "15m", "5m", "1m")


def _floor_to_width(ts_ms: int, width_ms: int) -> int:
    return (ts_ms // width_ms) * width_ms


def derive_ohlcv_bars(
    source: NormalizedFrame,
    target_frame: str,
    *,
    require_complete_buckets: bool = True,
) -> NormalizedFrame:
    """Causally derive higher-timeframe closed bars from a finer NormalizedFrame.

    Guarantees:
      - ``target_width_ms > source_width_ms`` and evenly divisible.
      - Zero forward leakage: each derived bar closes at ``bucket_close_ms`` and has
        ``available_ms = max(bucket_close_ms, max(constituent available_ms))``.
      - Zero invented bars: incomplete buckets (missing constituent sub-bars or
        unclosed trailing buckets) are dropped when ``require_complete_buckets=True``.
      - Zero zero-filling of missing optional columns: volume/flow/trade_count sums use
        ``min_count=expected_subbars`` so absent columns remain ``NaN`` / ``<NA>``.
    """
    if source.partition.dataset not in KLINE_DATASETS:
        raise ResearchError(
            f"derive_ohlcv_bars only supports kline datasets, got {source.partition.dataset!r}"
        )

    target_norm = normalize_frame(target_frame, dataset=source.partition.dataset)
    src_width = FRAME_MS.get(source.partition.frame)
    tgt_width = FRAME_MS.get(target_norm)
    if src_width is None or tgt_width is None:
        raise ResearchError(
            f"Unsupported derivation frames: {source.partition.frame!r} -> {target_norm!r}"
        )
    if tgt_width <= src_width:
        raise ResearchError(
            f"Target frame {target_norm!r} ({tgt_width}ms) must be strictly coarser than "
            f"source frame {source.partition.frame!r} ({src_width}ms)"
        )
    if tgt_width % src_width != 0:
        raise ResearchError(
            f"Target frame {target_norm!r} is not an integer multiple of {source.partition.frame!r}"
        )

    target_partition = PartitionKey(
        venue=source.partition.venue,
        market_type=source.partition.market_type,
        symbol=source.partition.symbol,
        dataset=source.partition.dataset,
        frame=target_norm,
    )
    expected_subbars = tgt_width // src_width

    base_tags = dict(source.provenance.inventory_tags)
    base_tags["bar_source"] = f"derived_from_{source.partition.frame}"
    base_tags["derived_from_partition"] = source.partition.canonical_id
    base_tags["expected_subbars_per_bucket"] = str(expected_subbars)

    df = source.data
    if df.empty:
        base_tags["incomplete_buckets_dropped"] = "0"
        return normalize_klines(
            pd.DataFrame(),
            target_partition,
            source_backend=source.provenance.source_backend,
            source_paths=source.provenance.source_paths,
            time_unit="ms",
            availability_basis=source.provenance.availability_basis,
            inventory_tags=base_tags,
        )

    close_ms = df["close_ms"].to_numpy(dtype="int64", copy=False)
    avail_ms = df["available_ms"].to_numpy(dtype="int64", copy=False)
    if (avail_ms < close_ms).any():
        raise LookaheadError(
            f"Source frame {source.partition.canonical_id} has available_ms < close_ms"
        )

    work = df.sort_values("open_ms", kind="mergesort").reset_index(drop=True).copy()
    bucket_open = (work["open_ms"].to_numpy(dtype="int64", copy=False) // tgt_width) * tgt_width
    work["__bucket_open_ms__"] = bucket_open

    grouped = work.groupby("__bucket_open_ms__", sort=True)
    counts = grouped["open_ms"].count()
    if require_complete_buckets:
        valid_buckets = counts[counts == expected_subbars].index
        incomplete_dropped = int((counts != expected_subbars).sum())
    else:
        valid_buckets = counts[counts > 0].index
        incomplete_dropped = 0

    base_tags["incomplete_buckets_dropped"] = str(incomplete_dropped)
    if len(valid_buckets) == 0:
        return normalize_klines(
            pd.DataFrame(),
            target_partition,
            source_backend=source.provenance.source_backend,
            source_paths=source.provenance.source_paths,
            time_unit="ms",
            availability_basis=source.provenance.availability_basis,
            inventory_tags=base_tags,
        )

    valid_work = work.loc[work["__bucket_open_ms__"].isin(valid_buckets)]
    grp = valid_work.groupby("__bucket_open_ms__", sort=True)

    bucket_open_arr = valid_buckets.to_numpy(dtype="int64")
    bucket_close_arr = bucket_open_arr + tgt_width
    max_avail_arr = grp["available_ms"].max().to_numpy(dtype="int64")
    # Never available earlier than the derived bucket's close OR any constituent bar's availability.
    derived_avail = np.maximum(bucket_close_arr, max_avail_arr)

    agg_data: dict[str, object] = {
        "open_ms": bucket_open_arr,
        "close_ms": bucket_close_arr,
        "available_ms": derived_avail,
        "open": grp["open"].first().to_numpy(dtype="float64"),
        "high": grp["high"].max().to_numpy(dtype="float64"),
        "low": grp["low"].min().to_numpy(dtype="float64"),
        "close": grp["close"].last().to_numpy(dtype="float64"),
    }

    missing_opt = set(source.missingness.missing_optional_columns)
    if source.partition.dataset == "klines":
        min_req = expected_subbars if require_complete_buckets else 1
        for vol_col in (
            "volume",
            "quote_volume",
            "taker_buy_volume",
            "taker_buy_quote_volume",
            "taker_sell_volume",
            "taker_sell_quote_volume",
        ):
            if vol_col in valid_work.columns and vol_col not in missing_opt:
                summed = grp[vol_col].sum(min_count=min_req)
                agg_data[vol_col] = summed.to_numpy(dtype="float64")
        if "trade_count" in valid_work.columns and "trade_count" not in missing_opt:
            tc_sum = grp["trade_count"].sum(min_count=min_req)
            agg_data["trade_count"] = pd.Series(tc_sum.to_numpy(), dtype="Int64")

    derived_df = pd.DataFrame(agg_data)
    return normalize_klines(
        derived_df,
        target_partition,
        source_backend=source.provenance.source_backend,
        source_paths=source.provenance.source_paths,
        time_unit="ms",
        availability_basis=source.provenance.availability_basis,
        inventory_tags=base_tags,
    )


def find_derivation_source_frame(
    catalog: DataCatalog,
    partition: PartitionKey,
    *,
    candidate_frames: Sequence[str] = _CANDIDATE_SOURCE_FRAMES,
) -> str | None:
    """Find the coarsest finer bar frame in ``catalog`` that divides ``partition.frame`` evenly."""
    tgt_width = FRAME_MS.get(partition.frame)
    if tgt_width is None:
        return None
    for cand in candidate_frames:
        cand_width = FRAME_MS.get(cand)
        if cand_width is None or cand_width >= tgt_width or tgt_width % cand_width != 0:
            continue
        cand_part = PartitionKey(
            venue=partition.venue,
            market_type=partition.market_type,
            symbol=partition.symbol,
            dataset=partition.dataset,
            frame=cand,
        )
        if catalog.has(cand_part):
            return cand
    return None


def resolve_kline_frame(
    catalog: DataCatalog,
    partition: PartitionKey,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    prefer_native: bool = True,
    allow_derived: bool = True,
    source_frame: str | None = None,
    require_complete_buckets: bool = True,
    optional: bool = False,
    allow_empty: bool = False,
    on_conflict: str = "raise",
) -> tuple[NormalizedFrame | None, str]:
    """Read native kline partition or causally derive it from a finer available partition."""
    if partition.dataset not in KLINE_DATASETS:
        raise ResearchError(
            f"resolve_kline_frame expects a kline dataset, got {partition.dataset!r}"
        )

    if prefer_native and source_frame is None and catalog.has(partition):
        frame = catalog.read(
            partition,
            start_ms=start_ms,
            end_ms=end_ms,
            optional=optional,
            allow_empty=allow_empty,
            on_conflict=on_conflict,  # type: ignore[arg-type]
        )
        if frame is not None and not frame.empty:
            return frame, "native"
        if frame is not None and (allow_empty or not allow_derived):
            return frame, "native"

    if not allow_derived:
        if optional:
            return None, "missing"
        raise MissingPartitionError(
            f"Native partition {partition.canonical_id} not available and allow_derived=False"
        )

    resolved_src = source_frame or find_derivation_source_frame(catalog, partition)
    if resolved_src is None:
        if optional:
            return None, "missing"
        raise MissingPartitionError(
            f"No native or derivable source partition available for {partition.canonical_id}"
        )

    src_part = PartitionKey(
        venue=partition.venue,
        market_type=partition.market_type,
        symbol=partition.symbol,
        dataset=partition.dataset,
        frame=resolved_src,
    )
    tgt_width = FRAME_MS[partition.frame]
    # Align read start backward to include full constituent sub-bars of the bucket closing at start_ms.
    aligned_start = None if start_ms is None else max(0, _floor_to_width(start_ms, tgt_width) - tgt_width)
    aligned_end = end_ms
    if catalog.enforce_research_boundary:
        cutoff = research_holdout_start_ms()
        if aligned_end is not None and aligned_end > cutoff:
            raise ResearchError(
                f"Requested end_ms ({aligned_end}) exceeds sealed holdout boundary ({cutoff})"
            )

    src_frame = catalog.read(
        src_part,
        start_ms=aligned_start,
        end_ms=aligned_end,
        optional=optional,
        allow_empty=True,
        on_conflict=on_conflict,  # type: ignore[arg-type]
    )
    if src_frame is None or src_frame.empty:
        if optional:
            return None, "missing"
        if allow_empty:
            empty_derived = derive_ohlcv_bars(
                src_frame
                if src_frame is not None
                else normalize_klines(pd.DataFrame(), src_part),
                partition.frame,
                require_complete_buckets=require_complete_buckets,
            )
            return empty_derived, f"derived_from_{resolved_src}"
        raise MissingPartitionError(
            f"Source partition {src_part.canonical_id} had no rows to derive {partition.canonical_id}"
        )

    derived = derive_ohlcv_bars(
        src_frame,
        partition.frame,
        require_complete_buckets=require_complete_buckets,
    )
    # Clip derived frame strictly to requested [start_ms, end_ms) available_ms window.
    df = derived.data
    if not df.empty and (start_ms is not None or end_ms is not None):
        mask = pd.Series(True, index=df.index)
        if start_ms is not None:
            mask &= df["available_ms"] >= start_ms
        if end_ms is not None:
            mask &= df["available_ms"] < end_ms
        if not mask.all():
            clipped_df = df.loc[mask].reset_index(drop=True)
            absent = [c for c in derived.missingness.missing_optional_columns if c in clipped_df.columns]
            clipped_in = clipped_df.drop(columns=absent) if absent else clipped_df
            derived = normalize_klines(
                clipped_in,
                partition,
                source_backend=derived.provenance.source_backend,
                source_paths=derived.provenance.source_paths,
                time_unit="ms",
                availability_basis=derived.provenance.availability_basis,
                inventory_tags=derived.provenance.inventory_tags,
                on_conflict=on_conflict,  # type: ignore[arg-type]
            )

    if derived.empty and not allow_empty:
        if optional:
            return None, "missing"
        raise MissingPartitionError(
            f"Derived partition {partition.canonical_id} produced 0 complete bars in [{start_ms}, {end_ms})"
        )
    return derived, f"derived_from_{resolved_src}"
