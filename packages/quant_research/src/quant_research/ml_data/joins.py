"""Strictly causal as-of multi-timeframe and multi-source joins for ML feature panels."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from .._common import DAY, FUNDING_GRACE, FUNDING_WIDTH, HOUR, ResearchError
from ..records import LookaheadError
from .contracts import (
    FRAME_MS,
    DatasetProvenance,
    DelayedAvailabilityPolicy,
    NormalizedFrame,
    PartitionKey,
)

DEFAULT_JOIN_TOLERANCES_MS: Mapping[str, int] = MappingProxyType(
    {
        "funding": FUNDING_WIDTH + FUNDING_GRACE,
        "oi_metrics": HOUR,
        "spot": FRAME_MS["1h"],
        "mark": FRAME_MS["1h"],
        "index": FRAME_MS["1h"],
        "premium": FRAME_MS["1h"],
    }
)

_EVENT_TIME_CANDIDATES: tuple[str, ...] = (
    "close_ms",
    "funding_time_ms",
    "create_time_ms",
    "open_ms",
)


@dataclass(frozen=True, slots=True)
class JoinCoverage:
    """Alignment coverage and staleness summary for one auxiliary joined source."""

    prefix: str
    partition_id: str | None
    matched_rows: int
    total_anchor_rows: int
    match_rate: float
    max_staleness_ms: int | None
    observed_max_age_ms: int | None
    present: bool = True
    delayed_policy: DelayedAvailabilityPolicy = "latest_event"
    superseded_late_rows: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "prefix": self.prefix,
            "partition_id": self.partition_id,
            "present": self.present,
            "matched_rows": self.matched_rows,
            "total_anchor_rows": self.total_anchor_rows,
            "match_rate": round(self.match_rate, 6),
            "max_staleness_ms": self.max_staleness_ms,
            "observed_max_age_ms": self.observed_max_age_ms,
            "delayed_policy": self.delayed_policy,
            "superseded_late_rows": self.superseded_late_rows,
        }


@dataclass(frozen=True, slots=True)
class PanelFrame:
    """Multi-timeframe, multi-source aligned ML DataFrame with causal provenance."""

    data: pd.DataFrame
    anchor_partition: PartitionKey
    anchor_provenance: DatasetProvenance
    joined_sources: Mapping[str, DatasetProvenance]
    join_coverage: Mapping[str, JoinCoverage]
    absent_sources: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        return {
            "anchor_partition": self.anchor_partition.canonical_id,
            "rows": len(self.data),
            "columns": list(self.data.columns),
            "joined_sources": {k: v.as_dict() for k, v in self.joined_sources.items()},
            "join_coverage": {k: v.as_dict() for k, v in self.join_coverage.items()},
            "absent_sources": list(self.absent_sources),
        }


def _validate_anchor_key(df: pd.DataFrame, key_col: str, label: str) -> None:
    if key_col not in df.columns:
        raise ResearchError(f"{label} is missing join key column {key_col!r}")
    if df.empty:
        return
    if df[key_col].isna().any():
        raise ResearchError(f"{label} contains null values in join key {key_col!r}")
    vals = df[key_col].to_numpy(dtype="int64", copy=False)
    if len(vals) > 1:
        diffs = np.diff(vals)
        if (diffs < 0).any():
            raise ResearchError(f"{label} must be sorted chronologically by {key_col!r}")
        if (diffs == 0).any():
            raise ResearchError(f"{label} contains duplicate timestamps in {key_col!r}")


def _resolve_event_time_col(df: pd.DataFrame, event_time_col: str | None) -> str | None:
    if event_time_col is None:
        return None
    if event_time_col != "auto":
        if event_time_col not in df.columns:
            raise ResearchError(f"event_time_col {event_time_col!r} not found in aux_df")
        return event_time_col
    for candidate in _EVENT_TIME_CANDIDATES:
        if candidate in df.columns:
            return candidate
    return None


def _prepare_causal_aux(
    aux_df: pd.DataFrame,
    *,
    on: str,
    prefix: str,
    delayed_policy: DelayedAvailabilityPolicy,
    event_time_col: str | None,
) -> tuple[pd.DataFrame, int]:
    """Order and reconcile delayed/out-of-order availability on ``aux_df`` without lookahead.

    Policies when ``aux_df[on]`` contains availability inversions or same-availability ties:
      - ``"latest_event"`` (default): sort by ``(available_ms ASC, event_ms ASC)``, break exact
        ``available_ms`` ties in favor of the latest ``event_ms``, and drop any late-arriving row
        whose ``event_ms`` is strictly older than an already-available observation (latest-event
        watermark). Late rows are NEVER exposed before their ``available_ms``, and stale backfills
        cannot regress the latest-known state backwards.
      - ``"arrival_order"``: sort by ``(available_ms ASC, event_ms ASC)`` and collapse exact
        ``available_ms`` ties keeping the latest ``event_ms``; later arrivals supersede earlier ones.
      - ``"reject"``: fail closed on any non-monotonic or duplicate ``available_ms``.
    """
    if delayed_policy not in {"latest_event", "arrival_order", "reject"}:
        raise ResearchError(f"Unsupported delayed_policy: {delayed_policy!r}")
    if on not in aux_df.columns:
        raise ResearchError(f"aux_df({prefix}) is missing join key column {on!r}")
    if aux_df.empty:
        return aux_df.reset_index(drop=True), 0
    if aux_df[on].isna().any():
        raise ResearchError(f"aux_df({prefix}) contains null values in join key {on!r}")

    ev_col = _resolve_event_time_col(aux_df, event_time_col)
    if ev_col is not None:
        if aux_df[ev_col].isna().any():
            raise ResearchError(f"aux_df({prefix}) contains null values in {ev_col!r}")
        if (aux_df[on].astype("int64") < aux_df[ev_col].astype("int64")).any():
            raise LookaheadError(
                f"aux_df({prefix}) has {on} < {ev_col} (lookahead violation)"
            )

    avail_vals = aux_df[on].to_numpy(dtype="int64", copy=False)
    has_non_increasing = len(avail_vals) > 1 and bool((np.diff(avail_vals) <= 0).any())

    if not has_non_increasing:
        return aux_df.reset_index(drop=True), 0

    if delayed_policy == "reject":
        diffs = np.diff(avail_vals)
        if (diffs < 0).any():
            raise ResearchError(
                f"aux_df({prefix}) has out-of-order {on} (delayed_policy='reject')"
            )
        raise ResearchError(
            f"aux_df({prefix}) contains duplicate timestamps in {on!r} (delayed_policy='reject')"
        )

    work = aux_df.reset_index(drop=True).copy()
    if ev_col is not None:
        work = work.sort_values([on, ev_col], kind="mergesort").reset_index(drop=True)
    else:
        work = work.sort_values(on, kind="mergesort").reset_index(drop=True)

    # Collapse exact availability-time ties keeping the row with the latest event_ms (last row).
    before_tie = len(work)
    work = work.drop_duplicates(subset=[on], keep="last").reset_index(drop=True)
    superseded = before_tie - len(work)

    if delayed_policy == "latest_event" and ev_col is not None and len(work) > 1:
        ev_arr = work[ev_col].to_numpy(dtype="int64", copy=False)
        keep_mask = np.ones(len(work), dtype=bool)
        max_ev = int(ev_arr[0])
        for idx in range(1, len(ev_arr)):
            cur_ev = int(ev_arr[idx])
            if cur_ev < max_ev:
                keep_mask[idx] = False
                superseded += 1
            else:
                max_ev = cur_ev
        work = work.loc[keep_mask].reset_index(drop=True)

    return work, superseded


def asof_join_frame(
    anchor_df: pd.DataFrame,
    aux_df: pd.DataFrame,
    *,
    prefix: str,
    on: str = "available_ms",
    columns: Sequence[str] | None = None,
    max_staleness_ms: int | None = None,
    allow_exact_matches: bool = True,
    include_age_ms: bool = True,
    include_availability_flag: bool = True,
    delayed_policy: DelayedAvailabilityPolicy = "latest_event",
    event_time_col: str | None = "auto",
) -> tuple[pd.DataFrame, JoinCoverage]:
    """Perform a strictly backward causal as-of join (aux.available_ms <= anchor.available_ms).

    Never looks forward. Values older than ``max_staleness_ms`` become explicit ``NaN``.
    Legitimate delayed/out-of-order availability in ``aux_df`` is handled explicitly via
    ``delayed_policy`` (default ``"latest_event"``).
    """
    if not prefix or not prefix.strip():
        raise ResearchError("asof_join_frame requires a non-empty column prefix")
    if max_staleness_ms is not None and (type(max_staleness_ms) is not int or max_staleness_ms < 0):
        raise ResearchError("max_staleness_ms must be a non-negative integer or None")

    _validate_anchor_key(anchor_df, on, "anchor_df")
    prepared_aux, superseded_late = _prepare_causal_aux(
        aux_df,
        on=on,
        prefix=prefix,
        delayed_policy=delayed_policy,
        event_time_col=event_time_col,
    )

    value_cols = (
        [c for c in prepared_aux.columns if c != on]
        if columns is None
        else [c for c in columns if c in prepared_aux.columns and c != on]
    )

    result = anchor_df.reset_index(drop=True).copy()
    n_anchor = len(result)
    if n_anchor == 0 or prepared_aux.empty:
        for col in value_cols:
            out_col = f"{prefix}{col}"
            result[out_col] = pd.Series(np.nan, index=result.index, dtype="float64")
        if include_age_ms:
            result[f"{prefix}age_ms"] = pd.Series(pd.NA, index=result.index, dtype="Int64")
        if include_availability_flag:
            result[f"{prefix}is_available"] = pd.Series(False, index=result.index, dtype="bool")
        cov = JoinCoverage(
            prefix=prefix,
            partition_id=None,
            matched_rows=0,
            total_anchor_rows=n_anchor,
            match_rate=0.0,
            max_staleness_ms=max_staleness_ms,
            observed_max_age_ms=None,
            present=not prepared_aux.empty,
            delayed_policy=delayed_policy,
            superseded_late_rows=superseded_late,
        )
        return result, cov

    aux_ts_col = f"__aux_{prefix}ts__"
    right = prepared_aux.loc[:, [on, *value_cols]].copy()
    right[aux_ts_col] = right[on].astype("int64")
    rename_cols = {col: f"{prefix}{col}" for col in value_cols}
    right = right.rename(columns=rename_cols)

    left_keys = pd.DataFrame({on: result[on].astype("int64")})
    merged = pd.merge_asof(
        left_keys,
        right,
        on=on,
        direction="backward",
        tolerance=max_staleness_ms,
        allow_exact_matches=allow_exact_matches,
    )

    matched_ts = merged[aux_ts_col]
    valid_mask = matched_ts.notna()
    if valid_mask.any():
        ages = (
            result.loc[valid_mask, on].astype("int64")
            - matched_ts.loc[valid_mask].astype("int64")
        )
        if (ages < 0).any():
            raise LookaheadError(
                f"Causal violation in asof_join_frame({prefix}): negative age detected"
            )
        if not allow_exact_matches and (ages == 0).any():
            raise LookaheadError(
                f"Exact-timestamp match leaked when allow_exact_matches=False ({prefix})"
            )
        observed_max_age = int(ages.max())
    else:
        observed_max_age = None

    for out_col in rename_cols.values():
        result[out_col] = merged[out_col].to_numpy()

    if include_age_ms:
        age_series = pd.Series(pd.NA, index=result.index, dtype="Int64")
        if valid_mask.any():
            age_series.loc[valid_mask] = (
                result.loc[valid_mask, on].astype("int64")
                - matched_ts.loc[valid_mask].astype("int64")
            ).astype("Int64")
        result[f"{prefix}age_ms"] = age_series

    if include_availability_flag:
        result[f"{prefix}is_available"] = valid_mask.astype("bool")

    matched_count = int(valid_mask.sum())
    cov = JoinCoverage(
        prefix=prefix,
        partition_id=None,
        matched_rows=matched_count,
        total_anchor_rows=n_anchor,
        match_rate=(matched_count / n_anchor) if n_anchor > 0 else 0.0,
        max_staleness_ms=max_staleness_ms,
        observed_max_age_ms=observed_max_age,
        present=True,
        delayed_policy=delayed_policy,
        superseded_late_rows=superseded_late,
    )
    return result, cov


def _default_frame_tolerance(frame_name: str, anchor_frame: str) -> int:
    width = FRAME_MS.get(frame_name)
    anchor_width = FRAME_MS.get(anchor_frame, HOUR)
    if width is not None:
        return max(2 * width, anchor_width)
    return 2 * DAY


def build_multiframe_panel(
    anchor: NormalizedFrame,
    *,
    higher_frames: Mapping[str, NormalizedFrame | None] | None = None,
    spot: NormalizedFrame | None = None,
    mark: NormalizedFrame | None = None,
    index: NormalizedFrame | None = None,
    premium: NormalizedFrame | None = None,
    funding: NormalizedFrame | None = None,
    oi_metrics: NormalizedFrame | None = None,
    cross_assets: Mapping[str, NormalizedFrame | None] | None = None,
    tolerances_ms: Mapping[str, int | None] | None = None,
    include_age_ms: bool = True,
    include_availability_flag: bool = True,
    delayed_policy: DelayedAvailabilityPolicy = "latest_event",
) -> PanelFrame:
    """Align higher timeframes, spot/mark/index/premium, funding, OI/metrics, and cross-assets onto an anchor grid."""
    tols = dict(DEFAULT_JOIN_TOLERANCES_MS)
    if tolerances_ms:
        tols.update(tolerances_ms)

    panel_df = anchor.data.copy()
    joined_sources: dict[str, DatasetProvenance] = {}
    coverage_map: dict[str, JoinCoverage] = {}
    absent: list[str] = []

    def _attach(
        source_key: str,
        prefix: str,
        aux: NormalizedFrame | None,
        cols: Sequence[str],
        default_tol: int | None,
    ) -> None:
        nonlocal panel_df
        if aux is None:
            absent.append(source_key)
            return
        tol = tols.get(source_key, default_tol)
        panel_df, cov = asof_join_frame(
            panel_df,
            aux.data,
            prefix=prefix,
            columns=cols,
            max_staleness_ms=tol,
            allow_exact_matches=True,
            include_age_ms=include_age_ms,
            include_availability_flag=include_availability_flag,
            delayed_policy=delayed_policy,
        )
        joined_sources[source_key] = aux.provenance
        coverage_map[source_key] = JoinCoverage(
            prefix=cov.prefix,
            partition_id=aux.partition.canonical_id,
            matched_rows=cov.matched_rows,
            total_anchor_rows=cov.total_anchor_rows,
            match_rate=cov.match_rate,
            max_staleness_ms=cov.max_staleness_ms,
            observed_max_age_ms=cov.observed_max_age_ms,
            present=cov.present,
            delayed_policy=cov.delayed_policy,
            superseded_late_rows=cov.superseded_late_rows,
        )

    anchor_width = FRAME_MS.get(anchor.partition.frame, HOUR)

    for tf_name, tf_frame in sorted((higher_frames or {}).items()):
        _attach(
            f"tf_{tf_name}",
            f"tf_{tf_name}_",
            tf_frame,
            ("open", "high", "low", "close", "volume", "quote_volume"),
            _default_frame_tolerance(tf_name, anchor.partition.frame),
        )

    _attach(
        "spot",
        "spot_",
        spot,
        ("open", "high", "low", "close", "volume", "quote_volume", "trade_count"),
        max(anchor_width, FRAME_MS.get(spot.partition.frame, anchor_width) if spot else anchor_width),
    )
    _attach(
        "mark",
        "mark_",
        mark,
        ("open", "high", "low", "close"),
        max(anchor_width, FRAME_MS.get(mark.partition.frame, anchor_width) if mark else anchor_width),
    )
    _attach(
        "index",
        "index_",
        index,
        ("open", "high", "low", "close"),
        max(
            anchor_width,
            FRAME_MS.get(index.partition.frame, anchor_width) if index else anchor_width,
        ),
    )
    _attach(
        "premium",
        "premium_",
        premium,
        ("open", "high", "low", "close"),
        max(
            anchor_width,
            FRAME_MS.get(premium.partition.frame, anchor_width) if premium else anchor_width,
        ),
    )

    _attach(
        "funding",
        "funding_",
        funding,
        ("funding_rate", "interval_hours", "mark_price"),
        DEFAULT_JOIN_TOLERANCES_MS["funding"],
    )

    _attach(
        "oi_metrics",
        "oi_",
        oi_metrics,
        (
            "sum_open_interest",
            "sum_open_interest_value",
            "count_toptrader_long_short_ratio",
            "sum_toptrader_long_short_ratio",
            "count_long_short_ratio",
            "sum_taker_long_short_vol_ratio",
        ),
        max(DEFAULT_JOIN_TOLERANCES_MS["oi_metrics"], anchor_width),
    )

    for alias, cross_frame in sorted((cross_assets or {}).items()):
        key = alias.strip().lower()
        _attach(
            f"xasset_{key}",
            f"xasset_{key}_",
            cross_frame,
            ("open", "high", "low", "close", "volume", "quote_volume"),
            max(
                anchor_width,
                FRAME_MS.get(cross_frame.partition.frame, anchor_width)
                if cross_frame
                else anchor_width,
            ),
        )

    return PanelFrame(
        data=panel_df,
        anchor_partition=anchor.partition,
        anchor_provenance=anchor.provenance,
        joined_sources=MappingProxyType(joined_sources),
        join_coverage=MappingProxyType(coverage_map),
        absent_sources=tuple(absent),
    )
