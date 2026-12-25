"""Shared contracts, partition keys, UTC timestamp normalization, and provenance models."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Literal

import numpy as np
import pandas as pd

from .._common import (
    DAY,
    FUNDING_WIDTH,
    HOUR,
    MINUTE,
    ResearchError,
    digest,
    jsonable,
    timestamp,
)

SCHEMA_VERSION = "QUANT_ML_DATA_FOUNDATION_V1"

DatasetKind = Literal[
    "klines",
    "mark_klines",
    "index_klines",
    "premium_klines",
    "funding",
    "oi_metrics",
]
MarketType = Literal["spot", "perp"]
TimeUnit = Literal["auto", "s", "ms", "us", "ns", "iso"]
ConflictPolicy = Literal["raise", "quarantine", "keep_last"]
DelayedAvailabilityPolicy = Literal["latest_event", "arrival_order", "reject"]
LineageStatus = Literal[
    "readable",
    "archive_raw",
    "aggregate",
    "planned_missing",
    "needs_reconciliation",
    "external_unavailable",
    "unsupported_source",
]

RECORDED_AVAILABILITY = "RECORDED_AVAILABILITY"
RECEIVER_OBSERVED = "RECEIVER_OBSERVED"

FRAME_MS: Mapping[str, int] = MappingProxyType(
    {
        "1m": MINUTE,
        "3m": 3 * MINUTE,
        "5m": 5 * MINUTE,
        "15m": 15 * MINUTE,
        "30m": 30 * MINUTE,
        "1h": HOUR,
        "2h": 2 * HOUR,
        "4h": 4 * HOUR,
        "6h": 6 * HOUR,
        "8h": 8 * HOUR,
        "12h": 12 * HOUR,
        "1d": DAY,
        "1w": 7 * DAY,
    }
)

EVENT_FRAMES = frozenset({"settlement", "event"})

MARKET_TYPE_ALIASES: Mapping[str, MarketType] = MappingProxyType(
    {
        "spot": "spot",
        "perp": "perp",
        "perpetual": "perp",
        "usd_m_perpetual": "perp",
        "usdm": "perp",
        "usdm_perp": "perp",
        "usdt_perp": "perp",
        "linear_perp": "perp",
        "futures": "perp",
        "swap": "perp",
        "okx_swap": "perp",
    }
)

DATASET_KIND_ALIASES: Mapping[str, DatasetKind] = MappingProxyType(
    {
        "klines": "klines",
        "kline": "klines",
        "bars": "klines",
        "candles": "klines",
        "candlesticks": "klines",
        "spot_klines": "klines",
        "spot_candlesticks": "klines",
        "ohlcv": "klines",
        "mark_klines": "mark_klines",
        "mark_prices": "mark_klines",
        "markpriceklines": "mark_klines",
        "mark": "mark_klines",
        "index_klines": "index_klines",
        "index_prices": "index_klines",
        "indexpriceklines": "index_klines",
        "index": "index_klines",
        "premium_klines": "premium_klines",
        "premium_index": "premium_klines",
        "premium_index_prices": "premium_klines",
        "premiumindexklines": "premium_klines",
        "premium": "premium_klines",
        "funding": "funding",
        "funding_rate": "funding",
        "fundingrate": "funding",
        "funding_settlements": "funding",
        "oi_metrics": "oi_metrics",
        "oi": "oi_metrics",
        "metrics": "oi_metrics",
        "position_state": "oi_metrics",
        "open_interest": "oi_metrics",
    }
)

KLINE_DATASETS = frozenset({"klines", "mark_klines", "index_klines", "premium_klines"})

CANONICAL_COLUMNS: Mapping[DatasetKind, tuple[str, ...]] = MappingProxyType(
    {
        "klines": (
            "open_ms",
            "close_ms",
            "available_ms",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "trade_count",
            "taker_buy_volume",
            "taker_buy_quote_volume",
            "taker_sell_volume",
            "taker_sell_quote_volume",
        ),
        "mark_klines": ("open_ms", "close_ms", "available_ms", "open", "high", "low", "close"),
        "index_klines": ("open_ms", "close_ms", "available_ms", "open", "high", "low", "close"),
        "premium_klines": ("open_ms", "close_ms", "available_ms", "open", "high", "low", "close"),
        "funding": (
            "funding_time_ms",
            "available_ms",
            "funding_rate",
            "interval_hours",
            "mark_price",
        ),
        "oi_metrics": (
            "create_time_ms",
            "available_ms",
            "sum_open_interest",
            "sum_open_interest_value",
            "count_toptrader_long_short_ratio",
            "sum_toptrader_long_short_ratio",
            "count_long_short_ratio",
            "sum_taker_long_short_vol_ratio",
        ),
    }
)

OI_METRICS_FIELD_SEMANTICS: Mapping[str, Mapping[str, Any]] = MappingProxyType(
    {
        "sum_open_interest": MappingProxyType(
            {
                "unit": "base_asset",
                "domain": ">= 0",
                "meaning": "Total open perp contracts expressed in base-asset units (e.g. BTC).",
                "same_file_source": "binance_usdm_metrics",
            }
        ),
        "sum_open_interest_value": MappingProxyType(
            {
                "unit": "quote_asset_usdt",
                "domain": ">= 0",
                "meaning": "Total open perp notional value expressed in quote asset (USDT).",
                "same_file_source": "binance_usdm_metrics",
            }
        ),
        "count_toptrader_long_short_ratio": MappingProxyType(
            {
                "unit": "ratio",
                "domain": "> 0 (1.0 = balanced)",
                "meaning": "Ratio of top-trader accounts holding net long vs net short positions.",
                "same_file_source": "binance_usdm_metrics",
            }
        ),
        "sum_toptrader_long_short_ratio": MappingProxyType(
            {
                "unit": "ratio",
                "domain": "> 0 (1.0 = balanced)",
                "meaning": "Ratio of top-trader gross long position notional vs short notional.",
                "same_file_source": "binance_usdm_metrics",
            }
        ),
        "count_long_short_ratio": MappingProxyType(
            {
                "unit": "ratio",
                "domain": "> 0 (1.0 = balanced)",
                "meaning": "Global accounts long-to-short ratio across all perpetual accounts.",
                "same_file_source": "binance_usdm_metrics",
            }
        ),
        "sum_taker_long_short_vol_ratio": MappingProxyType(
            {
                "unit": "ratio",
                "domain": ">= 0 (1.0 = balanced)",
                "meaning": "Taker buy volume divided by taker sell volume over the metrics interval.",
                "same_file_source": "binance_usdm_metrics",
            }
        ),
    }
)

_NUMERIC_RE = re.compile(r"^[+-]?[0-9]+(?:\.[0-9]+)?$")
_UTC_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class MissingPartitionError(ResearchError):
    """Raised when a requested partition does not exist in the configured inventory."""


class DuplicateConflictError(ResearchError):
    """Raised when duplicate timestamps carry conflicting payload values."""

    def __init__(
        self,
        message: str,
        *,
        conflicting_timestamps: tuple[int, ...] = (),
    ) -> None:
        super().__init__(message)
        self.conflicting_timestamps = conflicting_timestamps
        self.conflict_count = len(conflicting_timestamps)


def normalize_market_type(value: str) -> MarketType:
    if not isinstance(value, str) or not value.strip():
        raise ResearchError(f"Invalid market_type: {value!r}")
    key = value.strip().lower().replace("-", "_").replace(" ", "_")
    resolved = MARKET_TYPE_ALIASES.get(key)
    if resolved is None:
        raise ResearchError(f"Unsupported market_type: {value!r}")
    return resolved


def normalize_dataset_kind(value: str) -> DatasetKind:
    if not isinstance(value, str) or not value.strip():
        raise ResearchError(f"Invalid dataset kind: {value!r}")
    key = value.strip().lower().replace("-", "_").replace(" ", "_")
    resolved = DATASET_KIND_ALIASES.get(key)
    if resolved is None:
        raise ResearchError(f"Unsupported dataset kind: {value!r}")
    return resolved


def normalize_symbol(symbol: str) -> str:
    """Normalize symbol tokens such as 'BTC-USDT-SWAP' or 'btc/usdt' -> 'BTCUSDT'."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ResearchError(f"Invalid symbol: {symbol!r}")
    cleaned = symbol.strip().upper()
    for suffix in ("-SWAP", "_SWAP", "-PERP", "_PERP"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    cleaned = cleaned.replace("/", "").replace("-", "").replace("_", "")
    if not cleaned.isalnum():
        raise ResearchError(f"Symbol must be alphanumeric after normalization: {symbol!r}")
    return cleaned


def normalize_frame(frame: str, *, dataset: DatasetKind | None = None) -> str:
    if not isinstance(frame, str) or not frame.strip():
        raise ResearchError(f"Invalid frame: {frame!r}")
    token = frame.strip().lower()
    if dataset == "funding" and token in {"8h", "4h", "1h", "event", "settlement"}:
        return "settlement"
    if token in FRAME_MS or token in EVENT_FRAMES:
        return token
    raise ResearchError(f"Unsupported frame {frame!r} for dataset {dataset!r}")


def frame_width_ms(frame: str) -> int | None:
    return FRAME_MS.get(frame)


@dataclass(frozen=True, slots=True)
class PartitionKey:
    """Canonical partition identity across venues, market types, symbols, datasets, and frames."""

    venue: str
    market_type: MarketType
    symbol: str
    dataset: DatasetKind
    frame: str

    def __post_init__(self) -> None:
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ResearchError(f"Invalid venue: {self.venue!r}")
        venue = self.venue.strip().lower()
        market_type = normalize_market_type(self.market_type)
        symbol = normalize_symbol(self.symbol)
        dataset = normalize_dataset_kind(self.dataset)
        frame = normalize_frame(self.frame, dataset=dataset)
        if (
            dataset in {"mark_klines", "index_klines", "premium_klines", "funding", "oi_metrics"}
            and market_type != "perp"
        ):
            raise ResearchError(f"Dataset {dataset!r} requires market_type='perp'")
        if dataset in KLINE_DATASETS and frame not in FRAME_MS:
            raise ResearchError(f"Kline dataset {dataset!r} requires a bar frame, got {frame!r}")
        object.__setattr__(self, "venue", venue)
        object.__setattr__(self, "market_type", market_type)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(self, "dataset", dataset)
        object.__setattr__(self, "frame", frame)

    @property
    def canonical_id(self) -> str:
        return f"{self.venue}/{self.market_type}/{self.symbol}/{self.dataset}/{self.frame}"

    def as_dict(self) -> dict[str, str]:
        return {
            "venue": self.venue,
            "market_type": self.market_type,
            "symbol": self.symbol,
            "dataset": self.dataset,
            "frame": self.frame,
        }


def detect_epoch_unit(value: float) -> Literal["s", "ms", "us", "ns"]:
    """Infer epoch precision from numeric magnitude for post-1970 UTC timestamps."""
    if isinstance(value, bool) or not math.isfinite(float(value)):
        raise ResearchError(f"Invalid numeric timestamp: {value!r}")
    abs_val = abs(float(value))
    if value < 0:
        raise ResearchError(f"Negative epoch timestamp is not supported: {value!r}")
    if abs_val == 0:
        return "ms"
    if abs_val < 1e11:
        return "s"
    if abs_val < 1e14:
        return "ms"
    if abs_val < 1e17:
        return "us"
    return "ns"


def _scale_epoch_to_ms(value: float, unit: Literal["s", "ms", "us", "ns"]) -> int:
    if isinstance(value, bool) or not math.isfinite(float(value)):
        raise ResearchError(f"Invalid numeric timestamp: {value!r}")
    if float(value) < 0:
        raise ResearchError(f"Negative epoch timestamp is not supported: {value!r}")
    if unit == "s":
        scaled = round(float(value) * 1000.0)
    elif unit == "ms":
        scaled = round(float(value))
    elif unit == "us":
        scaled = int(value) // 1_000
    elif unit == "ns":
        scaled = int(value) // 1_000_000
    else:
        raise ResearchError(f"Unsupported timestamp unit: {unit!r}")
    return timestamp(scaled)


def to_utc_ms(
    value: Any,
    *,
    unit: TimeUnit = "auto",
    assume_utc: bool = True,
) -> int:
    """Convert numeric epoch, datetime, pandas Timestamp, or ISO string to int UTC epoch ms."""
    if value is None or (isinstance(value, float) and math.isnan(value)) or pd.isna(value):
        raise ResearchError("Timestamp value cannot be null/NaT")
    if isinstance(value, pd.Timestamp):
        dt = value.to_pydatetime()
    elif isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, np.integer)) and not isinstance(value, bool):
        resolved_unit = detect_epoch_unit(int(value)) if unit == "auto" else unit
        if resolved_unit == "iso":
            raise ResearchError("Cannot parse integer timestamp with unit='iso'")
        return _scale_epoch_to_ms(int(value), resolved_unit)
    elif isinstance(value, (float, np.floating)):
        resolved_unit = detect_epoch_unit(float(value)) if unit == "auto" else unit
        if resolved_unit == "iso":
            raise ResearchError("Cannot parse float timestamp with unit='iso'")
        return _scale_epoch_to_ms(float(value), resolved_unit)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ResearchError("Empty timestamp string")
        if _NUMERIC_RE.fullmatch(text) and unit != "iso":
            num = float(text) if "." in text else int(text)
            resolved_unit = detect_epoch_unit(num) if unit == "auto" else unit
            return _scale_epoch_to_ms(num, resolved_unit)
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ResearchError(f"Invalid UTC timestamp string: {value!r}") from exc
    else:
        raise ResearchError(f"Unsupported timestamp type: {type(value).__name__}")

    if dt.tzinfo is None:
        if not assume_utc:
            raise ResearchError(f"Naive timestamp rejected when assume_utc=False: {value!r}")
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    delta = dt - _UTC_EPOCH
    ms = (delta.days * 86_400 + delta.seconds) * 1000 + delta.microseconds // 1000
    return timestamp(ms)


