"""R22 S2-H5-A causal feature contracts, manifest, and H12-v1 plain-mapping boundary.

Adapts minimal, reusable causal G-T (trend persistence / decongested pause) and G-V
(volatility compression / expansion) feature primitives from the pinned S2-G reference
(commit ``94cf0960a3398071d4d12af98362f0bca91bae5c``, branch
``feat/r22-s2-g-trend-volatility-20261214``) into optional pre-decision context features
for the ETH per-opportunity Hybrid-ML pilot.

Boundaries:
  - Plain mapping boundary for ``H12-v1`` rows (zero import of unmerged H12 modules).
  - Purely offline, synthetic-testable, zero empirical outcome/DEV/Holdout access.
  - Zero edits to S1 lifecycle/market, H12 files, G source branch, or runtime.
  - Features are optional context inputs, never pilot dependencies or standalone strategies.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Literal

from .._common import ZERO, ResearchError, decimal, timestamp
from ..ml_data.readers import research_holdout_start_ms
from ..records import LookaheadError
from .market import MarketRecord

H5_CONTRACT_VERSION = "H5-A-v1"
H12_ROW_CONTRACT_VERSION = "H12-v1"
H5_BASE_COMMIT = "c49baa3cf2fd5b71dfcace13af21d92428085737"

G_SOURCE_PIN_COMMIT = "94cf0960a3398071d4d12af98362f0bca91bae5c"
G_SOURCE_PIN_BRANCH = "feat/r22-s2-g-trend-volatility-20261214"
G_SOURCE_PIN_FILES: tuple[str, ...] = (
    "packages/quant_research/src/quant_research/r22/s2_g_contracts.py",
    "packages/quant_research/src/quant_research/r22/s2_g_mechanisms.py",
    "packages/quant_research/src/quant_research/r22/s2_g_engine.py",
    "packages/quant_research/src/quant_research/r22/s2_g_readiness.py",
)

MS_5M = 300_000
MS_15M = 900_000
MS_1H = 3_600_000
MS_4H = 14_400_000
DEV_CUTOFF_MS: int = research_holdout_start_ms()  # 2026-05-01T00:00:00Z

SUPPORTED_ASSETS: tuple[str, ...] = ("ETHUSDT", "BTCUSDT", "SOLUSDT")
SUPPORTED_TIME_UNITS: tuple[str, ...] = ("ms", "s", "us", "ns")

BarSource = Literal["perp", "spot"]
FeatureFamily = Literal["G-T", "G-V"]
DuplicatePolicy = Literal["MASK_CONFLICTING", "REJECT_CONFLICTING"]

H12_REQUIRED_ROW_KEYS: tuple[str, ...] = (
    "asset",
    "mechanism_id",
    "episode_id",
    "episode_group",
    "origin_ms",
    "decision_ms",
    "feature_available_ms",
    "features",
    "missing_flags",
)

H5_GT_FEATURE_NAMES: tuple[str, ...] = (
    "g_t_er_4h",
    "g_t_ema_slope_4h_atr",
    "g_t_ema_stretch_4h_atr",
    "g_t_ema_slope_1h_atr",
    "g_t_shock_tr_ratio_4h",
    "g_t_pause_range_rel_15m",
    "g_t_pause_qvol_rel_15m",
    "g_t_basis_15m_bps",
    "g_t_basis_delta_15m_bps",
)

H5_GV_FEATURE_NAMES: tuple[str, ...] = (
    "g_v_rv_ratio_1h",
    "g_v_bb_width_rank_1h",
    "g_v_coil_ema_dist_1h_atr",
    "g_v_comp_streak_1h",
    "g_v_box_width_15m_atr_1h",
    "g_v_expand_range_15m_atr",
    "g_v_ticket_rel_15m",
    "g_v_perp_spot_ret_diff_15m_bps",
)

H5_FEATURE_NAMES: tuple[str, ...] = H5_GT_FEATURE_NAMES + H5_GV_FEATURE_NAMES


def resolve_effective_cutoff_ms(max_allowed_ms: int | None = DEV_CUTOFF_MS) -> int:
    """Resolve an exclusive cutoff guaranteed never to widen global ``DEV_CUTOFF_MS``.

    Callers may pass ``None`` (defaults to ``DEV_CUTOFF_MS``), ``DEV_CUTOFF_MS``,
    or a stricter earlier UTC ms cutoff. Any ``max_allowed_ms > DEV_CUTOFF_MS``
    fails closed with ``ResearchError``.
    """
    if max_allowed_ms is None:
        return DEV_CUTOFF_MS
    cutoff = timestamp(max_allowed_ms)
    if cutoff > DEV_CUTOFF_MS:
        raise ResearchError(
            f"max_allowed_ms ({cutoff}) cannot exceed global DEV_CUTOFF_MS ({DEV_CUTOFF_MS})"
        )
    return min(cutoff, DEV_CUTOFF_MS)


def normalize_timestamp_ms(
    value: Any,
    *,
    time_unit: str = "ms",
    name: str = "timestamp",
    max_allowed_ms: int | None = DEV_CUTOFF_MS,
) -> int:
    """Normalize an explicit-unit UTC epoch timestamp into integer milliseconds.

    Supports ``ms``, ``s``, ``us``, and ``ns`` (rejecting booleans, floats, strings,
    sub-millisecond truncation ambiguity, negatives, and timestamps >= ``max_allowed_ms``
    or global ``DEV_CUTOFF_MS`` when bounded).
    """
    effective_cutoff = (
        resolve_effective_cutoff_ms(max_allowed_ms) if max_allowed_ms is not None else None
    )
    if time_unit not in SUPPORTED_TIME_UNITS:
        raise ResearchError(
            f"Unsupported time_unit {time_unit!r} for {name}; expected one of {SUPPORTED_TIME_UNITS}"
        )
    if type(value) is not int:
        raise ResearchError(
            f"{name} must be an integer in unit {time_unit!r}, got {type(value).__name__}"
        )
    if value < 0:
        raise ResearchError(f"{name} must be non-negative, got {value}")

    if time_unit == "ms":
        ts_ms = value
    elif time_unit == "s":
        ts_ms = value * 1_000
    elif time_unit == "us":
        if value % 1_000 != 0:
            raise ResearchError(f"{name} in 'us' is not an exact millisecond multiple: {value}")
        ts_ms = value // 1_000
    else:  # "ns"
        if value % 1_000_000 != 0:
            raise ResearchError(f"{name} in 'ns' is not an exact millisecond multiple: {value}")
        ts_ms = value // 1_000_000

    ts_ms = timestamp(ts_ms)
    if effective_cutoff is not None and (ts_ms >= DEV_CUTOFF_MS or ts_ms >= effective_cutoff):
        raise LookaheadError(f"{name} ({ts_ms}) reaches or exceeds cutoff ({effective_cutoff})")
    return ts_ms


def _coerce_optional_decimal(value: Any) -> Decimal | None:
    """Coerce a numeric value to a finite Decimal, returning None for nonfinite/invalid values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            out = Decimal(stripped)
        except InvalidOperation:
            return None
        return out if out.is_finite() else None
    return None


