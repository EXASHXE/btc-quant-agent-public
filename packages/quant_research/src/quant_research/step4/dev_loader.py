"""Thin read-only DEV loader gated by a trusted DEV-only file manifest.

Causal & Security Contract (V2):
- Zero filesystem I/O (no stat, lstat, list, iterdir, resolve, open, footer, mmap, or cache read)
  on any forbidden, unknown, unlisted, root-escaping, mixed-wall, unbounded, HYPE/non-DEV_24,
  tier-mismatched, or scope-mismatched path.
- Strict wall exclusion at W = 2026-05-01T00:00:00Z (1777593600000 ms): source, event,
  availability, and decision times MUST be strictly < W for admitted observations.
  A pre-wall 2026-04-30T23:55:00Z bar first available at W is NEVER admitted.
- Every downstream research join MUST enforce as-of alignment: feature.available_ms <= decision_ms.
- OI +5m (create_time_ms + 300_000) is a conservative availability assumption, NOT verified
  exchange publication latency.
- Funding archive available_ms == funding_time_ms without verified venue publication timestamp:
  signal_release_verified=False disables funding as a policy feature unless explicitly verified,
  independent of economic settlement accounting.
- Both load_dev_parquet() and load_dev_dataset() route through one pre-open manifest gate
  (_authorize_dev_file) and ALWAYS retain the available_ms column even under column projection.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

WARMUP_START_MS: int = 1638316800000       # 2021-12-01T00:00:00Z
DISCOVERY_START_MS: int = 1640995200000    # 2022-01-01T00:00:00Z
DISCOVERY_END_MS: int = 1735689600000      # 2025-01-01T00:00:00Z
SELECTION_END_MS: int = 1767225600000      # 2026-01-01T00:00:00Z
AUDIT_Q1_END_MS: int = 1775001600000       # 2026-04-01T00:00:00Z
DEV_CUTOFF_MS: int = 1777593600000         # 2026-05-01T00:00:00Z (hard sealed wall W)

MAX_DEV_PERIOD = "2026-04"
BLOCKED_PATH_MARKERS = (
    "s3_holdout",
    "prospective",
    "forward",
    "holdout_staging",
    "2026q2",
    "expansion",
)
_DEV_24_SYMBOLS: tuple[str, ...] = (
    "AAVEUSDT", "ADAUSDT", "APTUSDT", "ARBUSDT", "ATOMUSDT", "AVAXUSDT",
    "BCHUSDT", "BNBUSDT", "BTCUSDT", "DOGEUSDT", "DOTUSDT", "ETCUSDT",
    "ETHUSDT", "FILUSDT", "FTMUSDT", "LINKUSDT", "LTCUSDT", "MATICUSDT",
    "NEARUSDT", "OPUSDT", "SOLUSDT", "SUIUSDT", "UNIUSDT", "XRPUSDT",
)
_DEV_24_SYMBOLS_SET: frozenset[str] = frozenset(_DEV_24_SYMBOLS)
EXCLUDED_SYMBOLS: frozenset[str] = frozenset({"HYPEUSDT"})

TIMESTAMP_COL_BY_DATASET = {
    "klines": "open_ms",
    "mark_klines": "open_ms",
    "index_klines": "open_ms",
    "premium_klines": "open_ms",
    "oi_metrics": "create_time_ms",
    "funding": "funding_time_ms",
    "features": "open_ms",
    "cross_asset_1h": "open_time_ms",
}
FRAME_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}
CONSUMED_DEV_TIER_BOUNDS: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        "warmup": (WARMUP_START_MS, DISCOVERY_START_MS),
        "discovery": (DISCOVERY_START_MS, DISCOVERY_END_MS),
        "selection": (DISCOVERY_END_MS, SELECTION_END_MS),
        "internal_audit": (SELECTION_END_MS, DEV_CUTOFF_MS),
    }
)
_PERIOD_RE = re.compile(r"period=(\d{4}-\d{2})")
_MANIFEST_CACHE: dict[tuple[str, int, int], dict[str, dict[str, Any]]] = {}
Tier = Literal["discovery", "selection", "internal_audit"]
ScopeTier = Literal["warmup", "discovery", "selection", "internal_audit"]


class HoldoutBoundaryError(PermissionError):
    """Raised when a path or manifest entry crosses the sealed holdout wall or lacks trust."""


class TierAccessError(PermissionError):
    """Raised when a caller requests a tier or spans past its boundary without authorization."""


class ScopeAuthorizationError(HoldoutBoundaryError):
    """Raised when a symbol, time range, or partition violates an explicit ConsumedDevScope."""


class CacheAuthorizationError(HoldoutBoundaryError):
    """Raised when a cache read/write fails pre-open scope, key, path, or digest checks."""


class SchemaBindingError(ValueError):
    """Raised when a source frame or parquet schema fails its bound physical field contract."""


def _period_key(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.UTC).strftime("%Y-%m")


def _lexical_normpath(path: Path | str) -> str:
    """Normalize path purely lexically with ZERO filesystem syscalls for absolute paths."""
    raw = str(path)
    if os.path.isabs(raw):
        return os.path.normpath(raw)
    return os.path.normpath(os.path.abspath(raw))


def _check_lexical(text: str) -> None:
    if "\x00" in text:
        raise HoldoutBoundaryError(f"Null byte in path: {text!r}")
    parts = Path(text).parts
    if ".." in parts:
        raise HoldoutBoundaryError(f"Root-escaping '..' segment rejected lexically: {text}")
    lower = text.lower()
    for marker in BLOCKED_PATH_MARKERS:
        if marker in lower:
            raise HoldoutBoundaryError(f"Blocked path marker '{marker}' in {text}")
    for match in _PERIOD_RE.finditer(text):
        if match.group(1) >= "2026-05":
            raise HoldoutBoundaryError(f"Blocked post-cutoff '{match.group(0)}' in {text}")


def assert_safe_dev_path(path: Path | str) -> Path:
    """Reject blocked or escaping paths purely lexically (ZERO filesystem I/O)."""
    raw_text = str(path)
    _check_lexical(raw_text)
    norm_text = _lexical_normpath(raw_text)
    _check_lexical(norm_text)
    return Path(norm_text)


def _assert_symbol_dev_24(symbol: str) -> str:
    sym = str(symbol)
    if sym in EXCLUDED_SYMBOLS:
        raise ScopeAuthorizationError(f"Symbol '{sym}' is explicitly excluded from DEV_24_SYMBOLS")
    if sym not in _DEV_24_SYMBOLS_SET:
        raise ScopeAuthorizationError(f"Symbol '{sym}' is not in authorized DEV_24_SYMBOLS")
    return sym


DATA_ROOT = assert_safe_dev_path(
    os.environ.get("QUANT_DATA_ROOT", "/root/workspace/quant/data/active")
)
CANONICAL_NORMALIZED_ROOT = DATA_ROOT / "hybrid_ml/v1/normalized/venue=binance"
CANONICAL_REPAIRS_ROOT = DATA_ROOT / "hybrid_ml/v1/r2_repairs/venue=binance"
CANONICAL_FEATURE_V2_ROOT = (
    DATA_ROOT / "hybrid_ml_features/v2/partitions/venue=binance/market_type=perp"
)
CANONICAL_CROSS_ASSET_1H_ROOT = DATA_ROOT / "Quant-agent-data/research/cross_asset_1h"
ALLOWED_DEV_ROOTS = (
    CANONICAL_NORMALIZED_ROOT,
    CANONICAL_REPAIRS_ROOT,
    CANONICAL_FEATURE_V2_ROOT,
    CANONICAL_CROSS_ASSET_1H_ROOT,
)
DEFAULT_MANIFEST_PATH = Path(
    os.environ.get(
        "QUANT_DEV_MANIFEST",
        "/root/workspace/quant/evidence/PKG-STEP4-P0-PREP-20261221/dev_file_manifest.json",
    )
)


@dataclass(frozen=True, slots=True)
class ConsumedDevScope:
    """Explicit offline consumed-DEV authorization scope passed via code/config (no grant JSON)."""

    start_ms: int
    end_ms: int
    tiers: tuple[ScopeTier, ...]
    symbols: tuple[str, ...] = _DEV_24_SYMBOLS
    strict_partition_avail_lt_wall: bool = True
    purpose: str = "offline_engineering"

    def __post_init__(self) -> None:
        if int(self.start_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Scope start_ms={self.start_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )
        if int(self.end_ms) > DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Scope end_ms={self.end_ms} > DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )
        if int(self.start_ms) >= int(self.end_ms):
            raise ValueError(f"Empty scope [{self.start_ms}, {self.end_ms})")
        if not self.tiers:
            raise TierAccessError("Scope must specify at least one consumed-DEV tier")
        valid_tiers: list[ScopeTier] = []
        for t in self.tiers:
            if t not in CONSUMED_DEV_TIER_BOUNDS:
                raise TierAccessError(f"Unknown or unauthorized tier in scope: {t!r}")
            valid_tiers.append(t)
        if not self.symbols:
            raise ScopeAuthorizationError("Scope must specify at least one symbol")
        validated_syms = tuple(sorted({_assert_symbol_dev_24(s) for s in self.symbols}))
        object.__setattr__(self, "symbols", validated_syms)
        object.__setattr__(self, "tiers", tuple(dict.fromkeys(valid_tiers)))

        # Validate [start_ms, end_ms) lies within the union of authorized tier bounds.
        max_tier_ceil = max(CONSUMED_DEV_TIER_BOUNDS[t][1] for t in self.tiers)
        min_tier_floor = min(CONSUMED_DEV_TIER_BOUNDS[t][0] for t in self.tiers)
        if int(self.end_ms) > max_tier_ceil:
            raise TierAccessError(
                f"Scope end_ms={self.end_ms} exceeds authorized tier ceiling {max_tier_ceil}"
            )
        if int(self.start_ms) < min_tier_floor:
            raise TierAccessError(
                f"Scope start_ms={self.start_ms} precedes authorized tier floor {min_tier_floor}"
            )

    @classmethod
    def default_full_consumed_dev(
        cls,
        *,
        symbols: Sequence[str] = _DEV_24_SYMBOLS,
        strict_partition_avail_lt_wall: bool = True,
        purpose: str = "offline_engineering",
    ) -> ConsumedDevScope:
        """Full Owner-authorized consumed-DEV [2021-12-01, 2026-05-01) UTC across all 4 tiers."""
        return cls(
            start_ms=WARMUP_START_MS,
            end_ms=DEV_CUTOFF_MS,
            tiers=("warmup", "discovery", "selection", "internal_audit"),
            symbols=tuple(symbols),
            strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
            purpose=purpose,
        )

    def max_authorized_tier_ceiling(self) -> int:
        return min(int(self.end_ms), max(CONSUMED_DEV_TIER_BOUNDS[t][1] for t in self.tiers))

    def allows_timestamp_interval(self, min_ts_ms: int, max_ts_ms: int) -> bool:
        """Return True iff every timestamp in [min_ts_ms, max_ts_ms] falls inside authorized tiers."""
        if max_ts_ms >= DEV_CUTOFF_MS or min_ts_ms >= DEV_CUTOFF_MS:
            return False
        # Merge contiguous authorized tier windows and check containment.
        intervals = sorted(CONSUMED_DEV_TIER_BOUNDS[t] for t in self.tiers)
        merged: list[tuple[int, int]] = []
        for lo, hi in intervals:
            if not merged or lo > merged[-1][1]:
                merged.append((lo, hi))
            else:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        return any(lo <= min_ts_ms and max_ts_ms < hi for lo, hi in merged)

    def assert_symbol_allowed(self, symbol: str) -> str:
        sym = _assert_symbol_dev_24(symbol)
        if sym not in self.symbols:
            raise ScopeAuthorizationError(
                f"Symbol '{sym}' is outside configured scope symbols"
            )
        return sym

    def assert_observation_admissible(self, event_ms: int, available_ms: int) -> None:
        if int(event_ms) >= DEV_CUTOFF_MS or int(available_ms) >= DEV_CUTOFF_MS:
            raise HoldoutBoundaryError(
                f"Observation violates strict < W wall: event_ms={event_ms}, "
                f"available_ms={available_ms}, W={DEV_CUTOFF_MS}"
            )
        if int(event_ms) < int(self.start_ms) or int(event_ms) >= int(self.end_ms):
            raise ScopeAuthorizationError(
                f"Observation event_ms={event_ms} outside scope [{self.start_ms}, {self.end_ms})"
            )

    def scope_digest(self) -> str:
        payload = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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


def _avail_offset_ms(dataset: str | None, frame: str) -> int:
    # Conservative assumption: OI +5m (300_000 ms) is NOT verified exchange publication latency.
    if dataset == "funding":
        return 0
    if dataset == "oi_metrics":
        return 300_000
    if dataset == "cross_asset_1h":
        return FRAME_MS["1h"]
    if frame not in FRAME_MS:
        raise ValueError(f"Unknown frame '{frame}' for dataset='{dataset}'")
    return FRAME_MS[frame]


def _classify_tier(min_ts_ms: int, max_ts_ms: int, max_available_ms: int) -> str:
    if max_ts_ms >= DEV_CUTOFF_MS or max_available_ms >= DEV_CUTOFF_MS:
        return "blocked_holdout"
    if max_ts_ms < DISCOVERY_END_MS and max_available_ms <= DISCOVERY_END_MS:
        return "discovery"
    if (
        min_ts_ms >= DISCOVERY_END_MS
        and max_ts_ms < SELECTION_END_MS
        and max_available_ms <= SELECTION_END_MS
    ):
        return "selection"
    if (
        min_ts_ms >= SELECTION_END_MS
        and max_ts_ms < DEV_CUTOFF_MS
        and max_available_ms < DEV_CUTOFF_MS
    ):
        return "internal_audit"
    return "multi_tier"


def _check_decision_ms(decision_ms: int | None) -> None:
    if decision_ms is not None and int(decision_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"decision_ms={decision_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS} (strict < W required)"
        )


def resolve_tier_bounds(
    tier: Tier,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
) -> tuple[int, int]:
    """Validate tier authorization and return effective [start_ms, end_ms) bounds."""
    if end_ms is not None and int(end_ms) > DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(f"end_ms={end_ms} > DEV_CUTOFF_MS={DEV_CUTOFF_MS}")
    if start_ms is not None and int(start_ms) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(f"start_ms={start_ms} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}")
    if tier == "discovery":
        floor, ceil = 0, DISCOVERY_END_MS
    elif tier == "selection":
        if not allow_selection:
            raise TierAccessError("tier='selection' requires allow_selection=True")
        floor, ceil = DISCOVERY_END_MS, SELECTION_END_MS
    elif tier == "internal_audit":
        if not allow_frozen_internal_audit:
            raise TierAccessError(
                "tier='internal_audit' requires allow_frozen_internal_audit=True"
            )
        floor, ceil = SELECTION_END_MS, DEV_CUTOFF_MS
    else:
        raise ValueError(f"Unknown tier: {tier!r}")
    eff_start = floor if start_ms is None else max(int(start_ms), floor)
    if end_ms is not None and int(end_ms) > ceil:
        raise TierAccessError(f"end_ms={end_ms} > tier='{tier}' ceiling={ceil}")
    eff_end = ceil if end_ms is None else int(end_ms)
    if eff_start >= eff_end:
        raise ValueError(f"Empty range [{eff_start}, {eff_end}) for tier='{tier}'")
    return eff_start, eff_end


def _manifest_path(manifest_path: Path | str | None) -> Path:
    if manifest_path is not None:
        return Path(_lexical_normpath(manifest_path))
    return Path(_lexical_normpath(os.environ.get("QUANT_DEV_MANIFEST", str(DEFAULT_MANIFEST_PATH))))


def get_manifest_digest(manifest_path: Path | str | None = None) -> str:
    """Return SHA-256 hex digest of the trusted DEV file manifest."""
    path = _manifest_path(manifest_path)
    if not path.is_file():
        raise HoldoutBoundaryError(f"Trusted DEV manifest missing: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_dev_manifest(manifest_path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Load and cache the trusted DEV-only file manifest keyed by canonical absolute path."""
    path = _manifest_path(manifest_path)
    if not path.is_file():
        raise HoldoutBoundaryError(f"Trusted DEV manifest missing: {path}")
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key in _MANIFEST_CACHE:
        return _MANIFEST_CACHE[key]
    data = json.loads(path.read_text(encoding="utf-8"))
    files = data.get("files")
    if not isinstance(files, dict):
        raise HoldoutBoundaryError(f"Invalid DEV manifest format: {path}")
    _MANIFEST_CACHE[key] = files
    return files