def normalize_timestamp_series(
    series: pd.Series,
    *,
    unit: TimeUnit = "auto",
    assume_utc: bool = True,
) -> tuple[pd.Series, str]:
    """Vectorized conversion of a timestamp Series into int64 UTC epoch milliseconds."""
    if series.empty:
        return pd.Series(dtype="int64", index=series.index), ("ms" if unit == "auto" else unit)
    if series.isna().any():
        raise ResearchError("Timestamp series contains null/NaT values")

    dtype = series.dtype
    if isinstance(dtype, pd.DatetimeTZDtype):
        utc_series = series.dt.tz_convert("UTC")
        ms = utc_series.astype("datetime64[ms, UTC]").astype("int64")
        if (ms < 0).any():
            raise ResearchError("Timestamp series contains pre-1970 values")
        return ms.astype("int64"), f"datetime64[{dtype.unit},UTC]"

    if pd.api.types.is_datetime64_any_dtype(dtype):
        if not assume_utc:
            raise ResearchError("Timezone-naive datetime64 series rejected when assume_utc=False")
        ms = series.astype("datetime64[ms]").astype("int64")
        if (ms < 0).any():
            raise ResearchError("Timestamp series contains pre-1970 values")
        return ms.astype("int64"), "datetime64[naive_utc]"

    if pd.api.types.is_bool_dtype(dtype):
        raise ResearchError("Boolean series is not a valid timestamp column")

    if pd.api.types.is_numeric_dtype(dtype):
        arr = series.to_numpy(dtype="float64", copy=False)
        if not np.isfinite(arr).all():
            raise ResearchError("Timestamp series contains non-finite values")
        if (arr < 0).any():
            raise ResearchError("Timestamp series contains negative timestamps")
        nonzero = arr[arr > 0]
        if unit == "auto":
            detected: Literal["s", "ms", "us", "ns"] = (
                detect_epoch_unit(float(np.median(nonzero))) if nonzero.size else "ms"
            )
            if nonzero.size:
                min_unit = detect_epoch_unit(float(nonzero.min()))
                max_unit = detect_epoch_unit(float(nonzero.max()))
                if min_unit != max_unit:
                    raise ResearchError(
                        f"Mixed timestamp units detected in series ({min_unit} vs {max_unit})"
                    )
        else:
            if unit == "iso":
                raise ResearchError("Numeric timestamp series cannot use unit='iso'")
            detected = unit
        if detected == "s":
            ms_arr = np.rint(arr * 1000.0).astype("int64")
        elif detected == "ms":
            ms_arr = np.rint(arr).astype("int64")
        elif detected == "us":
            ms_arr = series.to_numpy(dtype="int64", copy=False) // 1_000
        else:
            ms_arr = series.to_numpy(dtype="int64", copy=False) // 1_000_000
        return pd.Series(ms_arr, index=series.index, dtype="int64"), detected

    # String / object fallback (handles ISO-8601, Binance UTC text, or numeric strings).
    first = series.iloc[0]
    detected_label = "iso"
    if isinstance(first, str) and _NUMERIC_RE.fullmatch(first.strip()) and unit != "iso":
        sample_num = float(first.strip()) if "." in first else int(first.strip())
        detected_label = detect_epoch_unit(sample_num) if unit == "auto" else unit
    elif isinstance(first, (datetime, pd.Timestamp)):
        detected_label = "datetime"
    converted = [to_utc_ms(val, unit=unit, assume_utc=assume_utc) for val in series.tolist()]
    return pd.Series(converted, index=series.index, dtype="int64"), detected_label