def _coerce_optional_nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0 or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, Decimal):
        if not value.is_finite() or value < ZERO or value != value.to_integral_value():
            return None
        return int(value)
    return None


@dataclass(frozen=True, slots=True)
class H5FeatureConfig:
    """Canonical causal configuration for H5-A G-T / G-V feature extraction.

    Default window lengths and compression parameters match pinned S2-G
    (``94cf0960a3398071d4d12af98362f0bca91bae5c``: ``GTConfig`` and ``GVConfig``).
    """

    base_frame_ms: int = MS_5M
    frame_15m_ms: int = MS_15M
    frame_1h_ms: int = MS_1H
    frame_4h_ms: int = MS_4H

    # G-T parameters (exact defaults from pinned GTConfig)
    ema_4h_period: int = 20
    atr_4h_period: int = 14
    er_4h_period: int = 12
    ema_4h_slope_lookback: int = 3
    ema_1h_period: int = 20
    atr_1h_period: int = 14
    ema_1h_slope_lookback: int = 2
    atr_15m_period: int = 14
    qvol_15m_median_period: int = 20
    impulse_15m_bars: int = 12
    pause_15m_bars: int = 4

    # G-V parameters (exact defaults from pinned GVConfig)
    rv_short_1h_period: int = 6
    rv_long_1h_period: int = 60
    bb_1h_period: int = 20
    bb_rank_1h_window: int = 60
    comp_rv_ratio_max: float = 0.75
    comp_bb_rank_max: float = 0.30
    coil_ema_max_atr_1h: Decimal = Decimal("1.00")
    box_15m_bars: int = 16
    ticket_15m_median_period: int = 20

    # Hygiene and scope controls
    duplicate_policy: DuplicatePolicy = "MASK_CONFLICTING"
    max_allowed_ms: int = DEV_CUTOFF_MS
    allowed_assets: tuple[str, ...] = SUPPORTED_ASSETS

    def __post_init__(self) -> None:
        for name in ("base_frame_ms", "frame_15m_ms", "frame_1h_ms", "frame_4h_ms"):
            val = getattr(self, name)
            if type(val) is not int or val <= 0:
                raise ResearchError(f"{name} must be a positive integer ms, got {val!r}")
        for higher in (self.frame_15m_ms, self.frame_1h_ms, self.frame_4h_ms):
            if higher < self.base_frame_ms or higher % self.base_frame_ms != 0:
                raise ResearchError(
                    f"Higher frame {higher} must be a positive multiple of base_frame_ms={self.base_frame_ms}"
                )
        for name in (
            "ema_4h_period",
            "atr_4h_period",
            "er_4h_period",
            "ema_4h_slope_lookback",
            "ema_1h_period",
            "atr_1h_period",
            "ema_1h_slope_lookback",
            "atr_15m_period",
            "qvol_15m_median_period",
            "impulse_15m_bars",
            "pause_15m_bars",
            "rv_short_1h_period",
            "rv_long_1h_period",
            "bb_1h_period",
            "bb_rank_1h_window",
            "box_15m_bars",
            "ticket_15m_median_period",
        ):
            val = getattr(self, name)
            if type(val) is not int or val <= 0:
                raise ResearchError(f"{name} must be a positive integer, got {val!r}")
        if self.rv_short_1h_period < 2 or self.rv_long_1h_period < 2 or self.bb_1h_period < 2:
            raise ResearchError("RV and Bollinger periods must be >= 2")
        if self.rv_short_1h_period > self.rv_long_1h_period:
            raise ResearchError("rv_short_1h_period cannot exceed rv_long_1h_period")
        if not (math.isfinite(self.comp_rv_ratio_max) and self.comp_rv_ratio_max > 0.0):
            raise ResearchError("comp_rv_ratio_max must be finite and > 0")
        if not (math.isfinite(self.comp_bb_rank_max) and 0.0 < self.comp_bb_rank_max <= 1.0):
            raise ResearchError("comp_bb_rank_max must be in (0, 1]")
        coil = decimal(self.coil_ema_max_atr_1h)
        if coil <= ZERO:
            raise ResearchError("coil_ema_max_atr_1h must be > 0")
        object.__setattr__(self, "coil_ema_max_atr_1h", coil)
        if self.duplicate_policy not in ("MASK_CONFLICTING", "REJECT_CONFLICTING"):
            raise ResearchError(f"Unsupported duplicate_policy: {self.duplicate_policy!r}")
        resolve_effective_cutoff_ms(self.max_allowed_ms)
        if not self.allowed_assets:
            raise ResearchError("allowed_assets must be non-empty")

    def digest(self) -> str:
        raw = {k: (list(v) if isinstance(v, tuple) else str(v)) for k, v in asdict(self).items()}
        return hashlib.sha256(
            json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class ObservedBar:
    """Observed market bar input with explicit interval/availability clocks and unit metadata.

    Numeric payload fields accept raw values (Decimal/int/float/str/None) so the causal
    hygiene stage can evaluate prefix cutoffs first and then mask nonfinite or malformed
    values without leaking future noise or aborting optional feature extraction.
    """

    instrument: str
    source: BarSource
    open_ms: int
    close_ms: int
    available_ms: int
    open: Any
    high: Any
    low: Any
    close: Any
    volume: Any = ZERO
    quote_volume: Any = ZERO
    trade_count: Any = 0
    time_unit: str = "ms"
    provenance: str = "OBSERVED"

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, str) or not self.instrument:
            raise ResearchError("ObservedBar requires a non-empty instrument string")
        if self.source not in ("perp", "spot"):
            raise ResearchError(f"ObservedBar source must be 'perp' or 'spot', got {self.source!r}")
        op = normalize_timestamp_ms(
            self.open_ms, time_unit=self.time_unit, name="open_ms", max_allowed_ms=None
        )
        cl = normalize_timestamp_ms(
            self.close_ms, time_unit=self.time_unit, name="close_ms", max_allowed_ms=None
        )
        av = normalize_timestamp_ms(
            self.available_ms, time_unit=self.time_unit, name="available_ms", max_allowed_ms=None
        )
        if op >= cl:
            raise ResearchError(f"ObservedBar requires open_ms < close_ms, got {op} >= {cl}")
        if av < cl:
            raise LookaheadError(
                f"ObservedBar available_ms ({av}) precedes close_ms ({cl}); forming/lookahead bar forbidden"
            )
        object.__setattr__(self, "open_ms", op)
        object.__setattr__(self, "close_ms", cl)
        object.__setattr__(self, "available_ms", av)
        object.__setattr__(self, "time_unit", "ms")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> ObservedBar:
        """Build an ObservedBar from a plain mapping with explicit unit handling."""
        if not isinstance(raw, Mapping):
            raise ResearchError(f"Expected bar mapping, got {type(raw).__name__}")
        missing = [
            k
            for k in (
                "instrument",
                "source",
                "open_ms",
                "close_ms",
                "available_ms",
                "open",
                "high",
                "low",
                "close",
            )
            if k not in raw
        ]
        if missing:
            raise ResearchError(f"Bar mapping missing required keys: {missing}")
        return cls(
            instrument=raw["instrument"],
            source=raw["source"],
            open_ms=raw["open_ms"],
            close_ms=raw["close_ms"],
            available_ms=raw["available_ms"],
            open=raw["open"],
            high=raw["high"],
            low=raw["low"],
            close=raw["close"],
            volume=raw.get("volume", ZERO),
            quote_volume=raw.get("quote_volume", ZERO),
            trade_count=raw.get("trade_count", 0),
            time_unit=raw.get("time_unit", "ms"),
            provenance=str(raw.get("provenance", "OBSERVED_MAPPING")),
        )

    @classmethod
    def from_market_record(
        cls,
        record: MarketRecord,
        *,
        source_role: BarSource,
    ) -> ObservedBar:
        """Adapt an S1-B ``r22.market.MarketRecord`` interval kline into an ``ObservedBar``."""
        if record.interval_open_ms is None or record.interval_close_ms is None:
            raise ResearchError("MarketRecord must carry interval_open_ms and interval_close_ms")
        vals = record.value
        return cls(
            instrument=record.instrument,
            source=source_role,
            open_ms=record.interval_open_ms,
            close_ms=record.interval_close_ms,
            available_ms=record.available_ms,
            open=vals.get("open"),
            high=vals.get("high"),
            low=vals.get("low"),
            close=vals.get("close"),
            volume=vals.get("volume", ZERO),
            quote_volume=vals.get("quote_volume", ZERO),
            trade_count=vals.get("trade_count", vals.get("trades", 0)),
            time_unit=record.time_unit,
            provenance=f"{record.provenance.source_backend}:{record.source}",
        )


