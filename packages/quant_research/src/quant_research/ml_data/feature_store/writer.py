"""Scalable monthly Parquet partition writer, manifests, coverage reports, and readiness matrix."""

from __future__ import annotations

import gc
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from ..._common import ResearchError, digest, jsonable, local_path
from ..contracts import (
    FRAME_MS,
    ConflictPolicy,
    DelayedAvailabilityPolicy,
    PartitionKey,
    normalize_frame,
    normalize_market_type,
    normalize_symbol,
)
from ..features import (
    FEATURE_CATEGORIES,
    FEATURE_REGISTRY_VERSION,
    FEATURE_STORE_SCHEMA_VERSION,
    FeatureRegistry,
    feature_store_registry,
    map_regime_state_labels,
    map_vol_overlay_labels,
)
from ..readers import DataCatalog, _resolve_parquet_files, research_holdout_start_ms
from .derivation import SUPPORTED_STORE_FRAMES, find_derivation_source_frame
from .panel import build_feature_panel
from .runtime import (
    HeavyLockInfo,
    R5ResourcePolicy,
    ResourceAdmissionError,
    SourceManifestVerification,
    check_r5_resource_admission,
    exclusive_heavy_lock,
    sample_resource_snapshot,
    stream_file_sha256,
    verify_source_manifest_integrity,
)

_PERIOD_MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")

_AUX_CLOCK_PREFIXES: tuple[str, ...] = (
    "spot",
    "mark",
    "index",
    "premium",
    "funding",
    "oi",
    "xasset_btc",
)

_OI_RATIO_RAW_COLUMNS: tuple[str, ...] = (
    "sum_toptrader_long_short_ratio",
    "count_toptrader_long_short_ratio",
    "count_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
)


def _catalog_entry_has_oi_ratios(
    catalog: DataCatalog,
    venue: str,
    symbol: str,
) -> bool:
    """Check whether cataloged oi_metrics Parquet schema exposes the 4 Binance L/S ratio fields."""
    entries = getattr(catalog, "_entries", {})
    for fr in ("5m", "15m", "1h"):
        part = PartitionKey(venue, "perp", symbol, "oi_metrics", fr)
        entry = entries.get(part)
        if entry is None:
            continue
        if entry.backend in {"parquet", "duckdb_parquet"}:
            files = _resolve_parquet_files(
                entry.locator,
                enforce_research_boundary=catalog.enforce_research_boundary,
            )
            if not files:
                continue
            try:
                schema_names = set(pq.ParquetFile(files[0]).schema_arrow.names)
            except (OSError, pa.ArrowInvalid):
                schema_names = set()
            if all(col in schema_names for col in _OI_RATIO_RAW_COLUMNS):
                return True
    return False


def _resolve_first_open_ms(
    catalog: DataCatalog,
    part_key: PartitionKey,
    *,
    allow_derived: bool = True,
    source_frame: str | None = None,
) -> int | None:
    """Determine earliest raw bar open_ms for a partition cheaply (first Parquet file only)."""
    entries = getattr(catalog, "_entries", {})
    target_part = part_key
    if not catalog.has(target_part) and allow_derived:
        src_fr = source_frame or find_derivation_source_frame(catalog, part_key)
        if src_fr is None:
            return None
        target_part = PartitionKey(
            part_key.venue, part_key.market_type, part_key.symbol, part_key.dataset, src_fr
        )
    entry = entries.get(target_part)
    if entry is None:
        return None
    if entry.backend in {"parquet", "duckdb_parquet"}:
        files = _resolve_parquet_files(
            entry.locator,
            enforce_research_boundary=catalog.enforce_research_boundary,
        )
        if not files:
            return None
        pf = pq.ParquetFile(files[0])
        col_name = next(
            (c for c in ("open_ms", "open_time", "open_time_ms", "timestamp") if c in pf.schema_arrow.names),
            None,
        )
        if col_name is None:
            return None
        tbl = pq.read_table(files[0], columns=[col_name])
        if tbl.num_rows == 0:
            return None
        vals = tbl.column(0).to_numpy(zero_copy_only=False)
        return int(np.nanmin(vals))
    # Fallback for SQLite / other backends: read tiny earliest window via catalog? Skip expensive scan.
    return None


