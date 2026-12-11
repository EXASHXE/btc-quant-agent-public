"""Causal multi-source panel assembly for the ML feature store (reusing R2 catalog & as-of joins)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd

from ..._common import DAY, FUNDING_GRACE, HOUR, ResearchError
from ..contracts import (
    FRAME_MS,
    ConflictPolicy,
    DelayedAvailabilityPolicy,
    FundingContinuityReport,
    NormalizedFrame,
    PartitionKey,
    normalize_frame,
    normalize_market_type,
    normalize_symbol,
)
from ..features import compute_funding_event_features
from ..joins import (
    DEFAULT_JOIN_TOLERANCES_MS,
    JoinCoverage,
    PanelFrame,
    asof_join_frame,
    build_multiframe_panel,
)
from ..readers import DataCatalog, research_holdout_start_ms
from .derivation import resolve_kline_frame

_FUNDING_EVENT_COLUMNS: tuple[str, ...] = (
    "funding_time_ms",
    "rate_bps",
    "interval_hours",
    "carry_bps_day",
    "skew_6_30_bps",
    "carry_skew_6_30_bps_day",
    "carry_zscore_30",
    "contiguous_events",
    "window_gap_count_30",
    "window_continuous_30",
    "cadence_changed_30",
    "window_ready",
)

_OI_RATIO_COLUMNS: tuple[str, ...] = (
    "oi_sum_toptrader_long_short_ratio",
    "oi_count_toptrader_long_short_ratio",
    "oi_count_long_short_ratio",
    "oi_sum_taker_long_short_vol_ratio",
)


@dataclass(frozen=True, slots=True)
class FeaturePanelBundle:
    """Aligned causal panel plus bar derivation, funding event continuity, and source availability."""

    panel: PanelFrame
    bar_source: str
    warmup_start_ms: int
    warmup_bars_requested: int
    funding_continuity: FundingContinuityReport | None
    funding_event_coverage: JoinCoverage | None
    source_availability: Mapping[str, bool]
    auxiliary_bar_sources: Mapping[str, str]

    def summary(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "anchor_partition": self.panel.anchor_partition.canonical_id,
            "bar_source": self.bar_source,
            "rows": len(self.panel.data),
            "warmup_start_ms": self.warmup_start_ms,
            "warmup_bars_requested": self.warmup_bars_requested,
            "source_availability": dict(self.source_availability),
            "auxiliary_bar_sources": dict(self.auxiliary_bar_sources),
            "absent_sources": list(self.panel.absent_sources),
            "join_coverage": {k: v.as_dict() for k, v in self.panel.join_coverage.items()},
        }
        if self.funding_continuity is not None:
            payload["funding_continuity"] = self.funding_continuity.as_dict()
        if self.funding_event_coverage is not None:
            payload["funding_event_coverage"] = self.funding_event_coverage.as_dict()
        return payload


def _resolve_oi_partition(
    catalog: DataCatalog,
    venue: str,
    symbol: str,
    anchor_frame: str,
) -> PartitionKey | None:
    for cand_frame in (anchor_frame, "5m", "15m", "1h"):
        part = PartitionKey(venue, "perp", symbol, "oi_metrics", cand_frame)
        if catalog.has(part):
            return part
    return None


def _attach_funding_event_features(
    panel_df: pd.DataFrame,
    funding_frame: NormalizedFrame | None,
    *,
    max_staleness_ms: int | None = None,
    delayed_policy: DelayedAvailabilityPolicy = "latest_event",
) -> tuple[pd.DataFrame, JoinCoverage | None]:
    """Attach F04 distinct-settlement event features causally onto anchor bars with cadence staleness."""
    if funding_frame is None:
        return panel_df, None

    evt_df = compute_funding_event_features(funding_frame.data)
    tol = (
        DEFAULT_JOIN_TOLERANCES_MS["funding"]
        if max_staleness_ms is None
        else max_staleness_ms
    )
    joined, cov = asof_join_frame(
        panel_df,
        evt_df,
        prefix="funding_evt_",
        on="available_ms",
        columns=_FUNDING_EVENT_COLUMNS,
        max_staleness_ms=tol,
        allow_exact_matches=True,
        include_age_ms=True,
        include_availability_flag=True,
        delayed_policy=delayed_policy,
        event_time_col="funding_time_ms",
    )

    # Dynamic cadence staleness guard: if active settlement cadence is shorter than default 8h
    # (e.g. 4h or 1h), mark bars stale once age exceeds interval_hours * HOUR + FUNDING_GRACE.
    if not joined.empty and "funding_evt_age_ms" in joined.columns:
        avail_mask = joined["funding_evt_is_available"].fillna(False).astype("bool")
        age_ms = pd.to_numeric(joined["funding_evt_age_ms"], errors="coerce")
        ih = pd.to_numeric(joined["funding_evt_interval_hours"], errors="coerce")
        dynamic_limit = ih * float(HOUR) + float(FUNDING_GRACE)
        stale_by_cadence = avail_mask & age_ms.notna() & dynamic_limit.notna() & (age_ms > dynamic_limit)
        if stale_by_cadence.any():
            joined.loc[stale_by_cadence, "funding_evt_is_available"] = False
            for col in _FUNDING_EVENT_COLUMNS:
                full_col = f"funding_evt_{col}"
                if full_col in joined.columns:
                    joined.loc[stale_by_cadence, full_col] = np.nan
            joined.loc[stale_by_cadence, "funding_evt_window_ready"] = 0.0
            valid_after = joined["funding_evt_is_available"].fillna(False).astype("bool")
            matched_after = int(valid_after.sum())
            n_anchor = len(joined)
            obs_max = (
                int(age_ms.loc[valid_after].max()) if valid_after.any() else None
            )
            cov = JoinCoverage(
                prefix=cov.prefix,
                partition_id=funding_frame.partition.canonical_id,
                matched_rows=matched_after,
                total_anchor_rows=n_anchor,
                match_rate=(matched_after / n_anchor) if n_anchor > 0 else 0.0,
                max_staleness_ms=cov.max_staleness_ms,
                observed_max_age_ms=obs_max,
                present=cov.present,
                delayed_policy=cov.delayed_policy,
                superseded_late_rows=cov.superseded_late_rows,
            )
        else:
            cov = JoinCoverage(
                prefix=cov.prefix,
                partition_id=funding_frame.partition.canonical_id,
                matched_rows=cov.matched_rows,
                total_anchor_rows=cov.total_anchor_rows,
                match_rate=cov.match_rate,
                max_staleness_ms=cov.max_staleness_ms,
                observed_max_age_ms=cov.observed_max_age_ms,
                present=cov.present,
                delayed_policy=cov.delayed_policy,
                superseded_late_rows=cov.superseded_late_rows,
            )

    return joined, cov


def build_feature_panel(
    catalog: DataCatalog,
    *,
    venue: str,
    market_type: str,
    symbol: str,
    frame: str,
    start_ms: int,
    end_ms: int,
    warmup_bars: int = 300,
    funding_warmup_events: int = 45,
    prefer_native: bool = True,
    allow_derived: bool = True,
    source_frame: str | None = None,
    include_higher_frames: Sequence[str] = (),
    benchmark_symbol: str = "BTCUSDT",
    delayed_policy: DelayedAvailabilityPolicy = "latest_event",
    on_conflict: ConflictPolicy = "raise",
) -> FeaturePanelBundle:
    """Assemble a strictly causal, warmed-up multi-source panel for one (venue, market, symbol, frame).

    Reuses DATA02 R2 ``DataCatalog``, ``NormalizedFrame``, ``asof_join_frame``, and
    ``build_multiframe_panel`` without duplicating normalization or join logic.
    """
    if start_ms >= end_ms:
        raise ResearchError(f"Invalid panel window: start_ms ({start_ms}) >= end_ms ({end_ms})")
    if warmup_bars < 0:
        raise ResearchError(f"warmup_bars must be >= 0, got {warmup_bars}")

    if catalog.enforce_research_boundary:
        cutoff = research_holdout_start_ms()
        if start_ms >= cutoff or end_ms > cutoff:
            raise ResearchError(
                f"Feature panel window [{start_ms}, {end_ms}) violates sealed holdout cutoff ({cutoff})"
            )

    norm_venue = venue.strip().lower()
    norm_market = normalize_market_type(market_type)
    norm_symbol = normalize_symbol(symbol)
    norm_frame = normalize_frame(frame, dataset="klines")
    norm_bench = normalize_symbol(benchmark_symbol)
    width_ms = FRAME_MS[norm_frame]

    # Ensure sufficient bar warmup for both finite windows and physical 24h intraday volatility.
    min_24h_bars = (DAY // width_ms + 10) if (width_ms < DAY and DAY % width_ms == 0) else 0
    effective_warmup_bars = max(warmup_bars, min_24h_bars) if warmup_bars > 0 else 0
    warmup_ms = effective_warmup_bars * width_ms
    warmup_start_ms = max(0, start_ms - warmup_ms)
    # Funding lookback spans enough settlement intervals (default 45 * 8h = 15 days) to warm up 30-event skew.
    funding_lookback_ms = max(warmup_ms, funding_warmup_events * 8 * HOUR)
    funding_start_ms = max(0, start_ms - funding_lookback_ms)

    anchor_part = PartitionKey(norm_venue, norm_market, norm_symbol, "klines", norm_frame)
    anchor, bar_source = resolve_kline_frame(
        catalog,
        anchor_part,
        start_ms=warmup_start_ms,
        end_ms=end_ms,
        prefer_native=prefer_native,
        allow_derived=allow_derived,
        source_frame=source_frame,
        optional=False,
        allow_empty=True,
        on_conflict=on_conflict,
    )
    assert anchor is not None

    aux_bar_sources: dict[str, str] = {}

    # Higher timeframes (optional)
    higher_map: dict[str, NormalizedFrame | None] = {}
    for htf in include_higher_frames:
        htf_norm = normalize_frame(htf, dataset="klines")
        if FRAME_MS[htf_norm] <= width_ms:
            continue
        htf_part = PartitionKey(norm_venue, norm_market, norm_symbol, "klines", htf_norm)
        htf_frame, htf_src = resolve_kline_frame(
            catalog,
            htf_part,
            start_ms=max(0, warmup_start_ms - 2 * FRAME_MS[htf_norm]),
            end_ms=end_ms,
            prefer_native=prefer_native,
            allow_derived=allow_derived,
            optional=True,
            allow_empty=True,
            on_conflict=on_conflict,
        )
        higher_map[htf_norm] = htf_frame if (htf_frame is not None and not htf_frame.empty) else None
        aux_bar_sources[f"tf_{htf_norm}"] = htf_src

    # Synchronized spot klines (genuine spot only; never proxied by index/mark)
    spot_part = PartitionKey(norm_venue, "spot", norm_symbol, "klines", norm_frame)
    spot_frame, spot_src = resolve_kline_frame(
        catalog,
        spot_part,
        start_ms=warmup_start_ms,
        end_ms=end_ms,
        prefer_native=True,
        allow_derived=True,
        optional=True,
        allow_empty=True,
        on_conflict=on_conflict,
    )
    if spot_frame is not None and spot_frame.empty:
        spot_frame = None
        spot_src = "missing"
    aux_bar_sources["spot"] = spot_src

    # Perpetual auxiliary datasets (only applicable for perp market_type)
    mark_frame: NormalizedFrame | None = None
    index_frame: NormalizedFrame | None = None
    premium_frame: NormalizedFrame | None = None
    funding_frame: NormalizedFrame | None = None
    oi_frame: NormalizedFrame | None = None

    if norm_market == "perp":
        for ds_name, key_label in (
            ("mark_klines", "mark"),
            ("index_klines", "index"),
            ("premium_klines", "premium"),
        ):
            ds_part = PartitionKey(norm_venue, "perp", norm_symbol, ds_name, norm_frame)  # type: ignore[arg-type]
            resolved_f, resolved_src = resolve_kline_frame(
                catalog,
                ds_part,
                start_ms=warmup_start_ms,
                end_ms=end_ms,
                prefer_native=True,
                allow_derived=True,
                optional=True,
                allow_empty=True,
                on_conflict=on_conflict,
            )
            if resolved_f is not None and resolved_f.empty:
                resolved_f = None
                resolved_src = "missing"
            aux_bar_sources[key_label] = resolved_src
            if key_label == "mark":
                mark_frame = resolved_f
            elif key_label == "index":
                index_frame = resolved_f
            else:
                premium_frame = resolved_f

        fund_part = PartitionKey(norm_venue, "perp", norm_symbol, "funding", "settlement")
        if catalog.has(fund_part):
            funding_frame = catalog.read(
                fund_part,
                start_ms=funding_start_ms,
                end_ms=end_ms,
                optional=True,
                allow_empty=True,
                on_conflict=on_conflict,
            )
            if funding_frame is not None and funding_frame.empty:
                funding_frame = None

        oi_part = _resolve_oi_partition(catalog, norm_venue, norm_symbol, norm_frame)
        if oi_part is not None:
            oi_frame = catalog.read(
                oi_part,
                start_ms=max(0, warmup_start_ms - HOUR),
                end_ms=end_ms,
                optional=True,
                allow_empty=True,
                on_conflict=on_conflict,
            )
            if oi_frame is not None and oi_frame.empty:
                oi_frame = None

    # Cross-asset BTC context ONLY for non-BTC symbols (avoid degenerate self-benchmark join).
    cross_assets: dict[str, NormalizedFrame | None] = {}
    if norm_symbol != norm_bench:
        btc_part = PartitionKey(norm_venue, norm_market, norm_bench, "klines", norm_frame)
        btc_frame, btc_src = resolve_kline_frame(
            catalog,
            btc_part,
            start_ms=warmup_start_ms,
            end_ms=end_ms,
            prefer_native=prefer_native,
            allow_derived=allow_derived,
            optional=True,
            allow_empty=True,
            on_conflict=on_conflict,
        )
        if btc_frame is not None and not btc_frame.empty:
            cross_assets["btc"] = btc_frame
            aux_bar_sources["cross_asset_btc"] = btc_src
        else:
            aux_bar_sources["cross_asset_btc"] = "missing"
    else:
        aux_bar_sources["cross_asset_btc"] = "not_applicable_self_benchmark"

    panel = build_multiframe_panel(
        anchor,
        higher_frames=higher_map or None,
        spot=spot_frame,
        mark=mark_frame,
        index=index_frame,
        premium=premium_frame,
        funding=funding_frame,
        oi_metrics=oi_frame,
        cross_assets=cross_assets or None,
        include_age_ms=True,
        include_availability_flag=True,
        delayed_policy=delayed_policy,
    )

    enriched_df, funding_evt_cov = _attach_funding_event_features(
        panel.data,
        funding_frame,
        delayed_policy=delayed_policy,
    )
    enriched_df["bar_width_ms"] = np.int64(width_ms)

    enriched_panel = PanelFrame(
        data=enriched_df,
        anchor_partition=panel.anchor_partition,
        anchor_provenance=panel.anchor_provenance,
        joined_sources=panel.joined_sources,
        join_coverage=panel.join_coverage,
        absent_sources=panel.absent_sources,
    )

    has_extended = (
        not anchor.empty
        and "trade_count" not in anchor.missingness.missing_optional_columns
        and "taker_buy_quote_volume" not in anchor.missingness.missing_optional_columns
        and bool(enriched_df["trade_count"].notna().any())
        and bool(enriched_df["taker_buy_quote_volume"].notna().any())
    )
    has_oi_ratios = any(
        col in enriched_df.columns and bool(enriched_df[col].notna().any())
        for col in _OI_RATIO_COLUMNS
    )
    source_availability = {
        "klines": not anchor.empty,
        "klines_extended": has_extended,
        "spot": spot_frame is not None,
        "mark": mark_frame is not None,
        "index": index_frame is not None,
        "premium": premium_frame is not None,
        "funding": funding_frame is not None,
        "oi_metrics": oi_frame is not None,
        "oi_ratios": has_oi_ratios,
        "cross_asset_btc": "btc" in cross_assets,
    }

    return FeaturePanelBundle(
        panel=enriched_panel,
        bar_source=bar_source,
        warmup_start_ms=warmup_start_ms,
        warmup_bars_requested=effective_warmup_bars,
        funding_continuity=funding_frame.funding_continuity if funding_frame is not None else None,
        funding_event_coverage=funding_evt_cov,
        source_availability=MappingProxyType(source_availability),
        auxiliary_bar_sources=MappingProxyType(aux_bar_sources),
    )