@dataclass(frozen=True, slots=True)
class CleanOhlcBar:
    """Strictly validated finite Decimal OHLCV bar used internally after causal hygiene."""

    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal
    trade_count: int

    def payload_key(self) -> tuple[Any, ...]:
        return (
            self.open_ms,
            self.close_ms,
            self.available_ms,
            self.open,
            self.high,
            self.low,
            self.close,
            self.volume,
            self.quote_volume,
            self.trade_count,
        )


def validate_bar_numeric_payload(bar: ObservedBar) -> CleanOhlcBar | None:
    """Validate OHLCV numeric integrity, returning None if nonfinite or malformed."""
    o = _coerce_optional_decimal(bar.open)
    h = _coerce_optional_decimal(bar.high)
    lo = _coerce_optional_decimal(bar.low)
    c = _coerce_optional_decimal(bar.close)
    v = _coerce_optional_decimal(bar.volume)
    qv = _coerce_optional_decimal(bar.quote_volume)
    tc = _coerce_optional_nonneg_int(bar.trade_count)
    if None in (o, h, lo, c, v, qv, tc):
        return None
    assert o is not None and h is not None and lo is not None and c is not None
    assert v is not None and qv is not None and tc is not None
    if o <= ZERO or h <= ZERO or lo <= ZERO or c <= ZERO:
        return None
    if lo > min(o, c) or h < max(o, c) or lo > h:
        return None
    if v < ZERO or qv < ZERO:
        return None
    return CleanOhlcBar(
        open_ms=bar.open_ms,
        close_ms=bar.close_ms,
        available_ms=bar.available_ms,
        open=o,
        high=h,
        low=lo,
        close=c,
        volume=v,
        quote_volume=qv,
        trade_count=tc,
    )


@dataclass(frozen=True, slots=True)
class H12RowIdentity:
    """Validated identity and causal clock header of a plain ``H12-v1`` mapping row."""

    asset: str
    mechanism_id: str
    episode_id: str
    episode_group: str
    origin_ms: int
    decision_ms: int
    feature_available_ms: int