def _is_under_canonical_roots(norm_path: str) -> bool:
    for root in ALLOWED_DEV_ROOTS:
        root_str = str(root)
        try:
            if os.path.commonpath([norm_path, root_str]) == root_str:
                return True
        except ValueError:
            continue
    return False


def _validate_manifest_entry_pre_open(
    resolved_key: str,
    entry: dict[str, Any] | None,
    *,
    is_default_manifest: bool,
    enforce_dev_24: bool,
    strict_partition_avail_lt_wall: bool,
    expected_sha256: str | None = None,
) -> tuple[int, int, int]:
    """Validate trusted manifest metadata BEFORE any target filesystem I/O."""
    if entry is None:
        raise HoldoutBoundaryError(f"File not in trusted DEV manifest: {resolved_key}")
    if is_default_manifest and not _is_under_canonical_roots(resolved_key):
        raise HoldoutBoundaryError(
            f"Path escapes canonical ALLOWED_DEV_ROOTS: {resolved_key}"
        )
    if entry.get("status") != "authorized":
        raise HoldoutBoundaryError(
            f"Manifest rejected file {resolved_key}: status={entry.get('status')}"
        )

    for req_key in ("min_ts_ms", "max_ts_ms", "max_available_ms", "size_bytes", "symbol", "dataset"):
        if req_key not in entry or entry[req_key] is None:
            raise HoldoutBoundaryError(
                f"Unbounded or malformed manifest entry (missing '{req_key}'): {resolved_key}"
            )

    sym = str(entry["symbol"])
    if enforce_dev_24:
        _assert_symbol_dev_24(sym)

    min_ts = int(entry["min_ts_ms"])
    max_ts = int(entry["max_ts_ms"])
    max_av = int(entry["max_available_ms"])
    if min_ts > max_ts:
        raise HoldoutBoundaryError(
            f"Malformed manifest bounds min_ts_ms={min_ts} > max_ts_ms={max_ts}: {resolved_key}"
        )
    # Mandatory pre-open denial of ANY partition whose max source OR availability reaches >= W,
    # regardless of optional flags (zero target I/O before realpath/stat/open/footer/mmap).
    _ = strict_partition_avail_lt_wall
    if min_ts >= DEV_CUTOFF_MS or max_ts >= DEV_CUTOFF_MS or max_av >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"Manifest wall violation {resolved_key}: min_ts_ms={min_ts} "
            f"max_ts_ms={max_ts} max_available_ms={max_av} W={DEV_CUTOFF_MS}"
        )

    # Reject wall-only or malformed min_available_ms partitions pre-open as well.
    min_av = entry.get("min_available_ms")
    if min_av is not None and int(min_av) >= DEV_CUTOFF_MS:
        raise HoldoutBoundaryError(
            f"Partition has zero observations with available_ms < W: {resolved_key}"
        )
    if (
        expected_sha256 is not None
        and entry.get("sha256") is not None
        and str(entry["sha256"]) != str(expected_sha256)
    ):
        raise HoldoutBoundaryError(
            f"Manifest digest mismatch for {resolved_key}: "
            f"manifest={entry['sha256']} expected={expected_sha256}"
        )
    return min_ts, max_ts, max_av