@dataclass(frozen=True, slots=True)
class GapSpan:
    """Contiguous missing interval in a normalized time series."""

    after_ms: int
    before_ms: int
    missing_count: int


@dataclass(frozen=True, slots=True)
class MissingnessReport:
    """Explicit missingness, gap, duplicate-conflict, and ordering diagnostics."""

    row_count: int
    expected_grid_count: int | None
    missing_grid_points: int
    gaps: tuple[GapSpan, ...]
    null_counts: Mapping[str, int]
    null_rates: Mapping[str, float]
    missing_optional_columns: tuple[str, ...]
    duplicate_timestamps_dropped: int = 0
    out_of_order_rows_detected: int = 0
    identical_duplicates_dropped: int = 0
    conflicting_duplicate_timestamps: int = 0
    quarantined_rows: int = 0
    availability_inversions: int = 0
    delayed_availability_rows: int = 0

    @property
    def gap_count(self) -> int:
        return len(self.gaps)

    @property
    def completeness_rate(self) -> float | None:
        if self.expected_grid_count is None or self.expected_grid_count <= 0:
            return None
        return min(1.0, self.row_count / self.expected_grid_count)

    def as_dict(self) -> dict[str, Any]:
        return {
            "row_count": self.row_count,
            "expected_grid_count": self.expected_grid_count,
            "missing_grid_points": self.missing_grid_points,
            "gap_count": self.gap_count,
            "gaps": [
                {
                    "after_ms": g.after_ms,
                    "before_ms": g.before_ms,
                    "missing_count": g.missing_count,
                }
                for g in self.gaps
            ],
            "null_counts": dict(self.null_counts),
            "null_rates": {k: round(v, 6) for k, v in self.null_rates.items()},
            "missing_optional_columns": list(self.missing_optional_columns),
            "duplicate_timestamps_dropped": self.duplicate_timestamps_dropped,
            "identical_duplicates_dropped": self.identical_duplicates_dropped,
            "conflicting_duplicate_timestamps": self.conflicting_duplicate_timestamps,
            "quarantined_rows": self.quarantined_rows,
            "out_of_order_rows_detected": self.out_of_order_rows_detected,
            "availability_inversions": self.availability_inversions,
            "delayed_availability_rows": self.delayed_availability_rows,
            "completeness_rate": (
                None if self.completeness_rate is None else round(self.completeness_rate, 6)
            ),
        }


