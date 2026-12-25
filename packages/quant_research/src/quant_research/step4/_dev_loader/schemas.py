"""Canonical physical dataset schema bindings and strict PyArrow/DataFrame verifiers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa

from .scope import DEV_CUTOFF_MS, HoldoutBoundaryError, SchemaBindingError


@dataclass(frozen=True, slots=True)
class SchemaFieldSpec:
    """Logical-to-physical field binding specification (zero alias guessing)."""

    logical_name: str
    physical_col: str
    arrow_type: str
    unit: str
    nullable: bool = False
    ignored_for_valuation: bool = False
    notes: str = ""


@dataclass(frozen=True, slots=True)
class DatasetSchemaBinding:
    """Immutable physical schema contract for one canonical dataset."""

    dataset_key: str
    dataset: str
    market_type: str
    frame: str
    ts_col: str
    avail_col: str
    avail_semantics: str
    signal_release_verified: bool
    fields: tuple[SchemaFieldSpec, ...]

    def required_columns(self) -> tuple[str, ...]:
        return tuple(f.physical_col for f in self.fields)

    def field_by_logical(self, logical_name: str) -> SchemaFieldSpec:
        for f in self.fields:
            if f.logical_name == logical_name:
                return f
        raise SchemaBindingError(
            f"Logical field '{logical_name}' not bound in schema '{self.dataset_key}'"
        )

    def binding_digest(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _kline_fields() -> tuple[SchemaFieldSpec, ...]:
    return (
        SchemaFieldSpec("bar_start_ms", "open_ms", "int64", "epoch_ms_utc"),
        SchemaFieldSpec("bar_end_ms", "close_ms", "int64", "epoch_ms_utc"),
        SchemaFieldSpec("available_ms", "available_ms", "int64", "epoch_ms_utc"),
        SchemaFieldSpec("open", "open", "double", "quote_usdt_per_base"),
        SchemaFieldSpec("high", "high", "double", "quote_usdt_per_base"),
        SchemaFieldSpec("low", "low", "double", "quote_usdt_per_base"),
        SchemaFieldSpec("close", "close", "double", "quote_usdt_per_base"),
        SchemaFieldSpec("base_volume", "volume", "double", "base_units"),
        SchemaFieldSpec("quote_volume", "quote_volume", "double", "usdt"),
        SchemaFieldSpec("trade_count", "trade_count", "int64", "count"),
        SchemaFieldSpec("taker_buy_base_volume", "taker_buy_volume", "double", "base_units"),
        SchemaFieldSpec("taker_buy_quote_volume", "taker_buy_quote_volume", "double", "usdt"),
        SchemaFieldSpec("taker_sell_base_volume", "taker_sell_volume", "double", "base_units"),
        SchemaFieldSpec("taker_sell_quote_volume", "taker_sell_quote_volume", "double", "usdt"),
    )


def _price_only_kline_fields(unit: str) -> tuple[SchemaFieldSpec, ...]:
    return (
        SchemaFieldSpec("bar_start_ms", "open_ms", "int64", "epoch_ms_utc"),
        SchemaFieldSpec("bar_end_ms", "close_ms", "int64", "epoch_ms_utc"),
        SchemaFieldSpec("available_ms", "available_ms", "int64", "epoch_ms_utc"),
        SchemaFieldSpec("open", "open", "double", unit),
        SchemaFieldSpec("high", "high", "double", unit),
        SchemaFieldSpec("low", "low", "double", unit),
        SchemaFieldSpec("close", "close", "double", unit),
    )


CANONICAL_SCHEMA_BINDINGS: Mapping[str, DatasetSchemaBinding] = MappingProxyType(
    {
        "perp_klines_5m": DatasetSchemaBinding(
            dataset_key="perp_klines_5m",
            dataset="klines",
            market_type="perp",
            frame="5m",
            ts_col="open_ms",
            avail_col="available_ms",
            avail_semantics="bar_close_ms_explicit_column",
            signal_release_verified=True,
            fields=_kline_fields(),
        ),
        "spot_klines_5m": DatasetSchemaBinding(
            dataset_key="spot_klines_5m",
            dataset="klines",
            market_type="spot",
            frame="5m",
            ts_col="open_ms",
            avail_col="available_ms",
            avail_semantics="bar_close_ms_plus_observed_delay",
            signal_release_verified=True,
            fields=_kline_fields(),
        ),
        "perp_mark_klines_5m": DatasetSchemaBinding(
            dataset_key="perp_mark_klines_5m",
            dataset="mark_klines",
            market_type="perp",
            frame="5m",
            ts_col="open_ms",
            avail_col="available_ms",
            avail_semantics="bar_close_ms_explicit_column",
            signal_release_verified=True,
            fields=_price_only_kline_fields("quote_usdt_per_base"),
        ),
        "perp_index_klines_5m": DatasetSchemaBinding(
            dataset_key="perp_index_klines_5m",
            dataset="index_klines",
            market_type="perp",
            frame="5m",
            ts_col="open_ms",
            avail_col="available_ms",
            avail_semantics="bar_close_ms_explicit_column",
            signal_release_verified=True,
            fields=_price_only_kline_fields("quote_usdt_per_base"),
        ),
        "perp_premium_klines_5m": DatasetSchemaBinding(
            dataset_key="perp_premium_klines_5m",
            dataset="premium_klines",
            market_type="perp",
            frame="5m",
            ts_col="open_ms",
            avail_col="available_ms",
            avail_semantics="bar_close_ms_explicit_column",
            signal_release_verified=True,
            fields=_price_only_kline_fields("signed_premium_fraction"),
        ),
        "perp_oi_metrics_5m": DatasetSchemaBinding(
            dataset_key="perp_oi_metrics_5m",
            dataset="oi_metrics",
            market_type="perp",
            frame="5m",
            ts_col="create_time_ms",
            avail_col="available_ms",
            avail_semantics="conservative_create_time_plus_300000ms_assumption",
            signal_release_verified=False,
            fields=(
                SchemaFieldSpec("event_ms", "create_time_ms", "int64", "epoch_ms_utc"),
                SchemaFieldSpec("available_ms", "available_ms", "int64", "epoch_ms_utc"),
                SchemaFieldSpec("sum_open_interest", "sum_open_interest", "double", "base_units"),
                SchemaFieldSpec(
                    "sum_open_interest_value", "sum_open_interest_value", "double", "usdt"
                ),
                SchemaFieldSpec(
                    "count_toptrader_ls_ratio",
                    "count_toptrader_long_short_ratio",
                    "double",
                    "ratio",
                    nullable=True,
                    notes="High null fraction in 2022 archive",
                ),
                SchemaFieldSpec(
                    "sum_toptrader_ls_ratio",
                    "sum_toptrader_long_short_ratio",
                    "double",
                    "ratio",
                    nullable=True,
                    notes="High null fraction in 2022 archive",
                ),
                SchemaFieldSpec(
                    "count_ls_ratio",
                    "count_long_short_ratio",
                    "double",
                    "ratio",
                    nullable=True,
                ),
                SchemaFieldSpec(
                    "sum_taker_ls_vol_ratio",
                    "sum_taker_long_short_vol_ratio",
                    "double",
                    "ratio",
                    nullable=True,
                ),
            ),
        ),
        "perp_funding_settlement": DatasetSchemaBinding(
            dataset_key="perp_funding_settlement",
            dataset="funding",
            market_type="perp",
            frame="settlement",
            ts_col="funding_time_ms",
            avail_col="available_ms",
            avail_semantics="unverified_publication_time_equals_settlement_epoch",
            signal_release_verified=False,
            fields=(
                SchemaFieldSpec(
                    "raw_event_ms", "funding_time_ms", "int64", "epoch_ms_utc"
                ),
                SchemaFieldSpec(
                    "publication_available_ms",
                    "available_ms",
                    "int64",
                    "epoch_ms_utc",
                    notes="Equals funding_time_ms in archive; unverified for policy feature release",
                ),
                SchemaFieldSpec(
                    "signed_fraction_per_settlement",
                    "funding_rate",
                    "double",
                    "signed_fraction_per_event",
                ),
                SchemaFieldSpec(
                    "cadence_hours",
                    "interval_hours",
                    "int64",
                    "hours",
                    notes="Verified 8h across 23 symbols; SOLUSDT 2h/4h/8h in Nov 2022",
                ),
                SchemaFieldSpec(
                    "archived_mark_price",
                    "mark_price",
                    "double",
                    "quote_usdt_per_base",
                    nullable=True,
                    ignored_for_valuation=True,
                    notes="100.0% null across all 110,693 DEV_24 rows; MUST use mark_klines ASOF_MARK_PROXY",
                ),
            ),
        ),
    }
)


def canonical_schema_registry_digest() -> str:
    """Deterministic SHA-256 digest of all canonical dataset schema bindings."""
    payload = {k: asdict(v) for k, v in sorted(CANONICAL_SCHEMA_BINDINGS.items())}
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _lookup_schema_binding(
    market_type: str, dataset: str, frame: str
) -> DatasetSchemaBinding | None:
    for binding in CANONICAL_SCHEMA_BINDINGS.values():
        if (
            binding.market_type == market_type
            and binding.dataset == dataset
            and binding.frame == frame
        ):
            return binding
    return None


def _arrow_type_compatible(actual_type: str, expected_type: str) -> bool:
    if actual_type == expected_type:
        return True
    if expected_type == "double" and actual_type in ("double", "float", "float64", "float32"):
        return True
    return expected_type == "int64" and actual_type in ("int64", "int32")


def _pandas_dtype_compatible(dtype: Any, expected_type: str) -> bool:
    if expected_type == "int64":
        return bool(pd.api.types.is_integer_dtype(dtype))
    if expected_type == "double":
        return bool(pd.api.types.is_float_dtype(dtype) or pd.api.types.is_integer_dtype(dtype))
    return True


def verify_parquet_schema(
    schema: pa.Schema,
    binding: DatasetSchemaBinding,
) -> dict[str, Any]:
    """Verify a PyArrow parquet schema strictly against a DatasetSchemaBinding (no aliases)."""
    actual_fields = {f.name: str(f.type) for f in schema}
    missing = [f.physical_col for f in binding.fields if f.physical_col not in actual_fields]
    if missing:
        raise SchemaBindingError(
            f"Schema '{binding.dataset_key}' missing required physical columns: {missing}"
        )
    type_mismatches: list[str] = []
    for spec in binding.fields:
        actual = actual_fields[spec.physical_col]
        if not _arrow_type_compatible(actual, spec.arrow_type):
            type_mismatches.append(f"{spec.physical_col}: got {actual}, expected {spec.arrow_type}")
    if type_mismatches:
        raise SchemaBindingError(
            f"Schema '{binding.dataset_key}' type mismatch: {'; '.join(type_mismatches)}"
        )
    return {
        "dataset_key": binding.dataset_key,
        "binding_digest": binding.binding_digest(),
        "verified_columns": [f.physical_col for f in binding.fields],
        "signal_release_verified": binding.signal_release_verified,
    }


def verify_dataframe_schema(
    df: pd.DataFrame,
    binding: DatasetSchemaBinding,
    *,
    strict_types: bool = True,
    check_wall: bool = True,
    require_all_bound_cols: bool = True,
) -> dict[str, Any]:
    """Verify a DataFrame strictly against its bound physical columns, types, nulls, and wall."""
    cols = set(df.columns)
    checked_fields = (
        binding.fields
        if require_all_bound_cols
        else tuple(f for f in binding.fields if f.physical_col in cols)
    )
    if require_all_bound_cols:
        missing = [
            f.physical_col
            for f in binding.fields
            if f.physical_col not in cols and not f.ignored_for_valuation
        ]
        if missing:
            raise SchemaBindingError(
                f"DataFrame for '{binding.dataset_key}' missing required bound columns: {missing}"
            )

    null_counts: dict[str, int] = {}
    for spec in checked_fields:
        if spec.physical_col not in cols:
            continue
        ser = df[spec.physical_col]
        if (
            strict_types
            and len(df) > 0
            and not spec.ignored_for_valuation
            and not (spec.nullable and ser.isna().all())
            and not _pandas_dtype_compatible(ser.dtype, spec.arrow_type)
        ):
            raise SchemaBindingError(
                f"Column '{spec.physical_col}' in '{binding.dataset_key}' has incompatible "
                f"dtype {ser.dtype}, expected {spec.arrow_type}"
            )
        nc = int(ser.isna().sum())
        null_counts[spec.physical_col] = nc
        if not spec.nullable and nc > 0:
            raise SchemaBindingError(
                f"Non-nullable column '{spec.physical_col}' in '{binding.dataset_key}' has {nc} nulls"
            )
        if spec.arrow_type == "double" and not spec.ignored_for_valuation and len(df) > 0:
            vals = pd.to_numeric(ser.dropna(), errors="coerce").to_numpy(dtype="float64")
            if len(vals) > 0 and not np.all(np.isfinite(vals)):
                raise SchemaBindingError(
                    f"Column '{spec.physical_col}' in '{binding.dataset_key}' contains non-finite values"
                )

    if check_wall and len(df) > 0:
        if binding.ts_col in cols:
            max_ts = int(pd.to_numeric(df[binding.ts_col], errors="raise").max())
            if max_ts >= DEV_CUTOFF_MS:
                raise HoldoutBoundaryError(
                    f"DataFrame '{binding.dataset_key}' contains {binding.ts_col}={max_ts} >= W={DEV_CUTOFF_MS}"
                )
        if binding.avail_col in cols:
            max_av = int(pd.to_numeric(df[binding.avail_col], errors="raise").max())
            if max_av >= DEV_CUTOFF_MS:
                raise HoldoutBoundaryError(
                    f"DataFrame '{binding.dataset_key}' contains {binding.avail_col}={max_av} >= W={DEV_CUTOFF_MS}"
                )

    return {
        "dataset_key": binding.dataset_key,
        "binding_digest": binding.binding_digest(),
        "rows": len(df),
        "null_counts": null_counts,
        "signal_release_verified": binding.signal_release_verified,
    }