def _verify_authorized_file_on_disk(
    safe: Path,
    resolved_key: str,
    entry: dict[str, Any],
    *,
    is_default_manifest: bool,
    expected_sha256: str | None = None,
) -> None:
    """Post-authorization on-disk integrity check (runs ONLY after pre-open auth succeeds)."""
    real = os.path.realpath(str(safe))
    _check_lexical(real)
    if is_default_manifest and not _is_under_canonical_roots(real):
        raise HoldoutBoundaryError(f"Symlink escape outside ALLOWED_DEV_ROOTS: {safe} -> {real}")
    if not safe.is_file() or safe.stat().st_size != int(entry["size_bytes"]):
        raise HoldoutBoundaryError(f"Manifest size mismatch or missing file: {resolved_key}")
    digest_ref = expected_sha256 or entry.get("sha256")
    if digest_ref is not None:
        actual_sha = hashlib.sha256(safe.read_bytes()).hexdigest()
        if actual_sha != str(digest_ref):
            raise HoldoutBoundaryError(
                f"File SHA-256 mismatch for {resolved_key}: actual={actual_sha} expected={digest_ref}"
            )


def _authorize_dev_file(
    path: Path | str,
    *,
    tier: Tier,
    allow_selection: bool,
    allow_frozen_internal_audit: bool,
    manifest_path: Path | str | None = None,
    enforce_dev_24: bool = True,
    strict_partition_avail_lt_wall: bool = True,
    expected_sha256: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Single fail-closed pre-open authorization gate for all DEV parquet reads (ZERO I/O on deny)."""
    safe = assert_safe_dev_path(path)
    resolved_key = str(safe)
    mf_path = _manifest_path(manifest_path)
    is_default_mf = str(mf_path) == _lexical_normpath(DEFAULT_MANIFEST_PATH)
    manifest = load_dev_manifest(mf_path)
    entry = manifest.get(resolved_key)

    _min_ts, max_ts, max_av = _validate_manifest_entry_pre_open(
        resolved_key,
        entry,
        is_default_manifest=is_default_mf,
        enforce_dev_24=enforce_dev_24,
        strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
        expected_sha256=expected_sha256,
    )
    assert entry is not None

    if tier == "discovery" and (max_ts >= DISCOVERY_END_MS or max_av > DISCOVERY_END_MS):
        raise TierAccessError(
            f"tier='discovery' denied for {resolved_key} (max_ts={max_ts}, max_av={max_av})"
        )
    if tier == "selection" and (
        not allow_selection or max_ts >= SELECTION_END_MS or max_av > SELECTION_END_MS
    ):
        raise TierAccessError(
            f"tier='selection' denied for {resolved_key} (max_ts={max_ts}, max_av={max_av})"
        )
    if tier == "internal_audit" and not allow_frozen_internal_audit:
        raise TierAccessError(f"tier='internal_audit' denied for {resolved_key}")

    _verify_authorized_file_on_disk(
        safe,
        resolved_key,
        entry,
        is_default_manifest=is_default_mf,
        expected_sha256=expected_sha256,
    )
    return safe, entry


def authorize_scoped_dev_file(
    path: Path | str,
    *,
    scope: ConsumedDevScope,
    manifest_path: Path | str | None = None,
    expected_sha256: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Pre-open partition authorization against an explicit ConsumedDevScope (ZERO I/O on deny)."""
    safe = assert_safe_dev_path(path)
    resolved_key = str(safe)
    mf_path = _manifest_path(manifest_path)
    is_default_mf = str(mf_path) == _lexical_normpath(DEFAULT_MANIFEST_PATH)
    manifest = load_dev_manifest(mf_path)
    entry = manifest.get(resolved_key)

    min_ts, max_ts, max_av = _validate_manifest_entry_pre_open(
        resolved_key,
        entry,
        is_default_manifest=is_default_mf,
        enforce_dev_24=True,
        strict_partition_avail_lt_wall=scope.strict_partition_avail_lt_wall,
        expected_sha256=expected_sha256,
    )
    assert entry is not None

    scope.assert_symbol_allowed(str(entry["symbol"]))
    max_tier_ceil = scope.max_authorized_tier_ceiling()
    if max_ts >= max_tier_ceil or max_av > max_tier_ceil:
        raise TierAccessError(
            f"Partition {resolved_key} exceeds scope ceiling {max_tier_ceil} "
            f"(max_ts={max_ts}, max_av={max_av})"
        )
    if not scope.allows_timestamp_interval(min_ts, max_ts):
        raise TierAccessError(
            f"Partition {resolved_key} [{min_ts}, {max_ts}] falls outside authorized "
            f"scope tiers {scope.tiers}"
        )
    if max_ts < scope.start_ms or min_ts >= scope.end_ms:
        raise ScopeAuthorizationError(
            f"Partition {resolved_key} [{min_ts}, {max_ts}] disjoint from scope "
            f"[{scope.start_ms}, {scope.end_ms})"
        )

    _verify_authorized_file_on_disk(
        safe,
        resolved_key,
        entry,
        is_default_manifest=is_default_mf,
        expected_sha256=expected_sha256,
    )
    return safe, entry


def build_dev_file_manifest(
    candidates: Iterable[dict[str, Any]],
    *,
    output_path: Path | str | None = None,
    strict: bool = True,
    strict_available_lt_wall: bool = True,
) -> dict[str, Any]:
    """Offline helper: scan pre-cutoff DEV candidate dicts and emit trusted dev_file_manifest.json.

    Each candidate dict requires: path, root_id, dataset, symbol, period, market_type, frame.
    Unconditionally fails closed (raises HoldoutBoundaryError if strict=True, else marks
    status='rejected_cutoff') whenever max_ts_ms >= DEV_CUTOFF_MS or max_available_ms >= DEV_CUTOFF_MS.
    """
    _ = strict_available_lt_wall
    files: dict[str, dict[str, Any]] = {}
    authorized, rejected = 0, 0
    for spec in candidates:
        safe = assert_safe_dev_path(spec["path"])
        resolved = Path(os.path.realpath(str(safe)))
        _check_lexical(str(resolved))
        dataset, frame = str(spec["dataset"]), str(spec["frame"])
        ts_col = str(spec.get("ts_col") or TIMESTAMP_COL_BY_DATASET[dataset])
        pf = pq.ParquetFile(resolved)
        has_avail = "available_ms" in pf.schema_arrow.names
        read_cols = [ts_col, "available_ms"] if has_avail else [ts_col]
        tbl = pf.read(columns=read_cols)
        n_rows = int(tbl.num_rows)
        if n_rows == 0:
            raise HoldoutBoundaryError(f"Empty parquet cannot be authorized: {resolved}")
        ts_col_arr = tbl[ts_col]
        min_ts = int(pc.min(ts_col_arr).as_py())
        max_ts = int(pc.max(ts_col_arr).as_py())
        offset = _avail_offset_ms(dataset, frame)
        min_av = (
            int(pc.min(tbl["available_ms"]).as_py())
            if has_avail
            else min_ts + offset
        )
        max_av = (
            int(pc.max(tbl["available_ms"]).as_py())
            if has_avail
            else max_ts + offset
        )
        tier_label = _classify_tier(min_ts, max_ts, max_av)
        wall_fail = (
            tier_label == "blocked_holdout"
            or min_av >= DEV_CUTOFF_MS
            or max_av >= DEV_CUTOFF_MS
        )
        status = "rejected_cutoff" if wall_fail else "authorized"
        if status != "authorized":
            rejected += 1
            if strict:
                raise HoldoutBoundaryError(
                    f"Refusing to authorize {resolved}: max_ts_ms={max_ts}, "
                    f"min_available_ms={min_av}, max_available_ms={max_av}"
                )
        else:
            authorized += 1
        files[str(resolved)] = {
            "root_id": str(spec["root_id"]),
            "dataset": dataset,
            "symbol": str(spec["symbol"]),
            "period": str(spec["period"]),
            "market_type": str(spec.get("market_type", "perp")),
            "frame": frame,
            "ts_col": ts_col,
            "has_avail": has_avail,
            "min_ts_ms": min_ts,
            "max_ts_ms": max_ts,
            "min_available_ms": min_av,
            "max_available_ms": max_av,
            "tier": tier_label,
            "row_count": n_rows,
            "size_bytes": int(resolved.stat().st_size),
            "status": status,
        }
    manifest = {
        "schema_version": "1.0",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cutoff_ms_exclusive": DEV_CUTOFF_MS,
        "discovery_end_ms": DISCOVERY_END_MS,
        "selection_end_ms": SELECTION_END_MS,
        "authorized_count": authorized,
        "rejected_count": rejected,
        "max_ts_ms_authorized": max(
            (v["max_ts_ms"] for v in files.values() if v["status"] == "authorized"), default=None
        ),
        "max_available_ms_authorized": max(
            (v["max_available_ms"] for v in files.values() if v["status"] == "authorized"),
            default=None,
        ),
        "files": dict(sorted(files.items())),
    }
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        lines = ["{"]
        top_keys = [k for k in manifest if k != "files"]
        for k in top_keys:
            lines.append(f'  "{k}": {json.dumps(manifest[k])},')
        lines.append('  "files": {')
        fkeys = list(manifest["files"].keys())
        for i, fk in enumerate(fkeys):
            comma = "," if i < len(fkeys) - 1 else ""
            lines.append(
                f"    {json.dumps(fk)}: {json.dumps(manifest['files'][fk], separators=(',', ':'))}{comma}"
            )
        lines.append("  }\n}")
        out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def list_dev_partitions(
    symbol: str,
    dataset: str = "klines",
    *,
    market_type: str = "perp",
    frame: str = "5m",
    tier: Tier = "discovery",
    start_ms: int | None = None,
    end_ms: int | None = None,
    allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str | None = None,
    repairs_root: Path | str | None = None,
    prefer_repairs: bool = True,
    manifest_path: Path | str | None = None,
    strict_partition_avail_lt_wall: bool = True,
) -> list[Path]:
    """Resolve pre-authorized DEV partitions strictly via the trusted manifest (zero dir scans)."""
    _assert_symbol_dev_24(symbol)
    lo, hi = resolve_tier_bounds(
        tier,
        start_ms,
        end_ms,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    norm_pfx = str(assert_safe_dev_path(normalized_root)) if normalized_root is not None else None
    rep_pfx = str(assert_safe_dev_path(repairs_root)) if repairs_root is not None else None
    manifest = load_dev_manifest(manifest_path)

    selected: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for fpath, entry in manifest.items():
        if entry.get("symbol") != symbol or entry.get("dataset") != dataset:
            continue
        if entry.get("market_type") != market_type or entry.get("frame") != frame:
            continue
        if (
            entry.get("min_ts_ms") is not None
            and entry.get("max_ts_ms") is not None
            and (int(entry["max_ts_ms"]) < lo or int(entry["min_ts_ms"]) >= hi)
        ):
            continue
        if norm_pfx is not None or rep_pfx is not None:
            in_norm = norm_pfx is not None and fpath.startswith(norm_pfx)
            in_rep = rep_pfx is not None and fpath.startswith(rep_pfx)
            if not (in_norm or in_rep):
                continue
        key = (str(entry.get("period")), Path(fpath).name)
        is_repair = entry.get("root_id") == "r2_repairs"
        if (
            key not in selected
            or (prefer_repairs and is_repair)
            or (not prefer_repairs and not is_repair)
        ):
            selected[key] = (fpath, entry)

    authorized_paths: list[Path] = []
    for _key, (fpath, _entry) in sorted(selected.items()):
        safe, _ = _authorize_dev_file(
            fpath,
            tier=tier,
            allow_selection=allow_selection,
            allow_frozen_internal_audit=allow_frozen_internal_audit,
            manifest_path=manifest_path,
            strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
        )
        authorized_paths.append(safe)
    return authorized_paths


def list_scoped_dev_partitions(
    scope: ConsumedDevScope,
    symbol: str,
    dataset: str = "klines",
    *,
    market_type: str = "perp",
    frame: str = "5m",
    normalized_root: Path | str | None = None,
    repairs_root: Path | str | None = None,
    prefer_repairs: bool = True,
    manifest_path: Path | str | None = None,
) -> list[Path]:
    """Resolve manifest-authorized partitions within an explicit ConsumedDevScope (zero dir scans)."""
    sym = scope.assert_symbol_allowed(symbol)
    norm_pfx = str(assert_safe_dev_path(normalized_root)) if normalized_root is not None else None
    rep_pfx = str(assert_safe_dev_path(repairs_root)) if repairs_root is not None else None
    manifest = load_dev_manifest(manifest_path)

    selected: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for fpath, entry in manifest.items():
        if entry.get("symbol") != sym or entry.get("dataset") != dataset:
            continue
        if entry.get("market_type") != market_type or entry.get("frame") != frame:
            continue
        if (
            entry.get("min_ts_ms") is not None
            and entry.get("max_ts_ms") is not None
            and (int(entry["max_ts_ms"]) < scope.start_ms or int(entry["min_ts_ms"]) >= scope.end_ms)
        ):
            continue
        if norm_pfx is not None or rep_pfx is not None:
            in_norm = norm_pfx is not None and fpath.startswith(norm_pfx)
            in_rep = rep_pfx is not None and fpath.startswith(rep_pfx)
            if not (in_norm or in_rep):
                continue
        key = (str(entry.get("period")), Path(fpath).name)
        is_repair = entry.get("root_id") == "r2_repairs"
        if (
            key not in selected
            or (prefer_repairs and is_repair)
            or (not prefer_repairs and not is_repair)
        ):
            selected[key] = (fpath, entry)

    authorized_paths: list[Path] = []
    for _key, (fpath, _entry) in sorted(selected.items()):
        safe, _ = authorize_scoped_dev_file(
            fpath,
            scope=scope,
            manifest_path=manifest_path,
        )
        authorized_paths.append(safe)
    return authorized_paths


def _clip_and_project(
    table: pa.Table,
    ts_col: str,
    lo: int,
    hi: int,
    cols: Sequence[str] | None,
    *,
    avail_offset_ms: int,
    decision_ms: int | None,
    reject_wall_available_rows: bool = True,
) -> pd.DataFrame:
    df = table.to_pandas()
    if ts_col not in df.columns:
        raise KeyError(f"Timestamp column '{ts_col}' not found in {list(df.columns)}")
    if "available_ms" not in df.columns:
        df["available_ms"] = df[ts_col] + avail_offset_ms

    # Unconditionally fail closed if raw parquet content reaches >= W (no read-then-filter).
    _ = reject_wall_available_rows
    if len(df) > 0:
        if bool((df[ts_col] >= DEV_CUTOFF_MS).any()):
            raise HoldoutBoundaryError(
                f"Parquet content violation: found {ts_col} >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )
        if bool((df["available_ms"] >= DEV_CUTOFF_MS).any()):
            raise HoldoutBoundaryError(
                f"Parquet content violation: found available_ms >= DEV_CUTOFF_MS={DEV_CUTOFF_MS}"
            )

    # Strict wall rule: source_ts < W AND available_ms < W.
    # Preserve raw duplicate timestamps (no silent drop_duplicates before downstream integrity checks).
    mask = (
        (df[ts_col] >= lo)
        & (df[ts_col] < hi)
        & (df[ts_col] < DEV_CUTOFF_MS)
        & (df["available_ms"] <= hi)
        & (df["available_ms"] < DEV_CUTOFF_MS)
    )
    if decision_ms is not None:
        mask &= df["available_ms"] <= int(decision_ms)
    df = (
        df.loc[mask]
        .sort_values([ts_col, "available_ms"], kind="mergesort")
        .reset_index(drop=True)
    )
    if cols is not None:
        out_cols = list(dict.fromkeys([*cols, "available_ms"]))
        return df.loc[:, out_cols]
    return df


def _read_authorized_tables(
    authorized: Sequence[tuple[Path, dict[str, Any]]],
    *,
    ts_col: str,
    columns: Sequence[str] | None,
) -> pa.Table:
    tables: list[pa.Table] = []
    for safe, entry in authorized:
        read_cols = None
        if columns is not None:
            extras = [ts_col, "available_ms"] if entry.get("has_avail") else [ts_col]
            read_cols = list(dict.fromkeys([*columns, *extras]))
        tables.append(pq.read_table(safe, columns=read_cols))
    return tables[0] if len(tables) == 1 else pa.concat_tables(tables, promote_options="default")


def load_dev_parquet(
    path: Path | str,
    *,
    ts_col: str = "open_ms",
    dataset: str | None = "klines",
    frame: str = "5m",
    tier: Tier = "discovery",
    start_ms: int | None = None,
    end_ms: int | None = None,
    decision_ms: int | None = None,
    allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
    columns: Sequence[str] | None = None,
    manifest_path: Path | str | None = None,
    strict_partition_avail_lt_wall: bool = True,
) -> pd.DataFrame:
    """Load one manifest-authorized DEV parquet file; ALWAYS retains available_ms (< W)."""
    _check_decision_ms(decision_ms)
    lo, hi = resolve_tier_bounds(
        tier,
        start_ms,
        end_ms,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    safe, entry = _authorize_dev_file(
        path,
        tier=tier,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
        manifest_path=manifest_path,
        strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
    )
    eff_ts_col = str(entry.get("ts_col") or ts_col)
    eff_ds = str(entry.get("dataset") or dataset or "klines")
    eff_frame = str(entry.get("frame") or frame)
    table = _read_authorized_tables([(safe, entry)], ts_col=eff_ts_col, columns=columns)
    return _clip_and_project(
        table,
        eff_ts_col,
        lo,
        hi,
        columns,
        avail_offset_ms=_avail_offset_ms(eff_ds, eff_frame),
        decision_ms=decision_ms,
        reject_wall_available_rows=strict_partition_avail_lt_wall,
    )


def load_dev_dataset(
    symbol: str,
    dataset: str = "klines",
    *,
    market_type: str = "perp",
    frame: str = "5m",
    tier: Tier = "discovery",
    start_ms: int | None = None,
    end_ms: int | None = None,
    decision_ms: int | None = None,
    columns: Sequence[str] | None = None,
    allow_selection: bool = False,
    allow_frozen_internal_audit: bool = False,
    normalized_root: Path | str | None = None,
    repairs_root: Path | str | None = None,
    prefer_repairs: bool = True,
    manifest_path: Path | str | None = None,
    strict_partition_avail_lt_wall: bool = True,
) -> pd.DataFrame:
    """Load manifest-authorized DEV dataset; ALWAYS retains available_ms (< W)."""
    _assert_symbol_dev_24(symbol)
    _check_decision_ms(decision_ms)
    ts_col = TIMESTAMP_COL_BY_DATASET[dataset]
    lo, hi = resolve_tier_bounds(
        tier,
        start_ms,
        end_ms,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
    )
    paths = list_dev_partitions(
        symbol,
        dataset,
        market_type=market_type,
        frame=frame,
        tier=tier,
        start_ms=start_ms,
        end_ms=end_ms,
        allow_selection=allow_selection,
        allow_frozen_internal_audit=allow_frozen_internal_audit,
        normalized_root=normalized_root,
        repairs_root=repairs_root,
        prefer_repairs=prefer_repairs,
        manifest_path=manifest_path,
        strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
    )
    if not paths:
        out_cols = list(dict.fromkeys([*columns, "available_ms"])) if columns is not None else []
        return pd.DataFrame(columns=out_cols)
    authorized = [
        _authorize_dev_file(
            p,
            tier=tier,
            allow_selection=allow_selection,
            allow_frozen_internal_audit=allow_frozen_internal_audit,
            manifest_path=manifest_path,
            strict_partition_avail_lt_wall=strict_partition_avail_lt_wall,
        )
        for p in paths
    ]
    table = _read_authorized_tables(authorized, ts_col=ts_col, columns=columns)
    return _clip_and_project(
        table,
        ts_col,
        lo,
        hi,
        columns,
        avail_offset_ms=_avail_offset_ms(dataset, frame),
        decision_ms=decision_ms,
        reject_wall_available_rows=strict_partition_avail_lt_wall,
    )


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


def load_scoped_dev_dataset(
    scope: ConsumedDevScope,
    symbol: str,
    dataset: str = "klines",
    *,
    market_type: str = "perp",
    frame: str = "5m",
    decision_ms: int | None = None,
    columns: Sequence[str] | None = None,
    normalized_root: Path | str | None = None,
    repairs_root: Path | str | None = None,
    prefer_repairs: bool = True,
    manifest_path: Path | str | None = None,
    verify_schema: bool = True,
) -> pd.DataFrame:
    """Load consumed-DEV dataset authorized strictly by an explicit ConsumedDevScope."""
    sym = scope.assert_symbol_allowed(symbol)
    _check_decision_ms(decision_ms)
    ts_col = TIMESTAMP_COL_BY_DATASET[dataset]
    paths = list_scoped_dev_partitions(
        scope,
        sym,
        dataset,
        market_type=market_type,
        frame=frame,
        normalized_root=normalized_root,
        repairs_root=repairs_root,
        prefer_repairs=prefer_repairs,
        manifest_path=manifest_path,
    )
    if not paths:
        out_cols = list(dict.fromkeys([*columns, "available_ms"])) if columns is not None else []
        return pd.DataFrame(columns=out_cols)
    authorized = [
        authorize_scoped_dev_file(p, scope=scope, manifest_path=manifest_path) for p in paths
    ]
    table = _read_authorized_tables(authorized, ts_col=ts_col, columns=columns)
    df = _clip_and_project(
        table,
        ts_col,
        scope.start_ms,
        scope.end_ms,
        columns,
        avail_offset_ms=_avail_offset_ms(dataset, frame),
        decision_ms=decision_ms,
        reject_wall_available_rows=scope.strict_partition_avail_lt_wall,
    )
    if verify_schema:
        binding = _lookup_schema_binding(market_type, dataset, frame)
        if binding is not None:
            verify_dataframe_schema(
                df,
                binding,
                require_all_bound_cols=(columns is None),
            )
    return df


def compute_panel_cache_key(
    scope: ConsumedDevScope,
    *,
    manifest_sha256: str,
    schema_digest: str,
    rules_digest: str,
    code_digest: str,
    clocks: Sequence[str],
    availability_policy: str = "strict_lt_wall",
    extra: Mapping[str, Any] | None = None,
) -> str:
    """Deterministic SHA-256 cache key binding tier, universe, range, digests, clocks, and code."""
    payload: dict[str, Any] = {
        "scope": asdict(scope),
        "manifest_sha256": str(manifest_sha256),
        "schema_digest": str(schema_digest),
        "rules_digest": str(rules_digest),
        "code_digest": str(code_digest),
        "clocks": list(clocks),
        "availability_policy": str(availability_policy),
    }
    if extra is not None:
        payload["extra"] = dict(extra)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class AuthorizedCacheGate:
    """Fail-closed cache gate enforcing identical pre-open scope/wall/digest checks on cache hits."""

    def __init__(
        self,
        cache_root: Path | str,
        *,
        manifest_sha256: str,
        schema_digest: str,
        rules_digest: str,
        code_digest: str,
    ) -> None:
        self.cache_root = assert_safe_dev_path(cache_root)
        self.manifest_sha256 = str(manifest_sha256)
        self.schema_digest = str(schema_digest)
        self.rules_digest = str(rules_digest)
        self.code_digest = str(code_digest)

    def _authorize_pre_open(
        self,
        cache_path: Path | str,
        *,
        scope: ConsumedDevScope | None,
        expected_key: str,
        clocks: Sequence[str],
        availability_policy: str = "strict_lt_wall",
        extra: Mapping[str, Any] | None = None,
    ) -> Path:
        if scope is None:
            raise CacheAuthorizationError("Cache access requires an explicit ConsumedDevScope")
        if str(availability_policy) != "strict_lt_wall":
            raise CacheAuthorizationError(
                f"Forbidden cache availability_policy={availability_policy!r}; require 'strict_lt_wall'"
            )
        if not bool(scope.strict_partition_avail_lt_wall):
            raise CacheAuthorizationError(
                "Forbidden permissive scope (strict_partition_avail_lt_wall=False) on cache access"
            )
        if extra is not None:
            for k in ("max_ts_ms", "max_available_ms"):
                if k in extra and extra[k] is not None and int(extra[k]) >= DEV_CUTOFF_MS:
                    raise HoldoutBoundaryError(
                        f"Cache metadata {k}={extra[k]} violates strict < W={DEV_CUTOFF_MS}"
                    )
        safe = assert_safe_dev_path(cache_path)
        root_str = str(self.cache_root)
        safe_str = str(safe)
        try:
            contained = os.path.commonpath([safe_str, root_str]) == root_str
        except ValueError:
            contained = False
        if not contained or safe_str == root_str:
            raise CacheAuthorizationError(
                f"Cache path '{safe_str}' escapes authorized cache_root '{root_str}'"
            )
        recomputed = compute_panel_cache_key(
            scope,
            manifest_sha256=self.manifest_sha256,
            schema_digest=self.schema_digest,
            rules_digest=self.rules_digest,
            code_digest=self.code_digest,
            clocks=clocks,
            availability_policy=availability_policy,
            extra=extra,
        )
        if str(expected_key) != recomputed:
            raise CacheAuthorizationError(
                f"Cache key mismatch (possible cache bypass): provided={expected_key} "
                f"expected={recomputed}"
            )
        if recomputed not in safe.name:
            raise CacheAuthorizationError(
                f"Cache filename '{safe.name}' is not bound to authorized key '{recomputed}'"
            )
        return safe

    def write_json(
        self,
        cache_path: Path | str,
        payload: dict[str, Any],
        *,
        scope: ConsumedDevScope,
        expected_key: str,
        clocks: Sequence[str],
        availability_policy: str = "strict_lt_wall",
        extra: Mapping[str, Any] | None = None,
    ) -> Path:
        safe = self._authorize_pre_open(
            cache_path,
            scope=scope,
            expected_key=expected_key,
            clocks=clocks,
            availability_policy=availability_policy,
            extra=extra,
        )
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        envelope = {
            "cache_key": expected_key,
            "scope_digest": scope.scope_digest(),
            "availability_policy": "strict_lt_wall",
            "manifest_sha256": self.manifest_sha256,
            "schema_digest": self.schema_digest,
            "rules_digest": self.rules_digest,
            "code_digest": self.code_digest,
            "payload_sha256": body_sha,
            "payload": payload,
        }
        safe.parent.mkdir(parents=True, exist_ok=True)
        tmp = safe.with_name(f".{safe.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(envelope, sort_keys=True), encoding="utf-8")
        os.replace(tmp, safe)
        return safe

    def read_json(
        self,
        cache_path: Path | str,
        *,
        scope: ConsumedDevScope | None,
        expected_key: str,
        clocks: Sequence[str],
        availability_policy: str = "strict_lt_wall",
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        safe = self._authorize_pre_open(
            cache_path,
            scope=scope,
            expected_key=expected_key,
            clocks=clocks,
            availability_policy=availability_policy,
            extra=extra,
        )
        assert scope is not None
        real = os.path.realpath(str(safe))
        _check_lexical(real)
        real_root = os.path.realpath(str(self.cache_root))
        try:
            real_contained = os.path.commonpath([real, real_root]) == real_root
        except ValueError:
            real_contained = False
        if not real_contained or real == real_root:
            raise CacheAuthorizationError(
                f"Cache symlink escape outside authorized cache_root: {safe} -> {real}"
            )
        if not safe.is_file():
            raise FileNotFoundError(f"Authorized cache miss: {safe}")
        envelope = json.loads(safe.read_text(encoding="utf-8"))
        if envelope.get("cache_key") != expected_key:
            raise CacheAuthorizationError("Cache envelope key mismatch")
        if envelope.get("availability_policy") != "strict_lt_wall":
            raise CacheAuthorizationError("Cache envelope availability_policy mismatch")
        if envelope.get("scope_digest") != scope.scope_digest():
            raise CacheAuthorizationError("Cache envelope scope_digest mismatch")
        if envelope.get("manifest_sha256") != self.manifest_sha256:
            raise CacheAuthorizationError("Cache envelope manifest_sha256 mismatch")
        if envelope.get("schema_digest") != self.schema_digest:
            raise CacheAuthorizationError("Cache envelope schema_digest mismatch")
        if envelope.get("rules_digest") != self.rules_digest:
            raise CacheAuthorizationError("Cache envelope rules_digest mismatch")
        if envelope.get("code_digest") != self.code_digest:
            raise CacheAuthorizationError("Cache envelope code_digest mismatch")
        payload = envelope.get("payload")
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if hashlib.sha256(body.encode("utf-8")).hexdigest() != envelope.get("payload_sha256"):
            raise CacheAuthorizationError("Cache payload checksum mismatch")
        return payload


def resolve_canonical_bindings(manifest_path: Path | str | None = None) -> dict[str, Any]:
    """Resolve canonical DEV roots, manifest digest, and schema registry digest at runtime."""
    mf_path = _manifest_path(manifest_path)
    manifest = load_dev_manifest(mf_path)
    dev24_files = sum(
        1 for e in manifest.values() if e.get("symbol") in _DEV_24_SYMBOLS_SET
    )
    hype_files = sum(
        1 for e in manifest.values() if e.get("symbol") in EXCLUDED_SYMBOLS
    )
    return {
        "data_root": str(DATA_ROOT),
        "allowed_dev_roots": [str(r) for r in ALLOWED_DEV_ROOTS],
        "manifest_path": str(mf_path),
        "manifest_sha256": get_manifest_digest(mf_path),
        "manifest_total_files": len(manifest),
        "manifest_dev24_files": dev24_files,
        "manifest_excluded_hype_files": hype_files,
        "dev_cutoff_ms": DEV_CUTOFF_MS,
        "schema_registry_digest": canonical_schema_registry_digest(),
        "schema_binding_digests": {
            k: v.binding_digest() for k, v in sorted(CANONICAL_SCHEMA_BINDINGS.items())
        },
    }


def load_ohlcv(symbol: str, *, frame: str = "5m", market_type: str = "perp", **kw: Any) -> pd.DataFrame:
    return load_dev_dataset(symbol, "klines", market_type=market_type, frame=frame, **kw)


def load_funding(symbol: str, **kw: Any) -> pd.DataFrame:
    return load_dev_dataset(symbol, "funding", market_type="perp", frame="settlement", **kw)


def load_open_interest(symbol: str, **kw: Any) -> pd.DataFrame:
    """Load 5m OI metrics (NOTE: +5m available_ms is conservative assumption, not verified latency)."""
    return load_dev_dataset(symbol, "oi_metrics", market_type="perp", frame="5m", **kw)