def validate_h12_row(
    row: Mapping[str, Any],
    *,
    max_allowed_ms: int = DEV_CUTOFF_MS,
) -> H12RowIdentity:
    """Validate a plain ``H12-v1`` row mapping without mutating it or reading outcomes."""
    if not isinstance(row, Mapping):
        raise ResearchError(f"H12 row must be a Mapping, got {type(row).__name__}")
    missing = [k for k in H12_REQUIRED_ROW_KEYS if k not in row]
    if missing:
        raise ResearchError(f"H12 row missing required keys: {missing}")

    for text_key in ("asset", "mechanism_id", "episode_id", "episode_group"):
        val = row[text_key]
        if not isinstance(val, str) or not val.strip():
            raise ResearchError(f"H12 row {text_key!r} must be a non-empty string")

    effective_cutoff = resolve_effective_cutoff_ms(max_allowed_ms)

    origin_ms = normalize_timestamp_ms(
        row["origin_ms"], time_unit="ms", name="origin_ms", max_allowed_ms=effective_cutoff
    )
    decision_ms = normalize_timestamp_ms(
        row["decision_ms"], time_unit="ms", name="decision_ms", max_allowed_ms=effective_cutoff
    )
    feature_available_ms = normalize_timestamp_ms(
        row["feature_available_ms"],
        time_unit="ms",
        name="feature_available_ms",
        max_allowed_ms=effective_cutoff,
    )
    if (
        origin_ms >= DEV_CUTOFF_MS
        or decision_ms >= DEV_CUTOFF_MS
        or feature_available_ms >= DEV_CUTOFF_MS
    ):
        raise LookaheadError(
            f"H12 row timestamp reaches or exceeds global DEV_CUTOFF_MS ({DEV_CUTOFF_MS})"
        )
    if origin_ms > decision_ms:
        raise LookaheadError(f"H12 row origin_ms ({origin_ms}) exceeds decision_ms ({decision_ms})")
    if feature_available_ms > decision_ms:
        raise LookaheadError(
            f"H12 row feature_available_ms ({feature_available_ms}) exceeds decision_ms ({decision_ms})"
        )

    features = row["features"]
    missing_flags = row["missing_flags"]
    if not isinstance(features, Mapping) or not isinstance(missing_flags, Mapping):
        raise ResearchError("H12 row 'features' and 'missing_flags' must be mappings")

    for k, v in features.items():
        if not isinstance(k, str) or not k:
            raise ResearchError(f"Feature key must be a non-empty str, got {k!r}")
        if v is not None:
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ResearchError(
                    f"Feature {k!r} must be a finite float or None, got {type(v).__name__}"
                )
            if not math.isfinite(float(v)):
                raise ResearchError(f"Feature {k!r} must be finite, got {v!r}")
        if k not in missing_flags:
            raise ResearchError(f"H12 row missing_flags lacks key {k!r}")

    for k, flag in missing_flags.items():
        if not isinstance(k, str) or not k:
            raise ResearchError(f"missing_flags key must be a non-empty str, got {k!r}")
        if not isinstance(flag, bool):
            raise ResearchError(f"missing_flags[{k!r}] must be bool, got {type(flag).__name__}")
        if k in features:
            if features[k] is None and not flag:
                raise ResearchError(f"Feature {k!r} is None but missing_flags[{k!r}] is False")
            if features[k] is not None and flag:
                raise ResearchError(f"Feature {k!r} is present but missing_flags[{k!r}] is True")

    return H12RowIdentity(
        asset=row["asset"],
        mechanism_id=row["mechanism_id"],
        episode_id=row["episode_id"],
        episode_group=row["episode_group"],
        origin_ms=origin_ms,
        decision_ms=decision_ms,
        feature_available_ms=feature_available_ms,
    )


@dataclass(frozen=True, slots=True)
class FeatureSpec:
    """Declarative specification for one H5-A causal feature."""

    name: str
    family: FeatureFamily
    value_type: str
    unit: str
    frame_ms: int
    window_description: str
    warmup_description: str
    required_sources: tuple[BarSource, ...]
    availability_rule: str
    missingness_rule: str
    zero_semantics: str
    g_source_ref: str
    parity_note: str
    h12_overlap_note: str
    incremental_info_note: str

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["required_sources"] = list(self.required_sources)
        return out


@dataclass(frozen=True, slots=True)
class H5FeatureDiagnostics:
    """Causal hygiene and window diagnostics emitted alongside H5-A features."""

    contract_version: str
    g_source_pin: str
    bars_input_total: int
    bars_excluded_future_close: int
    bars_excluded_delayed_available: int
    bars_excluded_other_asset: int
    duplicate_exact_deduped: int
    duplicate_conflicting_masked: int
    nonfinite_or_invalid_perp_masked: int
    nonfinite_or_invalid_spot_masked: int
    gap_resets: int
    completed_5m_contiguous: int
    completed_15m_contiguous: int
    completed_1h_contiguous: int
    completed_4h_contiguous: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def validate_h5_output_bounds(
    output: Any,
    *,
    max_allowed_ms: int | None = DEV_CUTOFF_MS,
) -> tuple[int, int | None]:
    """Validate an H5 feature output's schema, causality, and immutable Holdout bounds.

    Enforces that ``decision_ms``, ``feature_available_ms``, and every non-missing
    ``per_feature_available_ms`` entry are strictly ``< min(max_allowed_ms, DEV_CUTOFF_MS)``
    and ``<= decision_ms``. Rejects invented availability for missing features and rejects
    external/tampered outputs attempting to inject Holdout-or-later availability.
    """
    effective_cutoff = resolve_effective_cutoff_ms(max_allowed_ms)
    for attr in (
        "asset",
        "decision_ms",
        "features",
        "missing_flags",
        "feature_available_ms",
        "per_feature_available_ms",
    ):
        if not hasattr(output, attr):
            raise ResearchError(f"H5 output missing required attribute {attr!r}")

    asset = output.asset
    if not isinstance(asset, str) or not asset.strip():
        raise ResearchError("H5 output asset must be a non-empty string")

    decision_ms = normalize_timestamp_ms(
        output.decision_ms, time_unit="ms", name="decision_ms", max_allowed_ms=effective_cutoff
    )
    if decision_ms >= DEV_CUTOFF_MS or decision_ms >= effective_cutoff:
        raise LookaheadError(
            f"H5 output decision_ms ({decision_ms}) reaches or exceeds cutoff ({effective_cutoff})"
        )

    features = output.features
    missing_flags = output.missing_flags
    per_feature_available_ms = output.per_feature_available_ms
    if (
        not isinstance(features, Mapping)
        or not isinstance(missing_flags, Mapping)
        or not isinstance(per_feature_available_ms, Mapping)
    ):
        raise ResearchError(
            "H5 output features, missing_flags, and per_feature_available_ms must be mappings"
        )
    if tuple(features.keys()) != H5_FEATURE_NAMES:
        raise ResearchError(
            "H5FeatureOutput feature keys must match canonical H5_FEATURE_NAMES order"
        )
    if tuple(missing_flags.keys()) != H5_FEATURE_NAMES:
        raise ResearchError(
            "H5FeatureOutput missing_flags keys must match canonical H5_FEATURE_NAMES order"
        )
    if tuple(per_feature_available_ms.keys()) != H5_FEATURE_NAMES:
        raise ResearchError(
            "H5FeatureOutput per_feature_available_ms keys must match H5_FEATURE_NAMES"
        )

    included_avails: list[int] = []
    for name in H5_FEATURE_NAMES:
        val = features[name]
        flag = missing_flags[name]
        per_avail = per_feature_available_ms[name]
        if not isinstance(flag, bool):
            raise ResearchError(f"missing_flags[{name!r}] must be bool")
        if val is None:
            if not flag:
                raise ResearchError(f"Missing feature {name!r} must have missing_flags=True")
            if per_avail is not None:
                raise ResearchError(
                    f"Missing feature {name!r} must have per_feature_available_ms=None, got {per_avail!r}"
                )
        else:
            if flag:
                raise ResearchError(f"Present feature {name!r} must have missing_flags=False")
            if isinstance(val, bool) or not isinstance(val, float) or not math.isfinite(val):
                raise ResearchError(f"Feature {name!r} must be finite float, got {val!r}")
            if per_avail is None:
                raise ResearchError(
                    f"Present feature {name!r} must have integer per_feature_available_ms"
                )
            avail_ms = normalize_timestamp_ms(
                per_avail,
                time_unit="ms",
                name=f"per_feature_available_ms[{name!r}]",
                max_allowed_ms=effective_cutoff,
            )
            if avail_ms > decision_ms:
                raise LookaheadError(
                    f"H5 per_feature_available_ms[{name!r}] ({avail_ms}) > decision_ms ({decision_ms})"
                )
            if avail_ms >= DEV_CUTOFF_MS or avail_ms >= effective_cutoff:
                raise LookaheadError(
                    f"H5 per_feature_available_ms[{name!r}] ({avail_ms}) reaches or exceeds cutoff ({effective_cutoff})"
                )
            included_avails.append(avail_ms)

    raw_feat_avail = output.feature_available_ms
    if not included_avails:
        if raw_feat_avail is not None:
            raise ResearchError(
                f"H5 feature_available_ms must be None when all features are missing, got {raw_feat_avail!r}"
            )
        return decision_ms, None

    if raw_feat_avail is None:
        raise ResearchError("H5 feature_available_ms cannot be None when features are present")
    feat_avail_ms = normalize_timestamp_ms(
        raw_feat_avail,
        time_unit="ms",
        name="feature_available_ms",
        max_allowed_ms=effective_cutoff,
    )
    if feat_avail_ms > decision_ms:
        raise LookaheadError(
            f"H5 feature_available_ms ({feat_avail_ms}) > decision_ms ({decision_ms})"
        )
    if feat_avail_ms >= DEV_CUTOFF_MS or feat_avail_ms >= effective_cutoff:
        raise LookaheadError(
            f"H5 feature_available_ms ({feat_avail_ms}) reaches or exceeds cutoff ({effective_cutoff})"
        )
    expected_max_avail = max(included_avails)
    if feat_avail_ms != expected_max_avail:
        raise ResearchError(
            f"H5 feature_available_ms ({feat_avail_ms}) must equal max per_feature_available_ms "
            f"({expected_max_avail})"
        )
    return decision_ms, feat_avail_ms