@dataclass(frozen=True, slots=True)
class FundingCadenceTransition:
    """Observed funding settlement interval change (e.g. 8h -> 4h)."""

    at_ms: int
    from_hours: int
    to_hours: int


@dataclass(frozen=True, slots=True)
class FundingContinuityReport:
    """Settlement interval and continuity audit for perpetual funding series."""

    settlement_count: int
    observed_intervals_hours: tuple[int, ...]
    inferred_default_interval_hours: int
    transitions: tuple[FundingCadenceTransition, ...]
    missing_settlements: int
    gaps: tuple[GapSpan, ...]

    @property
    def is_continuous(self) -> bool:
        return self.missing_settlements == 0 and len(self.gaps) == 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "settlement_count": self.settlement_count,
            "observed_intervals_hours": list(self.observed_intervals_hours),
            "inferred_default_interval_hours": self.inferred_default_interval_hours,
            "transitions": [
                {"at_ms": t.at_ms, "from_hours": t.from_hours, "to_hours": t.to_hours}
                for t in self.transitions
            ],
            "missing_settlements": self.missing_settlements,
            "is_continuous": self.is_continuous,
            "gap_count": len(self.gaps),
        }


@dataclass(frozen=True, slots=True)
class DatasetProvenance:
    """Lightweight provenance record for any normalized ML dataset slice."""

    source_backend: str
    source_paths: tuple[str, ...]
    partition: PartitionKey
    availability_basis: str
    source_time_unit: str
    schema_version: str = SCHEMA_VERSION
    inventory_tags: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    availability_basis_counts: Mapping[str, int] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_paths", tuple(str(p) for p in self.source_paths))
        object.__setattr__(
            self,
            "inventory_tags",
            MappingProxyType({str(k): str(v) for k, v in self.inventory_tags.items()}),
        )
        object.__setattr__(
            self,
            "availability_basis_counts",
            MappingProxyType({str(k): int(v) for k, v in self.availability_basis_counts.items()}),
        )

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "source_backend": self.source_backend,
            "source_paths": list(self.source_paths),
            "partition": self.partition.as_dict(),
            "availability_basis": self.availability_basis,
            "source_time_unit": self.source_time_unit,
            "inventory_tags": dict(self.inventory_tags),
        }
        if self.availability_basis_counts:
            payload["availability_basis_counts"] = dict(self.availability_basis_counts)
        return payload

    @property
    def provenance_hash(self) -> str:
        return digest(jsonable(self.as_dict()))