def compute_time_grid_reconciliation(
    *,
    available_ms: np.ndarray | Sequence[int],
    period_start_ms: int,
    period_end_ms: int,
    bar_width_ms: int,
    first_open_ms: int | None = None,
) -> dict[str, Any]:
    """Reconcile actual closed-bar available_ms timestamps against the exact logical UTC bar grid."""
    nominal_rows = (period_end_ms - period_start_ms) // bar_width_ms
    if first_open_ms is not None:
        if first_open_ms % bar_width_ms == 0:
            first_bucket_open = first_open_ms
        else:
            first_bucket_open = ((first_open_ms // bar_width_ms) + 1) * bar_width_ms
        first_closed_ms = first_bucket_open + bar_width_ms
    else:
        first_closed_ms = period_start_ms

    grid_start = max(period_start_ms, first_closed_ms)
    if grid_start >= period_end_ms:
        expected_listed_rows = 0
    else:
        # First on-grid timestamp >= grid_start aligned to period_start_ms + k * bar_width_ms
        rem = (grid_start - period_start_ms) % bar_width_ms
        aligned_start = grid_start if rem == 0 else grid_start + (bar_width_ms - rem)
        if aligned_start >= period_end_ms:
            expected_listed_rows = 0
        else:
            expected_listed_rows = ((period_end_ms - aligned_start - 1) // bar_width_ms) + 1
            grid_start = aligned_start

    prelisting_rows = max(0, nominal_rows - expected_listed_rows)
    arr = np.asarray(available_ms, dtype="int64")
    observed_rows = int(arr.size)
    if observed_rows == 0:
        on_grid_unique = 0
        off_grid_rows = 0
        dup_rows = 0
    else:
        on_grid_mask = (
            (arr >= grid_start)
            & (arr < period_end_ms)
            & (((arr - period_start_ms) % bar_width_ms) == 0)
        )
        on_grid_vals = arr[on_grid_mask]
        on_grid_unique = int(np.unique(on_grid_vals).size)
        dup_rows = int(on_grid_vals.size - on_grid_unique)
        off_grid_rows = int(observed_rows - on_grid_vals.size)

    missing_listed_rows = max(0, expected_listed_rows - on_grid_unique)
    cov_listed = (
        round(on_grid_unique / expected_listed_rows, 6) if expected_listed_rows > 0 else None
    )
    cov_calendar = round(on_grid_unique / nominal_rows, 6) if nominal_rows > 0 else None
    return {
        "bar_width_ms": int(bar_width_ms),
        "first_open_ms": None if first_open_ms is None else int(first_open_ms),
        "first_expected_closed_ms": int(first_closed_ms),
        "nominal_calendar_grid_rows": int(nominal_rows),
        "prelisting_grid_rows": int(prelisting_rows),
        "expected_listed_grid_rows": int(expected_listed_rows),
        "observed_rows": int(observed_rows),
        "observed_on_grid_rows": int(on_grid_unique),
        "duplicate_grid_rows": int(dup_rows),
        "off_grid_rows": int(off_grid_rows),
        "missing_listed_grid_rows": int(missing_listed_rows),
        "time_grid_coverage_rate": cov_listed,
        "calendar_grid_coverage_rate": cov_calendar,
    }


def parse_month_period_bounds_ms(period: str) -> tuple[int, int]:
    """Convert 'YYYY-MM' into UTC epoch ms bounds [start_ms, end_ms)."""
    match = _PERIOD_MONTH_RE.fullmatch(period.strip())
    if not match:
        raise ResearchError(f"Monthly period must use 'YYYY-MM' format, got {period!r}")
    year, month = int(match[1]), int(match[2])
    if month < 1 or month > 12:
        raise ResearchError(f"Invalid month in period: {period!r}")
    start_dt = datetime(year, month, 1, tzinfo=UTC)
    end_dt = (
        datetime(year + 1, 1, 1, tzinfo=UTC)
        if month == 12
        else datetime(year, month + 1, 1, tzinfo=UTC)
    )
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def enumerate_month_periods(start_period: str, end_period: str) -> tuple[str, ...]:
    """Inclusive list of 'YYYY-MM' periods from start_period through end_period."""
    s_ms, _ = parse_month_period_bounds_ms(start_period)
    e_ms, _ = parse_month_period_bounds_ms(end_period)
    if s_ms > e_ms:
        raise ResearchError(f"start_period ({start_period}) > end_period ({end_period})")
    y, m = (int(x) for x in start_period.strip().split("-"))
    ey, em = (int(x) for x in end_period.strip().split("-"))
    out: list[str] = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}-{m:02d}")
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return tuple(out)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_output_root(path: Path | str, *, enforce_research_boundary: bool = True) -> Path:
    resolved = local_path(path)
    if enforce_research_boundary and any("holdout" in p.casefold() for p in resolved.parts):
        raise ResearchError(f"Feature store output path cannot reference holdout: {resolved}")
    return resolved


def build_feature_table_schema(registry: FeatureRegistry) -> pa.Schema:
    """Deterministic PyArrow schema shared across all materialized feature-store partitions."""
    fields: list[pa.Field] = [
        pa.field("venue", pa.string(), nullable=False),
        pa.field("market_type", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("frame", pa.string(), nullable=False),
        pa.field("bar_source", pa.string(), nullable=False),
        pa.field("open_ms", pa.int64(), nullable=False),
        pa.field("close_ms", pa.int64(), nullable=False),
        pa.field("available_ms", pa.int64(), nullable=False),
        pa.field("bar_width_ms", pa.int64(), nullable=False),
    ]
    for pfx in _AUX_CLOCK_PREFIXES:
        fields.append(pa.field(f"{pfx}_is_available", pa.bool_(), nullable=False))
        fields.append(pa.field(f"{pfx}_age_ms", pa.int64(), nullable=True))

    fields.append(pa.field("regime_state", pa.string(), nullable=True))
    fields.append(pa.field("vol_overlay", pa.string(), nullable=True))

    for spec in registry.list():
        fields.append(pa.field(spec.name, pa.float64(), nullable=True))

    meta = {
        b"quant_schema_version": FEATURE_STORE_SCHEMA_VERSION.encode("utf-8"),
        b"quant_registry_version": FEATURE_REGISTRY_VERSION.encode("utf-8"),
        b"quant_registry_hash": registry.registry_hash.encode("utf-8"),
    }
    return pa.schema(fields, metadata=meta)


def export_feature_registry_manifest(registry: FeatureRegistry) -> dict[str, Any]:
    """Produce the deterministic JSON manifest describing all registered causal features."""
    by_category: dict[str, list[str]] = {cat: [] for cat in FEATURE_CATEGORIES}
    for spec in registry.list():
        by_category[spec.category].append(spec.name)
    return {
        "schema_version": FEATURE_STORE_SCHEMA_VERSION,
        "registry_version": FEATURE_REGISTRY_VERSION,
        "registry_hash": registry.registry_hash,
        "feature_count": len(registry.names()),
        "categories": list(registry.categories()),
        "category_counts": {k: len(v) for k, v in by_category.items()},
        "features": registry.describe(),
    }


def _compute_field_stats(df: pd.DataFrame, feature_names: Sequence[str]) -> dict[str, dict[str, Any]]:
    n = len(df)
    stats: dict[str, dict[str, Any]] = {}
    for name in feature_names:
        series = pd.to_numeric(df[name], errors="coerce").astype("float64") if name in df.columns else pd.Series(dtype="float64")
        arr = series.to_numpy(dtype="float64", copy=False)
        finite = arr[np.isfinite(arr)]
        valid = int(finite.size)
        nulls = n - valid
        cov = (valid / n) if n > 0 else 0.0
        stats[name] = {
            "row_count": n,
            "valid_count": valid,
            "null_count": nulls,
            "coverage_rate": round(cov, 6),
            "missingness_rate": round(1.0 - cov if n > 0 else 0.0, 6),
            "min": None if valid == 0 else round(float(np.min(finite)), 8),
            "p50": None if valid == 0 else round(float(np.median(finite)), 8),
            "max": None if valid == 0 else round(float(np.max(finite)), 8),
        }
    return stats


def _compute_asset_profile_descriptive(df: pd.DataFrame) -> dict[str, Any]:
    """Strictly descriptive pre-holdout asset profile (scale/vol/regime counts; zero outcomes)."""
    regime_counts: dict[str, int] = {}
    if "regime_state" in df.columns:
        vc = df["regime_state"].fillna("UNAVAILABLE").value_counts()
        regime_counts = {str(k): int(v) for k, v in sorted(vc.items())}
    vol_overlay_counts: dict[str, int] = {}
    if "vol_overlay" in df.columns:
        vc2 = df["vol_overlay"].fillna("UNAVAILABLE").value_counts()
        vol_overlay_counts = {str(k): int(v) for k, v in sorted(vc2.items())}

    med_log_qvol = None
    if "asset_scale_log_qvol_30" in df.columns:
        s = pd.to_numeric(df["asset_scale_log_qvol_30"], errors="coerce").dropna()
        if not s.empty:
            med_log_qvol = round(float(s.median()), 6)

    med_daily_vol = None
    if "realized_vol_20_daily_equiv" in df.columns:
        s2 = pd.to_numeric(df["realized_vol_20_daily_equiv"], errors="coerce").dropna()
        if not s2.empty:
            med_daily_vol = round(float(s2.median()), 6)

    return {
        "median_log1p_quote_volume_30": med_log_qvol,
        "median_daily_equiv_vol_20": med_daily_vol,
        "regime_state_counts": regime_counts,
        "vol_overlay_counts": vol_overlay_counts,
    }


def build_readiness_matrix(
    catalog: DataCatalog,
    registry: FeatureRegistry | None = None,
    *,
    venue: str = "binance",
    market_type: str = "perp",
    symbols: Sequence[str] = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT", "HYPEUSDT"),
    frames: Sequence[str] = SUPPORTED_STORE_FRAMES,
    benchmark_symbol: str = "BTCUSDT",
) -> dict[str, Any]:
    """Inspect current catalog availability vs DATA03 targets per symbol, frame, and feature category."""
    reg = registry or feature_store_registry()
    norm_venue = venue.strip().lower()
    norm_market = normalize_market_type(market_type)
    norm_bench = normalize_symbol(benchmark_symbol)

    matrix: dict[str, Any] = {}
    for raw_sym in symbols:
        sym = normalize_symbol(raw_sym)
        sym_entry: dict[str, Any] = {}

        has_funding = catalog.has(PartitionKey(norm_venue, "perp", sym, "funding", "settlement"))
        has_oi = any(
            catalog.has(PartitionKey(norm_venue, "perp", sym, "oi_metrics", fr))
            for fr in ("5m", "15m", "1h")
        )
        has_oi_ratios = has_oi and _catalog_entry_has_oi_ratios(catalog, norm_venue, sym)
        # Note: dev_research.sqlite OI contains sum_open_interest + sum_open_interest_value only,
        # while Binance DATA03 normalized metrics include all 4 same-file L/S ratio columns.
        has_spot_any = any(
            catalog.has(PartitionKey(norm_venue, "spot", sym, "klines", fr))
            for fr in ("1m", "5m", "15m", "1h", "4h", "1d")
        )
        has_mark_any = any(
            catalog.has(PartitionKey(norm_venue, "perp", sym, "mark_klines", fr))
            for fr in ("1m", "5m", "15m", "1h", "4h", "1d")
        )
        has_index_any = any(
            catalog.has(PartitionKey(norm_venue, "perp", sym, "index_klines", fr))
            for fr in ("1m", "5m", "15m", "1h", "4h", "1d")
        )
        has_prem_any = any(
            catalog.has(PartitionKey(norm_venue, "perp", sym, "premium_klines", fr))
            for fr in ("1m", "5m", "15m", "1h", "4h", "1d")
        )

        for raw_fr in frames:
            fr = normalize_frame(raw_fr, dataset="klines")
            part = PartitionKey(norm_venue, norm_market, sym, "klines", fr)
            if catalog.has(part):
                bar_mode = "READY_NATIVE"
            else:
                src = find_derivation_source_frame(catalog, part)
                bar_mode = f"READY_DERIVED_FROM_{src}" if src else "PENDING_DATA03"

            bench_part = PartitionKey(norm_venue, norm_market, norm_bench, "klines", fr)
            has_btc_ctx = (sym != norm_bench) and (
                catalog.has(bench_part) or find_derivation_source_frame(catalog, bench_part) is not None
            )

            cat_status: dict[str, str] = {}
            if bar_mode == "PENDING_DATA03":
                for cat in FEATURE_CATEGORIES:
                    cat_status[cat] = "PENDING_DATA03"
            else:
                cat_status["price_technical"] = bar_mode
                cat_status["volatility"] = bar_mode
                cat_status["volume_liquidity"] = bar_mode
                cat_status["regime"] = bar_mode
                if sym == norm_bench:
                    cat_status["cross_asset"] = "NOT_APPLICABLE_SELF_BENCHMARK"
                elif has_btc_ctx:
                    cat_status["cross_asset"] = "READY"
                else:
                    cat_status["cross_asset"] = "PENDING_DATA03"

                deriv_avail = sum(
                    [has_funding, has_oi, has_spot_any, has_mark_any, has_index_any, has_prem_any]
                )
                if deriv_avail == 0:
                    cat_status["derivatives"] = "PENDING_DATA03"
                elif deriv_avail < 6:
                    cat_status["derivatives"] = "PARTIAL_MISSING_AUX"
                elif has_oi_ratios:
                    cat_status["derivatives"] = "READY"
                else:
                    cat_status["derivatives"] = "PARTIAL_PENDING_OI_RATIOS"

            sym_entry[fr] = {
                "anchor_bar_status": bar_mode,
                "sources_cataloged": {
                    "spot": has_spot_any,
                    "mark": has_mark_any,
                    "index": has_index_any,
                    "premium": has_prem_any,
                    "funding": has_funding,
                    "oi_metrics": has_oi,
                    "oi_ratios": has_oi_ratios,
                    "cross_asset_btc": has_btc_ctx,
                },
                "category_status": cat_status,
            }
        matrix[sym] = sym_entry

    return {
        "schema_version": FEATURE_STORE_SCHEMA_VERSION,
        "registry_version": FEATURE_REGISTRY_VERSION,
        "registry_hash": reg.registry_hash,
        "venue": norm_venue,
        "market_type": norm_market,
        "catalog_summary": catalog.coverage_summary(),
        "readiness_by_symbol_frame": matrix,
    }


@dataclass(frozen=True, slots=True)
class FeatureStoreConfig:
    """Configuration for deterministic monthly feature-store materialization."""

    output_root: Path
    venue: str = "binance"
    market_type: str = "perp"
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    frames: tuple[str, ...] = SUPPORTED_STORE_FRAMES
    periods: tuple[str, ...] = ()
    warmup_bars: int = 300
    funding_warmup_events: int = 45
    prefer_native: bool = True
    allow_derived: bool = True
    source_frame: str | None = None
    benchmark_symbol: str = "BTCUSDT"
    delayed_policy: DelayedAvailabilityPolicy = "latest_event"
    on_conflict: ConflictPolicy = "raise"
    enforce_research_boundary: bool = True
    data03_materialization_status: str = "pending_data03_full_materialization"
    source_manifest_path: Path | None = None
    source_manifest_sha256: str | None = None
    sealed_manifest_path: Path | None = None
    verify_source_checksums: bool = False
    use_staging: bool = False
    resume: bool = False
    publish_manifest: bool = True
    heavy_lock_path: Path | None = None
    enforce_r5_admission: bool = False
    r5_policy: R5ResourcePolicy | None = None
    symbol_periods: Mapping[str, tuple[str, ...]] | None = None

    def __post_init__(self) -> None:
        out = _check_output_root(
            self.output_root, enforce_research_boundary=self.enforce_research_boundary
        )
        object.__setattr__(self, "output_root", out)
        object.__setattr__(self, "venue", self.venue.strip().lower())
        object.__setattr__(self, "market_type", normalize_market_type(self.market_type))
        object.__setattr__(
            self, "symbols", tuple(normalize_symbol(s) for s in self.symbols)
        )
        object.__setattr__(
            self, "frames", tuple(normalize_frame(f, dataset="klines") for f in self.frames)
        )
        object.__setattr__(self, "periods", tuple(p.strip() for p in self.periods))
        object.__setattr__(self, "benchmark_symbol", normalize_symbol(self.benchmark_symbol))
        if self.source_manifest_path is not None:
            object.__setattr__(self, "source_manifest_path", local_path(self.source_manifest_path))
        if self.sealed_manifest_path is not None:
            object.__setattr__(self, "sealed_manifest_path", local_path(self.sealed_manifest_path))
        if self.heavy_lock_path is not None:
            object.__setattr__(self, "heavy_lock_path", local_path(self.heavy_lock_path))
        if self.symbol_periods is not None:
            norm_sp = {
                normalize_symbol(k): tuple(p.strip() for p in v)
                for k, v in self.symbol_periods.items()
            }
            object.__setattr__(self, "symbol_periods", norm_sp)

    def periods_for_symbol(self, symbol: str) -> tuple[str, ...]:
        norm_sym = normalize_symbol(symbol)
        if self.symbol_periods and norm_sym in self.symbol_periods:
            return self.symbol_periods[norm_sym]
        return self.periods


@dataclass(frozen=True, slots=True)
class PartitionWriteRecord:
    """Deterministic metadata and checksum for one materialized monthly feature Parquet file."""

    venue: str
    market_type: str
    symbol: str
    frame: str
    period: str
    bar_source: str
    relative_path: str
    rows: int
    warmup_rows_prepended: int
    warmup_start_ms: int
    period_start_ms: int
    period_end_ms: int
    observed_start_ms: int | None
    observed_end_ms: int | None
    file_bytes: int
    sha256: str
    source_availability: Mapping[str, bool]
    auxiliary_bar_sources: Mapping[str, str]
    skipped_features: Mapping[str, str]
    field_stats: Mapping[str, Mapping[str, Any]]
    asset_profile: Mapping[str, Any]
    funding_continuity: Mapping[str, Any] | None = None
    time_grid: Mapping[str, Any] | None = None

    def as_dict(self, *, include_field_stats: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "venue": self.venue,
            "market_type": self.market_type,
            "symbol": self.symbol,
            "frame": self.frame,
            "period": self.period,
            "bar_source": self.bar_source,
            "relative_path": self.relative_path,
            "rows": self.rows,
            "warmup_rows_prepended": self.warmup_rows_prepended,
            "warmup_start_ms": self.warmup_start_ms,
            "period_start_ms": self.period_start_ms,
            "period_end_ms": self.period_end_ms,
            "observed_start_ms": self.observed_start_ms,
            "observed_end_ms": self.observed_end_ms,
            "file_bytes": self.file_bytes,
            "sha256": self.sha256,
            "source_availability": dict(self.source_availability),
            "auxiliary_bar_sources": dict(self.auxiliary_bar_sources),
            "skipped_features": dict(self.skipped_features),
            "asset_profile": dict(self.asset_profile),
        }
        if self.funding_continuity is not None:
            payload["funding_continuity"] = dict(self.funding_continuity)
        if self.time_grid is not None:
            payload["time_grid"] = dict(self.time_grid)
        if include_field_stats:
            payload["field_stats"] = {k: dict(v) for k, v in self.field_stats.items()}
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> PartitionWriteRecord:
        return cls(
            venue=str(payload["venue"]),
            market_type=str(payload["market_type"]),
            symbol=str(payload["symbol"]),
            frame=str(payload["frame"]),
            period=str(payload["period"]),
            bar_source=str(payload["bar_source"]),
            relative_path=str(payload["relative_path"]),
            rows=int(payload["rows"]),
            warmup_rows_prepended=int(payload["warmup_rows_prepended"]),
            warmup_start_ms=int(payload["warmup_start_ms"]),
            period_start_ms=int(payload["period_start_ms"]),
            period_end_ms=int(payload["period_end_ms"]),
            observed_start_ms=(
                None if payload.get("observed_start_ms") is None else int(payload["observed_start_ms"])
            ),
            observed_end_ms=(
                None if payload.get("observed_end_ms") is None else int(payload["observed_end_ms"])
            ),
            file_bytes=int(payload["file_bytes"]),
            sha256=str(payload["sha256"]),
            source_availability=dict(payload.get("source_availability", {})),
            auxiliary_bar_sources=dict(payload.get("auxiliary_bar_sources", {})),
            skipped_features=dict(payload.get("skipped_features", {})),
            field_stats={k: dict(v) for k, v in payload.get("field_stats", {}).items()},
            asset_profile=dict(payload.get("asset_profile", {})),
            funding_continuity=(
                None
                if payload.get("funding_continuity") is None
                else dict(payload["funding_continuity"])
            ),
            time_grid=(
                None if payload.get("time_grid") is None else dict(payload["time_grid"])
            ),
        )


class FeatureStoreBuilder:
    """Idempotent monthly partition builder with boundary warm-up, staging resume, and deterministic manifests."""

    def __init__(
        self,
        catalog: DataCatalog,
        config: FeatureStoreConfig,
        *,
        registry: FeatureRegistry | None = None,
    ) -> None:
        self.catalog = catalog
        self.config = config
        self.registry = registry or feature_store_registry()
        self.schema = build_feature_table_schema(self.registry)
        self._first_open_cache: dict[tuple[str, str], int | None] = {}

    def _get_first_open_ms(self, symbol: str, frame: str) -> int | None:
        key = (symbol, frame)
        if key not in self._first_open_cache:
            part_key = PartitionKey(
                self.config.venue, self.config.market_type, symbol, "klines", frame
            )
            self._first_open_cache[key] = _resolve_first_open_ms(
                self.catalog,
                part_key,
                allow_derived=self.config.allow_derived,
                source_frame=self.config.source_frame,
            )
        return self._first_open_cache[key]

    def _staging_record_path(self, symbol: str, frame: str, period: str) -> Path:
        return (
            self.config.output_root
            / "_staging"
            / "records"
            / f"venue={self.config.venue}"
            / f"market_type={self.config.market_type}"
            / f"symbol={symbol}"
            / f"frame={frame}"
            / f"period={period}.json"
        )

    def _staging_fingerprint(self, source_manifest_sha256: str | None) -> str:
        return digest(
            jsonable(
                {
                    "schema_version": FEATURE_STORE_SCHEMA_VERSION,
                    "registry_version": FEATURE_REGISTRY_VERSION,
                    "registry_hash": self.registry.registry_hash,
                    "source_manifest_sha256": source_manifest_sha256,
                    "venue": self.config.venue,
                    "market_type": self.config.market_type,
                    "warmup_bars": self.config.warmup_bars,
                    "funding_warmup_events": self.config.funding_warmup_events,
                    "prefer_native": self.config.prefer_native,
                    "allow_derived": self.config.allow_derived,
                    "source_frame": self.config.source_frame,
                    "benchmark_symbol": self.config.benchmark_symbol,
                    "delayed_policy": self.config.delayed_policy,
                    "on_conflict": self.config.on_conflict,
                }
            )
        )

    def _try_load_staged_partition(
        self,
        *,
        symbol: str,
        frame: str,
        period: str,
        staging_fingerprint: str,
    ) -> tuple[str, PartitionWriteRecord | dict[str, Any]] | None:
        rec_path = self._staging_record_path(symbol, frame, period)
        if not rec_path.is_file():
            return None
        try:
            payload = json.loads(rec_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if payload.get("staging_fingerprint") != staging_fingerprint:
            return None
        status = payload.get("status")
        if status == "skipped" and isinstance(payload.get("skip_record"), Mapping):
            return ("skipped", dict(payload["skip_record"]))
        if status == "written" and isinstance(payload.get("record"), Mapping):
            rec = PartitionWriteRecord.from_dict(payload["record"])
            pq_path = self.config.output_root / rec.relative_path
            if not pq_path.is_file():
                return None
            actual_sha, actual_bytes = stream_file_sha256(pq_path)
            if actual_sha != rec.sha256 or actual_bytes != rec.file_bytes:
                return None
            return ("written", rec)
        return None

    def _save_staged_partition(
        self,
        *,
        symbol: str,
        frame: str,
        period: str,
        staging_fingerprint: str,
        record: PartitionWriteRecord | None = None,
        skip_record: Mapping[str, Any] | None = None,
    ) -> None:
        rec_path = self._staging_record_path(symbol, frame, period)
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        if record is not None:
            payload: dict[str, Any] = {
                "status": "written",
                "staging_fingerprint": staging_fingerprint,
                "record": record.as_dict(include_field_stats=True),
            }
        else:
            payload = {
                "status": "skipped",
                "staging_fingerprint": staging_fingerprint,
                "skip_record": dict(skip_record or {}),
            }
        _write_json_atomic(rec_path, payload)

    def partition_path(self, symbol: str, frame: str, period: str) -> Path:
        return (
            self.config.output_root
            / "partitions"
            / f"venue={self.config.venue}"
            / f"market_type={self.config.market_type}"
            / f"symbol={symbol}"
            / f"frame={frame}"
            / f"period={period}"
            / "features.parquet"
        )

    def _assemble_output_dataframe(
        self,
        *,
        symbol: str,
        frame: str,
        bar_source: str,
        panel_df: pd.DataFrame,
        feat_df: pd.DataFrame,
        period_start_ms: int,
        period_end_ms: int,
    ) -> pd.DataFrame:
        n_full = len(panel_df)
        combined = pd.DataFrame(index=range(n_full))
        combined["venue"] = self.config.venue
        combined["market_type"] = self.config.market_type
        combined["symbol"] = symbol
        combined["frame"] = frame
        combined["bar_source"] = bar_source
        combined["open_ms"] = panel_df["open_ms"].astype("int64").to_numpy()
        combined["close_ms"] = panel_df["close_ms"].astype("int64").to_numpy()
        combined["available_ms"] = panel_df["available_ms"].astype("int64").to_numpy()
        combined["bar_width_ms"] = panel_df["bar_width_ms"].astype("int64").to_numpy()

        for pfx in _AUX_CLOCK_PREFIXES:
            avail_col = f"{pfx}_is_available"
            age_col = f"{pfx}_age_ms"
            if avail_col in panel_df.columns:
                combined[avail_col] = panel_df[avail_col].fillna(False).astype("bool").to_numpy()
            else:
                combined[avail_col] = np.zeros(n_full, dtype=bool)
            if age_col in panel_df.columns:
                combined[age_col] = pd.array(panel_df[age_col], dtype="Int64")
            else:
                combined[age_col] = pd.array([pd.NA] * n_full, dtype="Int64")

        combined["regime_state"] = (
            map_regime_state_labels(feat_df["regime_state_code"]).to_numpy()
            if "regime_state_code" in feat_df.columns
            else np.array([None] * n_full, dtype=object)
        )
        combined["vol_overlay"] = (
            map_vol_overlay_labels(feat_df["vol_overlay_code"]).to_numpy()
            if "vol_overlay_code" in feat_df.columns
            else np.array([None] * n_full, dtype=object)
        )

        for spec in self.registry.list():
            if spec.name in feat_df.columns:
                combined[spec.name] = (
                    pd.to_numeric(feat_df[spec.name], errors="coerce")
                    .astype("float64")
                    .to_numpy()
                )
            else:
                combined[spec.name] = np.full(n_full, np.nan, dtype="float64")

        mask = (combined["available_ms"] >= period_start_ms) & (
            combined["available_ms"] < period_end_ms
        )
        sliced = (
            combined.loc[mask]
            .sort_values(["open_ms", "available_ms"], kind="mergesort")
            .reset_index(drop=True)
        )
        return sliced

    def build_partition(
        self,
        *,
        symbol: str,
        frame: str,
        period: str,
    ) -> PartitionWriteRecord | None:
        """Compute and atomically write one monthly partition with boundary warm-up."""
        norm_sym = normalize_symbol(symbol)
        norm_frame = normalize_frame(frame, dataset="klines")
        p_start, p_end = parse_month_period_bounds_ms(period)

        if self.config.enforce_research_boundary:
            cutoff = research_holdout_start_ms()
            if p_start >= cutoff or p_end > cutoff:
                raise ResearchError(
                    f"Period {period!r} ([{p_start}, {p_end})) violates sealed holdout cutoff ({cutoff})"
                )

        bundle = build_feature_panel(
            self.catalog,
            venue=self.config.venue,
            market_type=self.config.market_type,
            symbol=norm_sym,
            frame=norm_frame,
            start_ms=p_start,
            end_ms=p_end,
            warmup_bars=self.config.warmup_bars,
            funding_warmup_events=self.config.funding_warmup_events,
            prefer_native=self.config.prefer_native,
            allow_derived=self.config.allow_derived,
            source_frame=self.config.source_frame,
            benchmark_symbol=self.config.benchmark_symbol,
            delayed_policy=self.config.delayed_policy,
            on_conflict=self.config.on_conflict,
        )

        panel_df = bundle.panel.data
        if panel_df.empty:
            return None

        feat_res = self.registry.compute(panel_df, on_missing="nan", include_keys=("available_ms",))
        out_df = self._assemble_output_dataframe(
            symbol=norm_sym,
            frame=norm_frame,
            bar_source=bundle.bar_source,
            panel_df=panel_df,
            feat_df=feat_res.data,
            period_start_ms=p_start,
            period_end_ms=p_end,
        )
        if out_df.empty:
            return None

        # Clarify self-benchmark cross-asset skip reason for BTC.
        skipped = dict(feat_res.skipped_features)
        if norm_sym == self.config.benchmark_symbol:
            for spec in self.registry.list(category="cross_asset"):
                skipped[spec.name] = "not_applicable:self_benchmark"

        target_path = self.partition_path(norm_sym, norm_frame, period)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.with_name(f".{target_path.name}.tmp.{os.getpid()}")

        # Build Arrow Table strictly matching fixed schema with deterministic metadata.
        arrays: list[pa.Array] = []
        for arrow_field in self.schema:
            col = out_df[arrow_field.name]
            arrays.append(pa.array(col, type=arrow_field.type, from_pandas=True))
        table = pa.Table.from_arrays(arrays, schema=self.schema)
        try:
            pq.write_table(
                table,
                tmp_path,
                compression="snappy",
                use_dictionary=True,
                write_statistics=True,
            )
            os.replace(tmp_path, target_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

        file_sha = _sha256_file(target_path)
        file_bytes = target_path.stat().st_size
        rel_path = str(target_path.relative_to(self.config.output_root))
        field_stats = _compute_field_stats(out_df, self.registry.names())
        asset_profile = _compute_asset_profile_descriptive(out_df)
        for fname, fstat in field_stats.items():
            if fname not in skipped and int(fstat["valid_count"]) == 0 and len(out_df) > 0:
                skipped[fname] = "all_null_or_unavailable_source_field"

        first_open_ms = self._get_first_open_ms(norm_sym, norm_frame)
        time_grid = compute_time_grid_reconciliation(
            available_ms=out_df["available_ms"].to_numpy(dtype="int64", copy=False),
            period_start_ms=p_start,
            period_end_ms=p_end,
            bar_width_ms=FRAME_MS[norm_frame],
            first_open_ms=first_open_ms,
        )

        return PartitionWriteRecord(
            venue=self.config.venue,
            market_type=self.config.market_type,
            symbol=norm_sym,
            frame=norm_frame,
            period=period,
            bar_source=bundle.bar_source,
            relative_path=rel_path,
            rows=len(out_df),
            warmup_rows_prepended=len(panel_df) - len(out_df),
            warmup_start_ms=bundle.warmup_start_ms,
            period_start_ms=p_start,
            period_end_ms=p_end,
            observed_start_ms=int(out_df["available_ms"].iloc[0]),
            observed_end_ms=int(out_df["available_ms"].iloc[-1]),
            file_bytes=file_bytes,
            sha256=file_sha,
            source_availability=bundle.source_availability,
            auxiliary_bar_sources=bundle.auxiliary_bar_sources,
            skipped_features=skipped,
            field_stats=field_stats,
            asset_profile=asset_profile,
            funding_continuity=(
                bundle.funding_continuity.as_dict() if bundle.funding_continuity is not None else None
            ),
            time_grid=time_grid,
        )

    def build_all(self) -> dict[str, Any]:
        """Materialize all configured (symbol, frame, period) partitions and publish deterministic manifests."""
        if not self.config.periods and not self.config.symbol_periods:
            raise ResearchError("FeatureStoreConfig.periods must contain at least one 'YYYY-MM' period")

        self.config.output_root.mkdir(parents=True, exist_ok=True)

        source_verification: SourceManifestVerification | None = None
        effective_source_sha: str | None = self.config.source_manifest_sha256
        if self.config.source_manifest_path is not None and (
            self.config.verify_source_checksums
            or self.config.source_manifest_sha256 is not None
            or self.config.sealed_manifest_path is not None
        ):
            source_verification = verify_source_manifest_integrity(
                self.config.source_manifest_path,
                expected_manifest_sha256=self.config.source_manifest_sha256,
                sealed_manifest_path=self.config.sealed_manifest_path,
                verify_locator_checksums=self.config.verify_source_checksums,
                enforce_research_boundary=self.config.enforce_research_boundary,
            )
            effective_source_sha = source_verification.manifest_sha256
        elif self.config.source_manifest_path is not None and self.config.source_manifest_path.is_file():
            effective_source_sha, _ = stream_file_sha256(self.config.source_manifest_path)

        staging_enabled = (
            self.config.use_staging
            or self.config.resume
            or not self.config.publish_manifest
            or self.config.heavy_lock_path is not None
        )
        staging_fp = self._staging_fingerprint(effective_source_sha)

        written: list[PartitionWriteRecord] = []
        skipped_partitions: list[dict[str, Any]] = []
        resumed_count = 0
        computed_count = 0
        min_mem_avail_mib: float | None = None
        min_swap_free_mib: float | None = None
        max_rss_mib: float | None = None
        max_psi_some: float | None = None
        max_psi_full: float | None = None
        batches_checked = 0
        lock_info: HeavyLockInfo | None = None

        def _record_snapshot(snap: Any) -> None:
            nonlocal min_mem_avail_mib, min_swap_free_mib, max_rss_mib, max_psi_some, max_psi_full
            min_mem_avail_mib = (
                snap.mem_available_mib
                if min_mem_avail_mib is None
                else min(min_mem_avail_mib, snap.mem_available_mib)
            )
            min_swap_free_mib = (
                snap.swap_free_mib
                if min_swap_free_mib is None
                else min(min_swap_free_mib, snap.swap_free_mib)
            )
            max_rss_mib = (
                snap.process_peak_rss_mib
                if max_rss_mib is None
                else max(max_rss_mib, snap.process_peak_rss_mib)
            )
            if snap.psi_some_avg10 is not None:
                max_psi_some = (
                    snap.psi_some_avg10
                    if max_psi_some is None
                    else max(max_psi_some, snap.psi_some_avg10)
                )
            if snap.psi_full_avg10 is not None:
                max_psi_full = (
                    snap.psi_full_avg10
                    if max_psi_full is None
                    else max(max_psi_full, snap.psi_full_avg10)
                )

        lock_ctx = (
            exclusive_heavy_lock(self.config.heavy_lock_path)
            if self.config.heavy_lock_path is not None
            else nullcontext(None)
        )

        with lock_ctx as acquired_lock:
            lock_info = acquired_lock
            for sym in self.config.symbols:
                sym_allowed_periods = self.config.periods_for_symbol(sym)
                all_union_periods = (
                    self.config.periods if self.config.periods else sym_allowed_periods
                )
                allowed_set = set(sym_allowed_periods)
                for fr in self.config.frames:
                    for period in all_union_periods:
                        if period not in allowed_set:
                            p_s, p_e = parse_month_period_bounds_ms(period)
                            nom_rows = (p_e - p_s) // FRAME_MS[fr]
                            skip_rec: dict[str, Any] = {
                                "symbol": sym,
                                "frame": fr,
                                "period": period,
                                "reason": "prelisting_outside_manifest_span",
                                "nominal_calendar_grid_rows": int(nom_rows),
                                "expected_listed_grid_rows": 0,
                            }
                            skipped_partitions.append(skip_rec)
                            continue

                        if self.config.resume and staging_enabled:
                            staged = self._try_load_staged_partition(
                                symbol=sym,
                                frame=fr,
                                period=period,
                                staging_fingerprint=staging_fp,
                            )
                            if staged is not None:
                                kind, obj = staged
                                if kind == "written":
                                    assert isinstance(obj, PartitionWriteRecord)
                                    written.append(obj)
                                else:
                                    assert isinstance(obj, dict)
                                    skipped_partitions.append(obj)
                                resumed_count += 1
                                continue

                        if self.config.enforce_r5_admission:
                            try:
                                snap = check_r5_resource_admission(self.config.r5_policy)
                                _record_snapshot(snap)
                                batches_checked += 1
                            except ResourceAdmissionError:
                                if staging_enabled:
                                    ckpt_path = (
                                        self.config.output_root
                                        / "_staging"
                                        / "interrupted_checkpoint.json"
                                    )
                                    ckpt_path.parent.mkdir(parents=True, exist_ok=True)
                                    _write_json_atomic(
                                        ckpt_path,
                                        {
                                            "status": "interrupted_r5_admission",
                                            "blocked_at": {
                                                "symbol": sym,
                                                "frame": fr,
                                                "period": period,
                                            },
                                            "completed_written": len(written),
                                            "completed_skipped": len(skipped_partitions),
                                            "resumed_count": resumed_count,
                                            "computed_count": computed_count,
                                            "live_snapshot": sample_resource_snapshot().as_dict(),
                                        },
                                    )
                                raise

                        part_key = PartitionKey(
                            self.config.venue, self.config.market_type, sym, "klines", fr
                        )
                        can_resolve = self.catalog.has(part_key) or (
                            self.config.allow_derived
                            and find_derivation_source_frame(self.catalog, part_key) is not None
                        )
                        if not can_resolve:
                            skip_rec = {
                                "symbol": sym,
                                "frame": fr,
                                "period": period,
                                "reason": "no_native_or_derivable_kline_partition_in_catalog",
                            }
                            skipped_partitions.append(skip_rec)
                            if staging_enabled:
                                self._save_staged_partition(
                                    symbol=sym,
                                    frame=fr,
                                    period=period,
                                    staging_fingerprint=staging_fp,
                                    skip_record=skip_rec,
                                )
                            continue

                        rec = self.build_partition(symbol=sym, frame=fr, period=period)
                        computed_count += 1
                        if rec is None:
                            p_s, p_e = parse_month_period_bounds_ms(period)
                            first_open = self._get_first_open_ms(sym, fr)
                            grid_empty = compute_time_grid_reconciliation(
                                available_ms=np.array([], dtype="int64"),
                                period_start_ms=p_s,
                                period_end_ms=p_e,
                                bar_width_ms=FRAME_MS[fr],
                                first_open_ms=first_open,
                            )
                            reason = (
                                "prelisting_or_incomplete_launch_bucket_in_period"
                                if grid_empty["expected_listed_grid_rows"] == 0
                                else "zero_rows_in_period"
                            )
                            skip_rec = {
                                "symbol": sym,
                                "frame": fr,
                                "period": period,
                                "reason": reason,
                                "time_grid": grid_empty,
                            }
                            skipped_partitions.append(skip_rec)
                            if staging_enabled:
                                self._save_staged_partition(
                                    symbol=sym,
                                    frame=fr,
                                    period=period,
                                    staging_fingerprint=staging_fp,
                                    skip_record=skip_rec,
                                )
                        else:
                            written.append(rec)
                            if staging_enabled:
                                self._save_staged_partition(
                                    symbol=sym,
                                    frame=fr,
                                    period=period,
                                    staging_fingerprint=staging_fp,
                                    record=rec,
                                )

                        if staging_enabled:
                            gc.collect()
                            _record_snapshot(sample_resource_snapshot())

        registry_manifest = export_feature_registry_manifest(self.registry)
        coverage_report = aggregate_coverage_report(written, self.registry)
        readiness = build_readiness_matrix(
            self.catalog,
            self.registry,
            venue=self.config.venue,
            market_type=self.config.market_type,
            symbols=tuple(
                dict.fromkeys((*self.config.symbols, "BTCUSDT", "ETHUSDT", "SOLUSDT", "LINKUSDT", "HYPEUSDT"))
            ),
            frames=self.config.frames,
            benchmark_symbol=self.config.benchmark_symbol,
        )

        content_fingerprint = digest(
            jsonable(
                {
                    "schema_version": FEATURE_STORE_SCHEMA_VERSION,
                    "registry_hash": self.registry.registry_hash,
                    "partitions": [
                        {
                            "relative_path": r.relative_path,
                            "rows": r.rows,
                            "sha256": r.sha256,
                        }
                        for r in sorted(written, key=lambda x: x.relative_path)
                    ],
                }
            )
        )

        asset_spans: dict[str, dict[str, Any]] = {}
        for sym in self.config.symbols:
            sym_recs = [r for r in written if r.symbol == sym]
            sym_skips = [s for s in skipped_partitions if s.get("symbol") == sym]
            asset_spans[sym] = {
                "configured_periods": list(self.config.periods_for_symbol(sym)),
                "materialized_partition_count": len(sym_recs),
                "skipped_partition_count": len(sym_skips),
                "materialized_rows": sum(r.rows for r in sym_recs),
                "observed_start_ms": (
                    min(r.observed_start_ms for r in sym_recs if r.observed_start_ms is not None)
                    if sym_recs
                    else None
                ),
                "observed_end_ms": (
                    max(r.observed_end_ms for r in sym_recs if r.observed_end_ms is not None)
                    if sym_recs
                    else None
                ),
            }

        store_manifest: dict[str, Any] = {
            "schema_version": FEATURE_STORE_SCHEMA_VERSION,
            "registry_version": FEATURE_REGISTRY_VERSION,
            "registry_hash": self.registry.registry_hash,
            "reproducible_content_hash": content_fingerprint,
            "data03_materialization_status": self.config.data03_materialization_status,
            "config": {
                "venue": self.config.venue,
                "market_type": self.config.market_type,
                "symbols": list(self.config.symbols),
                "frames": list(self.config.frames),
                "periods": list(self.config.periods),
                "symbol_periods": (
                    {k: list(v) for k, v in self.config.symbol_periods.items()}
                    if self.config.symbol_periods
                    else None
                ),
                "warmup_bars": self.config.warmup_bars,
                "funding_warmup_events": self.config.funding_warmup_events,
                "prefer_native": self.config.prefer_native,
                "allow_derived": self.config.allow_derived,
                "benchmark_symbol": self.config.benchmark_symbol,
                "delayed_policy": self.config.delayed_policy,
                "on_conflict": self.config.on_conflict,
                "enforce_research_boundary": self.config.enforce_research_boundary,
                "holdout_cutoff_ms": research_holdout_start_ms(),
            },
            "source_manifest_pin": {
                "source_manifest_path": (
                    None
                    if self.config.source_manifest_path is None
                    else str(self.config.source_manifest_path)
                ),
                "source_manifest_sha256": effective_source_sha,
                "sealed_manifest_path": (
                    None
                    if self.config.sealed_manifest_path is None
                    else str(self.config.sealed_manifest_path)
                ),
                "verification": (
                    None if source_verification is None else source_verification.as_dict()
                ),
            },
            "resource_telemetry": {
                "heavy_lock": None if lock_info is None else lock_info.as_dict(),
                "r5_admission_enforced": self.config.enforce_r5_admission,
                "r5_policy": (
                    (self.config.r5_policy or R5ResourcePolicy()).as_dict()
                    if self.config.enforce_r5_admission
                    else None
                ),
                "batches_admitted": batches_checked,
                "partitions_resumed": resumed_count,
                "partitions_computed": computed_count,
                "min_mem_available_mib": (
                    None if min_mem_avail_mib is None else round(min_mem_avail_mib, 2)
                ),
                "min_swap_free_mib": (
                    None if min_swap_free_mib is None else round(min_swap_free_mib, 2)
                ),
                "peak_process_rss_mib": None if max_rss_mib is None else round(max_rss_mib, 2),
                "max_psi_some_avg10": None if max_psi_some is None else round(max_psi_some, 3),
                "max_psi_full_avg10": None if max_psi_full is None else round(max_psi_full, 3),
            },
            "input_catalog_metadata": dict(self.catalog.manifest_metadata),
            "input_catalog_summary": self.catalog.coverage_summary(),
            "asset_spans": asset_spans,
            "schema_columns": [f.name for f in self.schema],
            "partition_count": len(written),
            "total_rows": sum(r.rows for r in written),
            "total_bytes": sum(r.file_bytes for r in written),
            "partitions": [r.as_dict() for r in written],
            "skipped_partitions": skipped_partitions,
            "coverage_summary": coverage_report,
            "readiness_matrix": readiness,
        }

        if self.config.publish_manifest:
            _write_json_atomic(
                self.config.output_root / "feature_registry_manifest.json",
                registry_manifest,
            )
            _write_json_atomic(
                self.config.output_root / "feature_store_manifest.json",
                store_manifest,
            )
        return store_manifest


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        val = float(value)
        return None if not np.isfinite(val) else val
    if isinstance(value, float):
        return None if not np.isfinite(value) else value
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, Path):
        return str(value)
    return value


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    text = json.dumps(_json_safe(payload), indent=2, sort_keys=True, allow_nan=False) + "\n"
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def aggregate_coverage_report(
    records: Sequence[PartitionWriteRecord],
    registry: FeatureRegistry,
) -> dict[str, Any]:
    """Aggregate per-symbol/frame, per-category, and per-field coverage vs observed rows & logical grid."""
    spec_map = {spec.name: spec for spec in registry.list()}
    all_features = list(registry.names())

    by_symbol_frame: dict[str, dict[str, Any]] = {}
    global_field_rows: dict[str, int] = dict.fromkeys(all_features, 0)
    global_field_expected_grid: dict[str, int] = dict.fromkeys(all_features, 0)
    global_field_valid: dict[str, int] = dict.fromkeys(all_features, 0)
    global_nominal_grid = 0
    global_prelisting_grid = 0
    global_expected_listed_grid = 0
    global_observed_on_grid = 0
    global_missing_listed_grid = 0
    global_off_grid = 0

    grouped: dict[tuple[str, str], list[PartitionWriteRecord]] = {}
    for rec in records:
        grouped.setdefault((rec.symbol, rec.frame), []).append(rec)

    for (sym, fr), group in sorted(grouped.items()):
        key = f"{sym}/{fr}"
        total_rows = sum(r.rows for r in group)
        sf_nominal = sum(
            int(r.time_grid["nominal_calendar_grid_rows"])
            if r.time_grid is not None
            else r.rows
            for r in group
        )
        sf_prelisting = sum(
            int(r.time_grid["prelisting_grid_rows"]) if r.time_grid is not None else 0
            for r in group
        )
        sf_expected = sum(
            int(r.time_grid["expected_listed_grid_rows"])
            if r.time_grid is not None
            else r.rows
            for r in group
        )
        sf_on_grid = sum(
            int(r.time_grid["observed_on_grid_rows"]) if r.time_grid is not None else r.rows
            for r in group
        )
        sf_missing = sum(
            int(r.time_grid["missing_listed_grid_rows"]) if r.time_grid is not None else 0
            for r in group
        )
        sf_off_grid = sum(
            int(r.time_grid["off_grid_rows"]) if r.time_grid is not None else 0
            for r in group
        )
        global_nominal_grid += sf_nominal
        global_prelisting_grid += sf_prelisting
        global_expected_listed_grid += sf_expected
        global_observed_on_grid += sf_on_grid
        global_missing_listed_grid += sf_missing
        global_off_grid += sf_off_grid

        sf_field_cov: dict[str, dict[str, Any]] = {}
        cat_rows: dict[str, int] = dict.fromkeys(FEATURE_CATEGORIES, 0)
        cat_expected: dict[str, int] = dict.fromkeys(FEATURE_CATEGORIES, 0)
        cat_valid: dict[str, int] = dict.fromkeys(FEATURE_CATEGORIES, 0)

        for fname in all_features:
            f_rows = sum(int(r.field_stats[fname]["row_count"]) for r in group)
            f_valid = sum(int(r.field_stats[fname]["valid_count"]) for r in group)
            f_null = f_rows - f_valid
            cov = (f_valid / f_rows) if f_rows > 0 else 0.0
            cov_grid = (f_valid / sf_expected) if sf_expected > 0 else 0.0
            global_field_rows[fname] += f_rows
            global_field_expected_grid[fname] += sf_expected
            global_field_valid[fname] += f_valid
            cat = spec_map[fname].category
            cat_rows[cat] += f_rows
            cat_expected[cat] += sf_expected
            cat_valid[cat] += f_valid

            skip_reasons = sorted(
                {r.skipped_features[fname] for r in group if fname in r.skipped_features}
            )
            sf_field_cov[fname] = {
                "category": cat,
                "valid_count": f_valid,
                "null_count": f_null,
                "coverage_rate": round(cov, 6),
                "missingness_rate": round(1.0 - cov if f_rows > 0 else 0.0, 6),
                "coverage_rate_vs_expected_grid": round(cov_grid, 6),
                "missingness_rate_vs_expected_grid": round(
                    1.0 - cov_grid if sf_expected > 0 else 0.0, 6
                ),
                "skip_reasons": skip_reasons,
            }

        cat_summary = {
            cat: {
                "mean_coverage_rate": round(
                    (cat_valid[cat] / cat_rows[cat]) if cat_rows[cat] > 0 else 0.0, 6
                ),
                "mean_missingness_rate": round(
                    (1.0 - cat_valid[cat] / cat_rows[cat]) if cat_rows[cat] > 0 else 0.0, 6
                ),
                "mean_coverage_rate_vs_expected_grid": round(
                    (cat_valid[cat] / cat_expected[cat]) if cat_expected[cat] > 0 else 0.0, 6
                ),
            }
            for cat in FEATURE_CATEGORIES
        }

        by_symbol_frame[key] = {
            "symbol": sym,
            "frame": fr,
            "periods": sorted(r.period for r in group),
            "bar_sources": sorted({r.bar_source for r in group}),
            "total_rows": total_rows,
            "time_grid": {
                "nominal_calendar_grid_rows": sf_nominal,
                "prelisting_grid_rows": sf_prelisting,
                "expected_listed_grid_rows": sf_expected,
                "observed_on_grid_rows": sf_on_grid,
                "missing_listed_grid_rows": sf_missing,
                "off_grid_rows": sf_off_grid,
                "time_grid_coverage_rate": round(
                    (sf_on_grid / sf_expected) if sf_expected > 0 else 0.0, 6
                ),
            },
            "category_coverage": cat_summary,
            "field_coverage": sf_field_cov,
            "asset_profiles_by_period": {r.period: dict(r.asset_profile) for r in group},
        }

    by_category_global: dict[str, dict[str, Any]] = {}
    for cat in FEATURE_CATEGORIES:
        cat_feats = [f for f in all_features if spec_map[f].category == cat]
        tot_r = sum(global_field_rows[f] for f in cat_feats)
        tot_g = sum(global_field_expected_grid[f] for f in cat_feats)
        tot_v = sum(global_field_valid[f] for f in cat_feats)
        cov = (tot_v / tot_r) if tot_r > 0 else 0.0
        cov_g = (tot_v / tot_g) if tot_g > 0 else 0.0
        by_category_global[cat] = {
            "feature_count": len(cat_feats),
            "mean_coverage_rate": round(cov, 6),
            "mean_missingness_rate": round(1.0 - cov if tot_r > 0 else 0.0, 6),
            "mean_coverage_rate_vs_expected_grid": round(cov_g, 6),
            "mean_missingness_rate_vs_expected_grid": round(1.0 - cov_g if tot_g > 0 else 0.0, 6),
        }

    by_field_global: dict[str, dict[str, Any]] = {}
    for fname in all_features:
        tot_r = global_field_rows[fname]
        tot_g = global_field_expected_grid[fname]
        tot_v = global_field_valid[fname]
        cov = (tot_v / tot_r) if tot_r > 0 else 0.0
        cov_g = (tot_v / tot_g) if tot_g > 0 else 0.0
        by_field_global[fname] = {
            "category": spec_map[fname].category,
            "unit": spec_map[fname].unit,
            "required_sources": list(spec_map[fname].required_sources),
            "total_rows": tot_r,
            "expected_listed_grid_rows": tot_g,
            "valid_count": tot_v,
            "null_count": tot_r - tot_v,
            "coverage_rate": round(cov, 6),
            "missingness_rate": round(1.0 - cov if tot_r > 0 else 0.0, 6),
            "coverage_rate_vs_expected_grid": round(cov_g, 6),
            "missingness_rate_vs_expected_grid": round(1.0 - cov_g if tot_g > 0 else 0.0, 6),
        }

    return {
        "time_grid_global": {
            "nominal_calendar_grid_rows": global_nominal_grid,
            "prelisting_grid_rows": global_prelisting_grid,
            "expected_listed_grid_rows": global_expected_listed_grid,
            "observed_on_grid_rows": global_observed_on_grid,
            "missing_listed_grid_rows": global_missing_listed_grid,
            "off_grid_rows": global_off_grid,
            "time_grid_coverage_rate": round(
                (global_observed_on_grid / global_expected_listed_grid)
                if global_expected_listed_grid > 0
                else 0.0,
                6,
            ),
        },
        "by_symbol_frame": by_symbol_frame,
        "by_category": by_category_global,
        "by_field": by_field_global,
    }