@dataclass(frozen=True, slots=True)
class H5FeatureOutput:
    """Immutable H5-A causal feature payload for one ``(asset, decision_ms)`` point."""

    asset: str
    decision_ms: int
    features: Mapping[str, float | None]
    missing_flags: Mapping[str, bool]
    feature_available_ms: int | None
    per_feature_available_ms: Mapping[str, int | None]
    config_digest: str
    diagnostics: H5FeatureDiagnostics

    def __post_init__(self) -> None:
        validate_h5_output_bounds(self, max_allowed_ms=DEV_CUTOFF_MS)
        object.__setattr__(self, "features", MappingProxyType(dict(self.features)))
        object.__setattr__(self, "missing_flags", MappingProxyType(dict(self.missing_flags)))
        object.__setattr__(
            self,
            "per_feature_available_ms",
            MappingProxyType(dict(self.per_feature_available_ms)),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "asset": self.asset,
            "decision_ms": self.decision_ms,
            "features": dict(self.features),
            "missing_flags": dict(self.missing_flags),
            "feature_available_ms": self.feature_available_ms,
            "per_feature_available_ms": dict(self.per_feature_available_ms),
            "config_digest": self.config_digest,
            "diagnostics": self.diagnostics.as_dict(),
        }


def build_feature_manifest(config: H5FeatureConfig | None = None) -> tuple[FeatureSpec, ...]:
    """Return the canonical ordered H5-A feature manifest bound to ``config``."""
    c = config or H5FeatureConfig()
    min_4h_ema_slope = max(c.ema_4h_period + c.ema_4h_slope_lookback, c.atr_4h_period + 1)
    min_4h_stretch = max(c.ema_4h_period, c.atr_4h_period + 1)
    min_1h_ema_slope = max(c.ema_1h_period + c.ema_1h_slope_lookback, c.atr_1h_period + 1)
    min_1h_comp = max(
        c.ema_1h_period,
        c.atr_1h_period + 1,
        c.rv_long_1h_period + 1,
        c.bb_1h_period + c.bb_rank_1h_window - 1,
    )
    min_15m_pause_range = max(c.pause_15m_bars, c.atr_15m_period + 1)
    min_15m_pause_qvol = max(c.pause_15m_bars, c.qvol_15m_median_period)
    min_15m_basis_delta = c.impulse_15m_bars + c.pause_15m_bars

    return (
        FeatureSpec(
            name="g_t_er_4h",
            family="G-T",
            value_type="float | None",
            unit="ratio [0, 1]",
            frame_ms=c.frame_4h_ms,
            window_description=f"Trailing {c.er_4h_period} completed 4h bar changes ({c.er_4h_period + 1} closes).",
            warmup_description=f"Requires >= {c.er_4h_period + 1} contiguous completed 4h perp bars.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the included trailing 4h closes (<= decision_ms).",
            missingness_rule="None / missing=True during warmup or after a perp gap reset.",
            zero_semantics="0.0 (missing=False) when net 4h displacement is zero or price path is completely flat.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms._kaufman_er",
            parity_note="Exact mathematical parity with pinned G-T _kaufman_er.",
            h12_overlap_note="H12 uses 12h net macro return without path smoothness; distinct from 48h path efficiency.",
            incremental_info_note="Distinguishes persistent directional trend from choppy swings of similar net return.",
        ),
        FeatureSpec(
            name="g_t_ema_slope_4h_atr",
            family="G-T",
            value_type="float | None",
            unit="ATR_4h multiples (signed)",
            frame_ms=c.frame_4h_ms,
            window_description=(
                f"EMA({c.ema_4h_period}) slope over {c.ema_4h_slope_lookback} completed 4h bars "
                f"divided by Wilder ATR({c.atr_4h_period}) on completed 4h perp bars."
            ),
            warmup_description=f"Requires >= {min_4h_ema_slope} contiguous completed 4h perp bars and ATR_4h > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the contiguous completed 4h series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if ATR_4h == 0.",
            zero_semantics="0.0 (missing=False) when EMA_4h is unchanged over the lookback with ATR_4h > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GTStateMachine._evaluate_4h_regime",
            parity_note=(
                "Uses exact pinned _ema and _wilder_atr; normalized by ATR_4h for scale invariance "
                "(preserves exact sign of G-T slope4 without hard direction gating)."
            ),
            h12_overlap_note="Overlaps directionally with H12 12h macro trend, but operates on smoothed 80h EMA drift.",
            incremental_info_note="Measures multi-day trend drift strength normalized by macro volatility.",
        ),
        FeatureSpec(
            name="g_t_ema_stretch_4h_atr",
            family="G-T",
            value_type="float | None",
            unit="ATR_4h multiples (signed)",
            frame_ms=c.frame_4h_ms,
            window_description=(
                f"(close_4h - EMA({c.ema_4h_period})) / Wilder ATR({c.atr_4h_period}) on completed 4h perp bars."
            ),
            warmup_description=f"Requires >= {min_4h_stretch} contiguous completed 4h perp bars and ATR_4h > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the contiguous completed 4h series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if ATR_4h == 0.",
            zero_semantics="0.0 (missing=False) when latest 4h close equals EMA_4h with ATR_4h > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GTStateMachine._evaluate_4h_regime",
            parity_note=(
                "Exact parity with pinned G-T stretch up to direction sign "
                "(direction * g_t_ema_stretch_4h_atr == G-T stretch; signed so no thresholded direction gate is needed)."
            ),
            h12_overlap_note="H12 measures distance to the recent 1h recovery anchor, not macro 4h EMA extension.",
            incremental_info_note="Separates freshly emerging moves from macro-overextended late-cycle entries.",
        ),
        FeatureSpec(
            name="g_t_ema_slope_1h_atr",
            family="G-T",
            value_type="float | None",
            unit="ATR_1h multiples (signed)",
            frame_ms=c.frame_1h_ms,
            window_description=(
                f"EMA({c.ema_1h_period}) slope over {c.ema_1h_slope_lookback} completed 1h bars "
                f"divided by Wilder ATR({c.atr_1h_period}) on completed 1h perp bars."
            ),
            warmup_description=f"Requires >= {min_1h_ema_slope} contiguous completed 1h perp bars and ATR_1h > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the contiguous completed 1h series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if ATR_1h == 0.",
            zero_semantics="0.0 (missing=False) when EMA_1h is unchanged over the lookback with ATR_1h > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GTStateMachine._evaluate_1h_alignment",
            parity_note="Exact pinned _ema and _wilder_atr; normalized by ATR_1h (exact sign parity with G-T slope1).",
            h12_overlap_note="Bridges H12 12h macro return and 1h pullback anchor with smoothed 20h intermediate drift.",
            incremental_info_note="Indicates whether intermediate 1h regime aligns with or opposes the recovery.",
        ),
        FeatureSpec(
            name="g_t_shock_tr_ratio_4h",
            family="G-T",
            value_type="float | None",
            unit="ATR_4h multiples (>= 0)",
            frame_ms=c.frame_4h_ms,
            window_description=(
                f"TrueRange(prev_4h, last_4h) / Wilder ATR({c.atr_4h_period}) on completed 4h perp bars."
            ),
            warmup_description=f"Requires >= {c.atr_4h_period + 1} contiguous completed 4h perp bars and ATR_4h > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the contiguous completed 4h series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if ATR_4h == 0.",
            zero_semantics="0.0 (missing=False) when latest 4h true range is zero while trailing ATR_4h > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms._true_range / GT & GV shock gate",
            parity_note="Exact mathematical parity with pinned G-T and G-V tr4 / atr4 shock metric.",
            h12_overlap_note="H12 carries smoothed trailing volatility; this isolates single-bar 4h range/gap shocks.",
            incremental_info_note="Flags acute tail-shock bars where immediate entry or tight stops may face elevated whipsaw.",
        ),
        FeatureSpec(
            name="g_t_pause_range_rel_15m",
            family="G-T",
            value_type="float | None",
            unit="ATR_15m multiples (>= 0)",
            frame_ms=c.frame_15m_ms,
            window_description=(
                f"Mean high-low range of last {c.pause_15m_bars} completed 15m perp bars "
                f"divided by Wilder ATR({c.atr_15m_period}) on completed 15m perp bars."
            ),
            warmup_description=f"Requires >= {min_15m_pause_range} contiguous completed 15m perp bars and ATR_15m > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the contiguous completed 15m series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if ATR_15m == 0.",
            zero_semantics="0.0 (missing=False) when all bars in the pause window have zero range while ATR_15m > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GTStateMachine._try_arm_pause",
            parity_note="Exact mathematical parity with pinned G-T mean_pause_range / atr_15m.",
            h12_overlap_note="Distinct from H12 1h pullback depth and volatility level; measures 1h intrabar range cooling.",
            incremental_info_note="Quantifies whether price action immediately before decision is orderly/decongested vs erratic.",
        ),
        FeatureSpec(
            name="g_t_pause_qvol_rel_15m",
            family="G-T",
            value_type="float | None",
            unit="ratio (>= 0)",
            frame_ms=c.frame_15m_ms,
            window_description=(
                f"Mean perp quote_volume over last {c.pause_15m_bars} completed 15m bars "
                f"divided by trailing median over last {c.qvol_15m_median_period} completed 15m bars."
            ),
            warmup_description=f"Requires >= {min_15m_pause_qvol} contiguous completed 15m perp bars and median > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the trailing 15m median/pause window (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if median quote_volume == 0.",
            zero_semantics="0.0 (missing=False) when pause window quote_volume sums to zero while trailing median > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GTStateMachine._try_arm_pause",
            parity_note="Exact mathematical parity with pinned G-T mean_pause_qvol / med_qvol.",
            h12_overlap_note="H12 tracks spot relative participation and liquidity level; this tracks perp pause turnover cooling.",
            incremental_info_note="Distinguishes low-turnover orderly pullbacks from high-turnover distribution or panic.",
        ),
        FeatureSpec(
            name="g_t_basis_15m_bps",
            family="G-T",
            value_type="float | None",
            unit="bps (signed)",
            frame_ms=c.frame_15m_ms,
            window_description="Latest completed 15m bar perp-spot close basis: 10000 * (perp_close - spot_close) / spot_close.",
            warmup_description="Requires >= 1 completed 15m bar with complete perp and spot constituents.",
            required_sources=("perp", "spot"),
            availability_rule="Max(perp, spot) available_ms of the latest completed 15m bar (<= decision_ms).",
            missingness_rule="None / missing=True when no completed 15m bar exists or spot is incomplete/missing.",
            zero_semantics="0.0 (missing=False) when perp_close == spot_close on the completed 15m bar.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms._basis_bps",
            parity_note="Exact mathematical parity with pinned G-T _basis_bps on completed 15m bars.",
            h12_overlap_note="Not in H12 baseline (H12 uses spot price acceptance vs frozen anchor, not perp-spot basis level).",
            incremental_info_note="Captures contemporaneous perpetual crowding/discount relative to underlying spot.",
        ),
        FeatureSpec(
            name="g_t_basis_delta_15m_bps",
            family="G-T",
            value_type="float | None",
            unit="bps (signed)",
            frame_ms=c.frame_15m_ms,
            window_description=(
                f"Latest 15m basis minus mean 15m basis across the preceding {c.impulse_15m_bars}-bar impulse "
                f"window offset by {c.pause_15m_bars} pause bars."
            ),
            warmup_description=(
                f"Requires >= {min_15m_basis_delta} contiguous completed 15m bars with complete spot on latest bar and impulse window."
            ),
            required_sources=("perp", "spot"),
            availability_rule="Max(perp, spot) available_ms across latest 15m bar and impulse window (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if spot is incomplete on required bars.",
            zero_semantics="0.0 (missing=False) when current basis equals impulse-window mean basis.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GTStateMachine._try_arm_pause",
            parity_note="Exact mathematical parity with pinned G-T (curr_basis - imp_basis_mean) without direction gate.",
            h12_overlap_note="Absent from H12 baseline; captures basis change between impulse and pre-decision pause.",
            incremental_info_note="Measures whether leveraged crowding expanded or decompressed before decision time.",
        ),
        FeatureSpec(
            name="g_v_rv_ratio_1h",
            family="G-V",
            value_type="float | None",
            unit="ratio (>= 0)",
            frame_ms=c.frame_1h_ms,
            window_description=(
                f"Sample std of {c.rv_short_1h_period} trailing 1h log returns divided by "
                f"sample std of {c.rv_long_1h_period} trailing 1h log returns."
            ),
            warmup_description=f"Requires >= {c.rv_long_1h_period + 1} contiguous completed 1h perp bars and rv_long > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the trailing rv_long_1h_period + 1 completed 1h bars (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if long-window realized vol == 0.",
            zero_semantics="0.0 (missing=False) when short-window realized vol is 0 while long-window realized vol > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms._realized_vol_float / GVStateMachine._update_1h_compression_state",
            parity_note=(
                "Exact parity with pinned G-V rv_short / rv_long when rv_long > 0. Intentional difference: "
                "emits None (missing=True) rather than G-V's 999.0 gate sentinel when rv_long == 0."
            ),
            h12_overlap_note="H12 carries single-horizon volatility; this captures multi-horizon (6h vs 60h) compression ratio.",
            incremental_info_note="Identifies short-horizon volatility contraction relative to the multi-day baseline.",
        ),
        FeatureSpec(
            name="g_v_bb_width_rank_1h",
            family="G-V",
            value_type="float | None",
            unit="percentile rank (0, 1]",
            frame_ms=c.frame_1h_ms,
            window_description=(
                f"Trailing {c.bb_rank_1h_window}-bar empirical percentile rank (count <= curr / window) "
                f"of {c.bb_1h_period}-bar 1h Bollinger Band width (4 * pop_std / mean)."
            ),
            warmup_description=f"Requires >= {c.bb_1h_period + c.bb_rank_1h_window - 1} contiguous completed 1h perp bars.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the trailing BB width + rank window (<= decision_ms).",
            missingness_rule="None / missing=True during warmup or after a perp gap reset.",
            zero_semantics="Minimum possible valid value is 1/window (> 0); never 0 when present.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms._bb_width_series / _percentile_rank_last",
            parity_note="Exact mathematical parity with pinned G-V Bollinger width series and trailing percentile rank.",
            h12_overlap_note="Nonparametric trailing volatility-squeeze quantile absent from H12 baseline.",
            incremental_info_note="Places current 1h dispersion in its own trailing 60h distribution (strictly causal, non-centered).",
        ),
        FeatureSpec(
            name="g_v_coil_ema_dist_1h_atr",
            family="G-V",
            value_type="float | None",
            unit="ATR_1h multiples (>= 0)",
            frame_ms=c.frame_1h_ms,
            window_description=(
                f"abs(close_1h - EMA({c.ema_1h_period})) / Wilder ATR({c.atr_1h_period}) on completed 1h perp bars."
            ),
            warmup_description=(
                f"Requires >= {max(c.ema_1h_period, c.atr_1h_period + 1)} contiguous completed 1h perp bars and ATR_1h > 0."
            ),
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the contiguous completed 1h series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if ATR_1h == 0.",
            zero_semantics="0.0 (missing=False) when latest 1h close equals EMA_1h with ATR_1h > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GVStateMachine._update_1h_compression_state",
            parity_note="Exact parity with pinned G-V equilibrium coil distance ratio.",
            h12_overlap_note="H12 measures distance to a frozen recovery anchor; this measures unsigned coil proximity to 1h EMA.",
            incremental_info_note="Distinguishes balanced mean-coiled states from displaced breakout/pullback states.",
        ),
        FeatureSpec(
            name="g_v_comp_streak_1h",
            family="G-V",
            value_type="float | None",
            unit="1h_bars (>= 0)",
            frame_ms=c.frame_1h_ms,
            window_description=(
                f"Consecutive trailing completed 1h bars satisfying "
                f"(rv_ratio <= {c.comp_rv_ratio_max} or bb_rank <= {c.comp_bb_rank_max}) "
                f"and coil_dist <= {c.coil_ema_max_atr_1h}."
            ),
            warmup_description=f"Requires >= {min_1h_comp} contiguous completed 1h perp bars and ATR_1h > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the contiguous completed 1h series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if latest ATR_1h == 0.",
            zero_semantics="0.0 (missing=False) when warmed up and the latest 1h bar is not in compression.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GVStateMachine._update_1h_compression_state",
            parity_note=(
                "Exact parity with pinned G-V _comp_streak_1h on uninterrupted market history. "
                "Intentional difference: stateless with respect to trades/cooldowns/recompression latches "
                "so features never depend on holdings or prior G triggers."
            ),
            h12_overlap_note="Completely absent from H12 baseline.",
            incremental_info_note="Captures persistence/duration of volatility compression prior to the decision.",
        ),
        FeatureSpec(
            name="g_v_box_width_15m_atr_1h",
            family="G-V",
            value_type="float | None",
            unit="ATR_1h multiples (>= 0)",
            frame_ms=c.frame_15m_ms,
            window_description=(
                f"(max(high_15m) - min(low_15m)) over trailing {c.box_15m_bars} completed 15m perp bars "
                f"divided by Wilder ATR({c.atr_1h_period}) on completed 1h perp bars."
            ),
            warmup_description=(
                f"Requires >= {c.box_15m_bars} contiguous completed 15m bars, "
                f">= {c.atr_1h_period + 1} contiguous completed 1h bars, and ATR_1h > 0."
            ),
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the 15m box window and contiguous 1h series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if ATR_1h == 0.",
            zero_semantics="0.0 (missing=False) when all 15m bars in the 4h box are flat while ATR_1h > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GVStateMachine._build_box_from_15m",
            parity_note="Exact mathematical parity with pinned G-V perp box width normalized by ATR_1h.",
            h12_overlap_note="H12 measures 1h pullback depth; this measures 4h multi-bar structural range containment.",
            incremental_info_note="Quantifies tightness of the pre-decision 4h price box relative to hourly volatility.",
        ),
        FeatureSpec(
            name="g_v_expand_range_15m_atr",
            family="G-V",
            value_type="float | None",
            unit="ATR_15m multiples (>= 0)",
            frame_ms=c.frame_15m_ms,
            window_description=(
                f"Latest completed 15m perp bar range (high - low) divided by "
                f"Wilder ATR({c.atr_15m_period}) on completed 15m perp bars."
            ),
            warmup_description=f"Requires >= {c.atr_15m_period + 1} contiguous completed 15m perp bars and ATR_15m > 0.",
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the contiguous completed 15m series (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, or if ATR_15m == 0.",
            zero_semantics="0.0 (missing=False) when latest 15m bar has high == low while ATR_15m > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GVStateMachine._check_15m_expansion",
            parity_note="Exact mathematical parity with pinned G-V (perp.high - perp.low) / atr_15m.",
            h12_overlap_note="Contrasts immediate 15m impulse range against 3.5h ATR_15m; finer than H12 1h volatility.",
            incremental_info_note="Captures whether volatility is already expanding at the decision bar (relevant to immediate vs wait plans).",
        ),
        FeatureSpec(
            name="g_v_ticket_rel_15m",
            family="G-V",
            value_type="float | None",
            unit="ratio (>= 0)",
            frame_ms=c.frame_15m_ms,
            window_description=(
                f"Latest completed 15m perp average ticket (quote_volume / trade_count) divided by "
                f"trailing median over last {c.ticket_15m_median_period} completed 15m bars (zero TBI)."
            ),
            warmup_description=(
                f"Requires >= {c.ticket_15m_median_period} contiguous completed 15m perp bars "
                "with trade_count > 0 on all bars in window and median ticket > 0."
            ),
            required_sources=("perp",),
            availability_rule="Max perp available_ms across the trailing ticket_15m_median_period 15m bars (<= decision_ms).",
            missingness_rule="None / missing=True during warmup, after perp gap, if any window bar has trade_count <= 0, or if median == 0.",
            zero_semantics="0.0 (missing=False) when latest bar has quote_volume == 0 (with trade_count > 0) and median > 0.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GVStateMachine._check_15m_expansion",
            parity_note="Exact mathematical parity with pinned G-V average ticket expansion ratio (zero taker-buy imbalance).",
            h12_overlap_note="H12 tracks aggregate volume/liquidity; average ticket size is an independent microstructure participation metric.",
            incremental_info_note="Indicates whether recent 15m activity reflects larger average order sizes vs fragmented retail prints.",
        ),
        FeatureSpec(
            name="g_v_perp_spot_ret_diff_15m_bps",
            family="G-V",
            value_type="float | None",
            unit="bps (signed)",
            frame_ms=c.frame_15m_ms,
            window_description=(
                "Latest completed 15m perp open-to-close return minus spot open-to-close return, in bps: "
                "10000 * ((perp_c - perp_o) / perp_o - (spot_c - spot_o) / spot_o)."
            ),
            warmup_description="Requires >= 1 completed 15m bar with complete perp and spot constituents.",
            required_sources=("perp", "spot"),
            availability_rule="Max(perp, spot) available_ms of the latest completed 15m bar (<= decision_ms).",
            missingness_rule="None / missing=True when no completed 15m bar exists or spot is incomplete/missing.",
            zero_semantics="0.0 (missing=False) when perp and spot 15m bar returns are identical.",
            g_source_ref=f"{G_SOURCE_PIN_COMMIT}:s2_g_mechanisms.GVStateMachine._check_15m_expansion",
            parity_note=(
                "Exact parity with pinned G-V (perp_ret - spot_ret) scaled by 10000 to bps "
                "(signed without G-V's thresholded direction multiplier)."
            ),
            h12_overlap_note="Complements H12 spot acceptance vs frozen anchor with short-horizon perp-vs-spot return leadership.",
            incremental_info_note="Flags perp-led expansion divergence vs spot-backed price movement immediately prior to decision.",
        ),
    )


def manifest_as_dict(config: H5FeatureConfig | None = None) -> dict[str, Any]:
    """Serialize the complete H5-A manifest, provenance pins, and config digest."""
    c = config or H5FeatureConfig()
    specs = build_feature_manifest(c)
    return {
        "contract_version": H5_CONTRACT_VERSION,
        "h12_row_contract_version": H12_ROW_CONTRACT_VERSION,
        "base_commit": H5_BASE_COMMIT,
        "g_source_pin": {
            "commit": G_SOURCE_PIN_COMMIT,
            "branch": G_SOURCE_PIN_BRANCH,
            "files": list(G_SOURCE_PIN_FILES),
            "historical_result_claimed": False,
        },
        "config_digest": c.digest(),
        "feature_count": len(specs),
        "feature_names": [s.name for s in specs],
        "efficacy_claim": "NONE_H5A_CAUSAL_DESIGN_ONLY",
        "optional_dependency_status": "OPTIONAL_CONTEXT_NOT_PILOT_DEPENDENCY",
        "features": [s.as_dict() for s in specs],
    }