@dataclass(frozen=True, slots=True)
class NormalizedFrame:
    """Canonical normalized pandas DataFrame paired with provenance and missingness metadata."""

    data: pd.DataFrame
    partition: PartitionKey
    provenance: DatasetProvenance
    missingness: MissingnessReport
    funding_continuity: FundingContinuityReport | None = None
    quarantined: pd.DataFrame | None = None

    @property
    def empty(self) -> bool:
        return self.data.empty

    @property
    def start_ms(self) -> int | None:
        if self.data.empty:
            return None
        return int(self.data["available_ms"].iloc[0])

    @property
    def end_ms(self) -> int | None:
        if self.data.empty:
            return None
        return int(self.data["available_ms"].iloc[-1])

    def summary(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "partition": self.partition.canonical_id,
            "rows": len(self.data),
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "columns": list(self.data.columns),
            "provenance": self.provenance.as_dict(),
            "missingness": self.missingness.as_dict(),
        }
        if self.funding_continuity is not None:
            payload["funding_continuity"] = self.funding_continuity.as_dict()
        if self.quarantined is not None and not self.quarantined.empty:
            payload["quarantined_rows"] = len(self.quarantined)
        return payload


DEFAULT_FUNDING_INTERVAL_HOURS = FUNDING_WIDTH // HOUR
