"""Additive pure-stdlib StrategyPluginV2 ABI for multi-timeframe, cross-asset strategies.

Zero third-party dependencies, zero network/filesystem/clock I/O, zero imports
from quant_research, quant_agent_bridge, or quant_transport. Preserves V1
strategy_contracts.py public signatures and frozen B2 kernels unchanged.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from .strategy_contracts import (
    ALL_ALLOWED_FRAMES,
    ALLOWED_CADENCES,
    ALLOWED_DERIVED_FRAME_SET,
    ALLOWED_RAW_FRAME_SET,
    FRAME_WIDTH_MS,
    GOVERNANCE_CEILINGS,
    DataRequirements,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategyIdentity,
    StrategyProtocol,
    canonical_encode,
    canonical_sha256,
    freeze_value,
    is_aligned_cadence_time,
    require_contract,
    require_exact_int,
    require_sha256,
    require_strategy_id,
    require_symbol,
    require_version,
)

DATA_REQUIREMENTS_V2_SCHEMA = "QUANT_STRATEGY_DATA_REQUIREMENTS_V2"
CROSS_ASSET_FRAME_V2_SCHEMA = "QUANT_CROSS_ASSET_FRAME_V2"
POSITION_LIFECYCLE_V2_SCHEMA = "QUANT_POSITION_LIFECYCLE_VIEW_V2"
MODEL_ARTIFACT_V2_SCHEMA = "QUANT_MODEL_ARTIFACT_V2"
STRATEGY_STATE_V2_SCHEMA = "QUANT_STRATEGY_STATE_V2"
STRATEGY_DECISION_V2_SCHEMA = "QUANT_STRATEGY_DECISION_V2"
STRATEGY_SPEC_V2_SCHEMA = "QUANT_STRATEGY_SPEC_V2"

DECISION_KINDS: frozenset[str] = frozenset(
    {"ENTRY_INTENT", "EXIT_INTENT", "MODIFY_STOP_INTENT", "DEFER", "NO_ACTION"}
)
EXECUTION_PROFILES: frozenset[str] = frozenset({"TAKER", "POST_ONLY_TTL", "HYBRID"})
MODEL_ARTIFACT_KINDS: frozenset[str] = frozenset(
    {"LINEAR_RIDGE", "L2_LOGISTIC", "THRESHOLD_TABLE"}
)
MISSING_VALUE_POLICIES: frozenset[str] = frozenset({"FALLBACK_TO_PARENT", "FAIL_CLOSED"})
THRESHOLD_OPS: frozenset[str] = frozenset({"gt", "ge", "lt", "le", "eq"})

EPISODE_ID_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
POLICY_KIND_RE = re.compile(r"\A[A-Z][A-Z0-9_]{1,63}\Z")
ARTIFACT_ID_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
DECIMAL_STR_RE = re.compile(r"\A[+-]?[0-9]{1,36}(?:\.[0-9]{1,24})?\Z")

ZERO = Decimal("0")
ONE = Decimal("1")
_SIGMOID_CLAMP = Decimal("50")
_QUANT_12 = Decimal("0.000000000001")


def parse_strict_decimal(
    value: object,
    field_name: str,
    *,
    allow_none: bool = False,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal | None:
    """Strictly parse a finite Decimal; rejects binary floats and booleans."""
    if value is None:
        if allow_none:
            return None
        raise StrategyContractError("MISSING_DECIMAL", field_name)
    value_type = type(value)
    if value_type is bool:
        raise StrategyContractError("BOOLEAN_AS_DECIMAL", field_name)
    if isinstance(value, float):
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", field_name)
    if isinstance(value, Decimal):
        result = value
    elif value_type is int:
        result = Decimal(value)
    elif value_type is str:
        if DECIMAL_STR_RE.fullmatch(value) is None:
            raise StrategyContractError("INVALID_DECIMAL_STRING", field_name)
        try:
            result = Decimal(value)
        except InvalidOperation:
            raise StrategyContractError("INVALID_DECIMAL_STRING", field_name) from None
    else:
        raise StrategyContractError("UNSUPPORTED_DECIMAL_TYPE", f"{field_name}:{value_type.__name__}")
    if not result.is_finite():
        raise StrategyContractError("NON_FINITE_DECIMAL", field_name)
    if positive and result <= ZERO:
        raise StrategyContractError("NON_POSITIVE_DECIMAL", field_name)
    if nonnegative and result < ZERO:
        raise StrategyContractError("NEGATIVE_DECIMAL", field_name)
    return result


def format_canonical_decimal(value: Decimal | None) -> str | None:
    """Render finite Decimal in fixed-point canonical form without trailing zeros."""
    if value is None:
        return None
    if not isinstance(value, Decimal) or not value.is_finite():
        raise StrategyContractError("NON_FINITE_DECIMAL", repr(value))
    if value == ZERO:
        return "0"
    rendered = format(value, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def require_episode_id_v2(value: object, field_name: str = "episode_id") -> str:
    if (
        type(value) is not str
        or EPISODE_ID_RE.fullmatch(value) is None
        or ".." in value
    ):
        raise StrategyContractError("INVALID_EPISODE_ID", field_name)
    return value


def _reject_floats_deep(value: object, path: str = "root") -> None:
    """Recursively ensure no binary float exists in containers or bar/context objects."""
    if value is None or type(value) in (bool, int, str):
        return
    if isinstance(value, float):
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", path)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise StrategyContractError("NON_FINITE_DECIMAL", path)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", path)
            _reject_floats_deep(item, f"{path}.{key}")
        return
    if isinstance(value, (tuple, list)):
        for idx, item in enumerate(value):
            _reject_floats_deep(item, f"{path}[{idx}]")
        return
    # Inspect dataclass / slot objects commonly carrying OHLCV or funding/OI points.
    attrs = getattr(value, "__slots__", None)
    if attrs is not None:
        names = (attrs,) if isinstance(attrs, str) else attrs
        for name in names:
            if hasattr(value, name):
                _reject_floats_deep(getattr(value, name), f"{path}.{name}")
        return
    raw_dict = getattr(value, "__dict__", None)
    if isinstance(raw_dict, Mapping):
        for name, item in raw_dict.items():
            _reject_floats_deep(item, f"{path}.{name}")
        return


def _bar_end_ms(bar: object) -> int | None:
    if isinstance(bar, Mapping):
        raw = bar.get("end_ms", bar.get("close_ms"))
    else:
        raw = getattr(bar, "end_ms", getattr(bar, "close_ms", None))
    return raw if type(raw) is int else None


def _bar_close_decimal(bar: object) -> Decimal:
    raw = bar.get("close") if isinstance(bar, Mapping) else getattr(bar, "close", None)
    val = parse_strict_decimal(raw, "bar.close", positive=True)
    assert val is not None
    return val


def _point_available_ms(point: object) -> int | None:
    if isinstance(point, Mapping):
        for key in (
            "available_ms",
            "observed_ms",
            "received_venue_upper_ms",
            "source_event_ms",
            "event_ms",
            "source_ms",
            "timestamp_ms",
        ):
            raw = point.get(key)
            if type(raw) is int and raw > 0:
                return raw
        return None
    for key in (
        "available_ms",
        "observed_ms",
        "received_venue_upper_ms",
        "source_event_ms",
        "event_ms",
        "source_ms",
        "timestamp_ms",
    ):
        raw = getattr(point, key, None)
        if type(raw) is int and raw > 0:
            return raw
    return None


def _freeze_element(item: object) -> Any:
    """Freeze nested dict/list elements while preserving already-immutable typed objects."""
    if isinstance(item, (Mapping, list, tuple)):
        return freeze_value(item)
    return item


@dataclass(frozen=True, slots=True)
class DataRequirementsV2:
    """Dual-clock MTF and cross-asset data requirements declaration."""

    symbols: tuple[str, ...]
    raw_frames: tuple[str, ...]
    warmup_bars: Mapping[str, int]
    primary_entry_cadence: str
    active_position_cadence: str
    derived_frames: tuple[str, ...] = ()
    cadence_offset_ms: int = 0
    requires_funding: bool = False
    min_funding_points: int = 0
    requires_oi: bool = False
    requires_oi_unit_cert: bool = False
    min_oi_points: int = 0
    requires_mark: bool = False
    requires_quote: bool = False
    requires_premium: bool = False
    requires_realized_vol: bool = False
    schema_version: str = field(default=DATA_REQUIREMENTS_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        if isinstance(self.symbols, str) or not isinstance(self.symbols, Sequence):
            raise StrategyContractError("INVALID_SYMBOLS", "sequence required")
        syms = tuple(require_symbol(sym) for sym in self.symbols)
        require_contract(len(syms) > 0 and len(set(syms)) == len(syms), "INVALID_SYMBOLS")
        object.__setattr__(self, "symbols", syms)

        if isinstance(self.raw_frames, str) or not isinstance(self.raw_frames, Sequence):
            raise StrategyContractError("INVALID_RAW_FRAMES", "sequence required")
        raws = tuple(self.raw_frames)
        require_contract(
            len(raws) > 0
            and len(set(raws)) == len(raws)
            and all(type(frame) is str and frame in ALLOWED_RAW_FRAME_SET for frame in raws),
            "INVALID_RAW_FRAMES",
        )
        object.__setattr__(self, "raw_frames", raws)

        if isinstance(self.derived_frames, str) or not isinstance(self.derived_frames, Sequence):
            raise StrategyContractError("INVALID_DERIVED_FRAMES", "sequence required")
        derived = tuple(self.derived_frames)
        require_contract(
            len(set(derived)) == len(derived)
            and all(type(frame) is str and frame in ALLOWED_DERIVED_FRAME_SET for frame in derived),
            "INVALID_DERIVED_FRAMES",
        )
        if "1w" in derived:
            require_contract("1d" in raws, "WEEKLY_REQUIRES_1D_RAW_FRAME")
        object.__setattr__(self, "derived_frames", derived)

        require_contract(isinstance(self.warmup_bars, Mapping), "INVALID_WARMUP_BARS")
        declared = set(raws) | set(derived)
        warmup_clean: dict[str, int] = {}
        for frame, count in sorted(self.warmup_bars.items()):
            require_contract(type(frame) is str and frame in declared, "UNDECLARED_WARMUP_FRAME")
            warmup_clean[frame] = require_exact_int(
                count, f"warmup_bars[{frame}]", minimum=1, maximum=100_000
            )
        require_contract(set(warmup_clean) == declared, "INCOMPLETE_WARMUP_DECLARATION")
        if "1w" in derived:
            require_contract(warmup_clean["1d"] >= warmup_clean["1w"] * 7, "WEEKLY_DAILY_WARMUP_MISMATCH")
        object.__setattr__(self, "warmup_bars", MappingProxyType(warmup_clean))

        for cadence_field in ("primary_entry_cadence", "active_position_cadence"):
            cadence = getattr(self, cadence_field)
            require_contract(
                type(cadence) is str and cadence in ALLOWED_CADENCES,
                "INVALID_CADENCE",
                cadence_field,
            )
        offset = require_exact_int(self.cadence_offset_ms, "cadence_offset_ms", minimum=0)
        if self.primary_entry_cadence == "EVERY_CYCLE":
            require_contract(offset == 0, "INVALID_CADENCE_OFFSET")
        else:
            require_contract(offset < FRAME_WIDTH_MS[self.primary_entry_cadence], "INVALID_CADENCE_OFFSET")

        for flag in (
            "requires_funding",
            "requires_oi",
            "requires_oi_unit_cert",
            "requires_mark",
            "requires_quote",
            "requires_premium",
            "requires_realized_vol",
        ):
            require_contract(type(getattr(self, flag)) is bool, "INVALID_BOOLEAN", flag)

        min_f = require_exact_int(self.min_funding_points, "min_funding_points", minimum=0, maximum=10_000)
        require_contract(
            (self.requires_funding and min_f >= 1) or (not self.requires_funding and min_f == 0),
            "INVALID_FUNDING_REQUIREMENT",
        )
        min_oi = require_exact_int(self.min_oi_points, "min_oi_points", minimum=0, maximum=10_000)
        require_contract(
            (self.requires_oi and min_oi >= 1) or (not self.requires_oi and min_oi == 0),
            "INVALID_OI_REQUIREMENT",
        )
        if not self.requires_oi:
            require_contract(not self.requires_oi_unit_cert, "INVALID_OI_REQUIREMENT")

    def accepts_entry_time(self, timestamp_ms: int) -> bool:
        return is_aligned_cadence_time(timestamp_ms, self.primary_entry_cadence, self.cadence_offset_ms)

    def accepts_active_position_time(self, timestamp_ms: int) -> bool:
        offset = 0
        if self.active_position_cadence != "EVERY_CYCLE":
            offset = self.cadence_offset_ms % FRAME_WIDTH_MS[self.active_position_cadence]
        return is_aligned_cadence_time(timestamp_ms, self.active_position_cadence, offset)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "symbols": list(self.symbols),
            "raw_frames": list(self.raw_frames),
            "derived_frames": list(self.derived_frames),
            "warmup_bars": dict(self.warmup_bars),
            "primary_entry_cadence": self.primary_entry_cadence,
            "active_position_cadence": self.active_position_cadence,
            "cadence_offset_ms": self.cadence_offset_ms,
            "requires_funding": self.requires_funding,
            "min_funding_points": self.min_funding_points,
            "requires_oi": self.requires_oi,
            "requires_oi_unit_cert": self.requires_oi_unit_cert,
            "min_oi_points": self.min_oi_points,
            "requires_mark": self.requires_mark,
            "requires_quote": self.requires_quote,
            "requires_premium": self.requires_premium,
            "requires_realized_vol": self.requires_realized_vol,
        }

    @property
    def requirements_sha256(self) -> str:
        return canonical_sha256(self.to_canonical_dict())

    @classmethod
    def from_v1(cls, req: DataRequirements) -> DataRequirementsV2:
        return cls(
            symbols=req.symbols,
            raw_frames=req.raw_frames,
            derived_frames=req.derived_frames,
            warmup_bars=dict(req.warmup_bars),
            primary_entry_cadence=req.decision_cadence,
            active_position_cadence=req.decision_cadence,
            cadence_offset_ms=req.cadence_offset_ms,
            requires_funding=req.requires_funding,
            min_funding_points=req.min_funding_points,
            requires_oi=req.requires_oi,
            requires_oi_unit_cert=req.requires_oi_unit_cert,
            min_oi_points=req.min_oi_points,
            requires_mark=req.requires_fast_context,
            requires_quote=req.requires_fast_context,
        )


@dataclass(frozen=True, slots=True)
class BarV2:
    """Pure-Decimal causal OHLCV bar for StrategyPluginV2 frames."""

    open_ms: int
    end_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({"finality": "COMPLETE"}))

    def __post_init__(self) -> None:
        require_exact_int(self.open_ms, "open_ms", minimum=0)
        require_exact_int(self.end_ms, "end_ms", minimum=1)
        require_contract(self.end_ms > self.open_ms, "INVALID_BAR_WINDOW")
        o = parse_strict_decimal(self.open, "open", positive=True)
        h = parse_strict_decimal(self.high, "high", positive=True)
        low_p = parse_strict_decimal(self.low, "low", positive=True)
        c = parse_strict_decimal(self.close, "close", positive=True)
        v = parse_strict_decimal(self.volume, "volume", nonnegative=True)
        assert o is not None and h is not None and low_p is not None and c is not None and v is not None
        require_contract(low_p <= min(o, c) <= max(o, c) <= h, "INVALID_OHLC_ENVELOPE")
        object.__setattr__(self, "open", o)
        object.__setattr__(self, "high", h)
        object.__setattr__(self, "low", low_p)
        object.__setattr__(self, "close", c)
        object.__setattr__(self, "volume", v)
        require_contract(isinstance(self.source, Mapping), "INVALID_BAR_SOURCE")
        object.__setattr__(self, "source", freeze_value(self.source))

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "open_ms": self.open_ms,
            "end_ms": self.end_ms,
            "open": format_canonical_decimal(self.open),
            "high": format_canonical_decimal(self.high),
            "low": format_canonical_decimal(self.low),
            "close": format_canonical_decimal(self.close),
            "volume": format_canonical_decimal(self.volume),
        }


@dataclass(frozen=True, slots=True)
class CrossAssetFrameV2:
    """Immutable aligned multi-symbol causal snapshot at bar_cutoff_ms <= cycle_ms."""

    generation_id: str
    cycle_ms: int
    bar_cutoff_ms: int
    symbols: tuple[str, ...]
    evidence_lane: str
    source_origin: str
    source_publication_sha256: str
    bars: Mapping[str, Mapping[str, tuple[Any, ...]]]
    funding: Mapping[str, tuple[Any, ...]] = field(default_factory=lambda: MappingProxyType({}))
    oi: Mapping[str, tuple[Any, ...]] = field(default_factory=lambda: MappingProxyType({}))
    mark: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    quote: Mapping[str, Mapping[str, Any]] = field(default_factory=lambda: MappingProxyType({}))
    availability_mask: Mapping[str, Mapping[str, bool]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    context: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    schema_version: str = field(default=CROSS_ASSET_FRAME_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_sha256(self.generation_id, "generation_id")
        require_exact_int(self.cycle_ms, "cycle_ms", minimum=1)
        require_exact_int(self.bar_cutoff_ms, "bar_cutoff_ms", minimum=1)
        require_contract(self.bar_cutoff_ms <= self.cycle_ms, "FUTURE_BAR_CUTOFF")
        if isinstance(self.symbols, str) or not isinstance(self.symbols, Sequence):
            raise StrategyContractError("INVALID_SYMBOLS", "sequence required")
        syms = tuple(require_symbol(sym) for sym in self.symbols)
        require_contract(len(syms) > 0 and len(set(syms)) == len(syms), "INVALID_SYMBOLS")
        sym_set = set(syms)
        object.__setattr__(self, "symbols", syms)
        require_contract(
            type(self.evidence_lane) is str and bool(self.evidence_lane.strip()),
            "INVALID_EVIDENCE_LANE",
        )
        require_contract(
            type(self.source_origin) is str and bool(self.source_origin.strip()),
            "INVALID_SOURCE_ORIGIN",
        )
        require_sha256(self.source_publication_sha256, "source_publication_sha256")

        require_contract(isinstance(self.bars, Mapping), "INVALID_BARS_MAPPING")
        frozen_bars: dict[str, Mapping[str, tuple[Any, ...]]] = {}
        for sym, frame_map in sorted(self.bars.items()):
            require_contract(sym in sym_set, "UNDECLARED_BAR_SYMBOL", repr(sym))
            require_contract(isinstance(frame_map, Mapping), "INVALID_FRAME_MAPPING", sym)
            clean_frames: dict[str, tuple[Any, ...]] = {}
            for frame_name, seq in sorted(frame_map.items()):
                require_contract(
                    type(frame_name) is str and frame_name in ALL_ALLOWED_FRAMES,
                    "INVALID_FRAME",
                    repr(frame_name),
                )
                require_contract(isinstance(seq, tuple), "BARS_MUST_BE_TUPLE", f"{sym}.{frame_name}")
                prev_end: int | None = None
                frozen_seq: list[Any] = []
                for idx, bar in enumerate(seq):
                    _reject_floats_deep(bar, f"bars.{sym}.{frame_name}[{idx}]")
                    end_ms = _bar_end_ms(bar)
                    require_contract(
                        end_ms is not None and 0 < end_ms <= self.bar_cutoff_ms,
                        "FUTURE_OR_UNCLOSED_BAR",
                        f"{sym}.{frame_name}[{idx}]",
                    )
                    assert end_ms is not None
                    if prev_end is not None:
                        require_contract(end_ms > prev_end, "NON_MONOTONIC_BARS", f"{sym}.{frame_name}")
                    prev_end = end_ms
                    frozen_seq.append(_freeze_element(bar))
                clean_frames[frame_name] = tuple(frozen_seq)
            frozen_bars[sym] = MappingProxyType(clean_frames)
        object.__setattr__(self, "bars", MappingProxyType(frozen_bars))

        for series_name in ("funding", "oi"):
            raw_series = getattr(self, series_name)
            require_contract(isinstance(raw_series, Mapping), f"INVALID_{series_name.upper()}_MAPPING")
            clean_series: dict[str, tuple[Any, ...]] = {}
            for sym, seq in sorted(raw_series.items()):
                require_contract(sym in sym_set, f"UNDECLARED_{series_name.upper()}_SYMBOL", sym)
                require_contract(isinstance(seq, tuple), f"{series_name.upper()}_MUST_BE_TUPLE", sym)
                frozen_points: list[Any] = []
                for idx, pt in enumerate(seq):
                    _reject_floats_deep(pt, f"{series_name}.{sym}[{idx}]")
                    avail = _point_available_ms(pt)
                    require_contract(
                        avail is not None,
                        f"MISSING_{series_name.upper()}_TIMESTAMP",
                        f"{sym}[{idx}]",
                    )
                    assert avail is not None
                    require_contract(
                        avail <= self.bar_cutoff_ms,
                        f"FUTURE_{series_name.upper()}_POINT",
                        f"{sym}[{idx}]",
                    )
                    frozen_points.append(_freeze_element(pt))
                clean_series[sym] = tuple(frozen_points)
            object.__setattr__(self, series_name, MappingProxyType(clean_series))

        for snap_name in ("mark", "quote"):
            raw_snap = getattr(self, snap_name)
            require_contract(isinstance(raw_snap, Mapping), f"INVALID_{snap_name.upper()}_MAPPING")
            clean_snap: dict[str, Mapping[str, Any]] = {}
            for sym, payload in sorted(raw_snap.items()):
                require_contract(sym in sym_set, f"UNDECLARED_{snap_name.upper()}_SYMBOL", sym)
                require_contract(isinstance(payload, Mapping), f"INVALID_{snap_name.upper()}_PAYLOAD", sym)
                frozen_payload = freeze_value(payload)
                avail = _point_available_ms(frozen_payload)
                require_contract(
                    avail is not None,
                    f"MISSING_{snap_name.upper()}_TIMESTAMP",
                    sym,
                )
                assert avail is not None
                require_contract(
                    avail <= self.cycle_ms,
                    f"FUTURE_{snap_name.upper()}_SNAPSHOT",
                    sym,
                )
                clean_snap[sym] = frozen_payload
            object.__setattr__(self, snap_name, MappingProxyType(clean_snap))

        require_contract(isinstance(self.availability_mask, Mapping), "INVALID_AVAILABILITY_MASK")
        clean_mask: dict[str, Mapping[str, bool]] = {}
        for sym, flags in sorted(self.availability_mask.items()):
            require_contract(sym in sym_set, "UNDECLARED_MASK_SYMBOL", sym)
            require_contract(isinstance(flags, Mapping), "INVALID_SYMBOL_MASK", sym)
            clean_flags: dict[str, bool] = {}
            for k, v in sorted(flags.items()):
                require_contract(type(k) is str and bool(k.strip()), "INVALID_MASK_KEY", sym)
                require_contract(type(v) is bool, "INVALID_MASK_VALUE", f"{sym}.{k}")
                clean_flags[k] = v
            clean_mask[sym] = MappingProxyType(clean_flags)
        object.__setattr__(self, "availability_mask", MappingProxyType(clean_mask))

        require_contract(isinstance(self.context, Mapping), "INVALID_CONTEXT_MAPPING")
        object.__setattr__(self, "context", freeze_value(self.context))

    def is_available(self, symbol: str, key: str | None = None) -> bool:
        flags = self.availability_mask.get(symbol)
        if flags is None:
            return False
        if key is None:
            return bool(flags) and all(flags.values())
        return bool(flags.get(key, False))

    def available_symbols(self, key: str | None = None) -> tuple[str, ...]:
        return tuple(sym for sym in self.symbols if self.is_available(sym, key))

    def same_side_batch_count(
        self,
        directional_signals: Mapping[str, str | None],
        direction: str,
        *,
        availability_key: str | None = None,
    ) -> int:
        """Count available symbols in this causal snapshot with matching direction."""
        require_contract(direction in ("LONG", "SHORT"), "INVALID_DIRECTION")
        count = 0
        for sym in self.symbols:
            if not self.is_available(sym, availability_key):
                continue
            if directional_signals.get(sym) == direction:
                count += 1
        return count

    def cross_asset_breadth(
        self,
        frame: str,
        *,
        lookback_bars: int = 1,
        availability_key: str | None = None,
    ) -> Mapping[str, Any]:
        """Causal pure-Decimal cross-asset return breadth at bar_cutoff_ms."""
        require_contract(frame in ALL_ALLOWED_FRAMES, "INVALID_FRAME", frame)
        require_exact_int(lookback_bars, "lookback_bars", minimum=1, maximum=1000)
        positive = 0
        negative = 0
        flat = 0
        evaluated = 0
        for sym in self.symbols:
            if not self.is_available(sym, availability_key):
                continue
            seq = self.bars.get(sym, {}).get(frame, ())
            if len(seq) <= lookback_bars:
                continue
            now_close = _bar_close_decimal(seq[-1])
            prev_close = _bar_close_decimal(seq[-(lookback_bars + 1)])
            evaluated += 1
            if now_close > prev_close:
                positive += 1
            elif now_close < prev_close:
                negative += 1
            else:
                flat += 1
        ratio: Decimal | None = None
        if evaluated > 0:
            with localcontext() as ctx:
                ctx.prec = 40
                ratio = (Decimal(positive - negative) / Decimal(evaluated)).quantize(
                    _QUANT_12, rounding=ROUND_HALF_EVEN
                )
        return MappingProxyType(
            {
                "frame": frame,
                "lookback_bars": lookback_bars,
                "evaluated_count": evaluated,
                "positive_count": positive,
                "negative_count": negative,
                "flat_count": flat,
                "breadth_ratio": ratio,
            }
        )


@dataclass(frozen=True, slots=True)
class PositionFillView:
    """Immutable read-only view of one already-booked fill."""

    fill_id: str
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    fee_usdt: Decimal
    executed_ms: int
    is_entry: bool = True

    def __post_init__(self) -> None:
        require_contract(
            type(self.fill_id) is str and 1 <= len(self.fill_id) <= 128,
            "INVALID_FILL_ID",
        )
        require_symbol(self.symbol)
        require_contract(self.side in ("BUY", "SELL"), "INVALID_FILL_SIDE")
        qty = parse_strict_decimal(self.quantity, "quantity", positive=True)
        px = parse_strict_decimal(self.price, "price", positive=True)
        fee = parse_strict_decimal(self.fee_usdt, "fee_usdt", nonnegative=True)
        assert qty is not None and px is not None and fee is not None
        object.__setattr__(self, "quantity", qty)
        object.__setattr__(self, "price", px)
        object.__setattr__(self, "fee_usdt", fee)
        require_exact_int(self.executed_ms, "executed_ms", minimum=1)
        require_contract(type(self.is_entry) is bool, "INVALID_BOOLEAN", "is_entry")

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "fill_id": self.fill_id,
            "symbol": self.symbol,
            "side": self.side,
            "quantity": format_canonical_decimal(self.quantity),
            "price": format_canonical_decimal(self.price),
            "fee_usdt": format_canonical_decimal(self.fee_usdt),
            "executed_ms": self.executed_ms,
            "is_entry": self.is_entry,
        }


@dataclass(frozen=True, slots=True)
class PositionLifecycleView:
    """Causal read-only view of an open position for dynamic exit policies."""

    symbol: str
    side: str
    entry_vwap: Decimal
    remaining_qty: Decimal
    initial_qty: Decimal
    opened_ms: int
    as_of_ms: int
    hard_stop_price: Decimal
    initial_stop_price: Decimal | None = None
    best_favorable_close: Decimal | None = None
    best_favorable_close_by_checkpoint: Mapping[str, Decimal] = field(
        default_factory=lambda: MappingProxyType({})
    )
    booked_fills: tuple[PositionFillView, ...] = ()
    schema_version: str = field(default=POSITION_LIFECYCLE_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_contract(self.side in ("LONG", "SHORT"), "INVALID_POSITION_SIDE")
        vwap = parse_strict_decimal(self.entry_vwap, "entry_vwap", positive=True)
        rem = parse_strict_decimal(self.remaining_qty, "remaining_qty", positive=True)
        init_q = parse_strict_decimal(self.initial_qty, "initial_qty", positive=True)
        hard_sl = parse_strict_decimal(self.hard_stop_price, "hard_stop_price", positive=True)
        init_sl = parse_strict_decimal(
            self.initial_stop_price, "initial_stop_price", allow_none=True, positive=True
        )
        best_fav = parse_strict_decimal(
            self.best_favorable_close, "best_favorable_close", allow_none=True, positive=True
        )
        assert vwap is not None and rem is not None and init_q is not None and hard_sl is not None
        require_contract(rem <= init_q, "REMAINING_EXCEEDS_INITIAL_QTY")
        require_exact_int(self.opened_ms, "opened_ms", minimum=1)
        require_exact_int(self.as_of_ms, "as_of_ms", minimum=1)
        require_contract(self.opened_ms <= self.as_of_ms, "FUTURE_POSITION_OPEN")
        if init_sl is not None:
            if self.side == "LONG":
                require_contract(init_sl < vwap, "INVALID_INITIAL_STOP_LONG")
            else:
                require_contract(init_sl > vwap, "INVALID_INITIAL_STOP_SHORT")

        object.__setattr__(self, "entry_vwap", vwap)
        object.__setattr__(self, "remaining_qty", rem)
        object.__setattr__(self, "initial_qty", init_q)
        object.__setattr__(self, "hard_stop_price", hard_sl)
        object.__setattr__(self, "initial_stop_price", init_sl)
        object.__setattr__(self, "best_favorable_close", best_fav)

        require_contract(
            isinstance(self.best_favorable_close_by_checkpoint, Mapping),
            "INVALID_CHECKPOINTS",
        )
        clean_cp: dict[str, Decimal] = {}
        for cp_key, cp_val in sorted(self.best_favorable_close_by_checkpoint.items()):
            require_contract(type(cp_key) is str and bool(cp_key.strip()), "INVALID_CHECKPOINT_KEY")
            parsed = parse_strict_decimal(cp_val, f"checkpoint[{cp_key}]", positive=True)
            assert parsed is not None
            clean_cp[cp_key] = parsed
        object.__setattr__(self, "best_favorable_close_by_checkpoint", MappingProxyType(clean_cp))

        require_contract(isinstance(self.booked_fills, tuple), "BOOKED_FILLS_MUST_BE_TUPLE")
        for fill in self.booked_fills:
            require_contract(isinstance(fill, PositionFillView), "INVALID_FILL_VIEW")
            require_contract(fill.symbol == self.symbol, "FILL_SYMBOL_MISMATCH")
            require_contract(fill.executed_ms <= self.as_of_ms, "FUTURE_BOOKED_FILL")

    @property
    def hold_age_ms(self) -> int:
        return self.as_of_ms - self.opened_ms

    def unrealized_r(self, reference_price: Decimal) -> Decimal | None:
        ref = parse_strict_decimal(reference_price, "reference_price", positive=True)
        assert ref is not None
        stop_anchor = self.initial_stop_price if self.initial_stop_price is not None else self.hard_stop_price
        sign = ONE if self.side == "LONG" else -ONE
        unit_risk = sign * (self.entry_vwap - stop_anchor)
        if unit_risk <= ZERO:
            return None
        with localcontext() as ctx:
            ctx.prec = 40
            return (sign * (ref - self.entry_vwap) / unit_risk).quantize(
                _QUANT_12, rounding=ROUND_HALF_EVEN
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "symbol": self.symbol,
            "side": self.side,
            "entry_vwap": format_canonical_decimal(self.entry_vwap),
            "remaining_qty": format_canonical_decimal(self.remaining_qty),
            "initial_qty": format_canonical_decimal(self.initial_qty),
            "opened_ms": self.opened_ms,
            "as_of_ms": self.as_of_ms,
            "hold_age_ms": self.hold_age_ms,
            "hard_stop_price": format_canonical_decimal(self.hard_stop_price),
            "initial_stop_price": format_canonical_decimal(self.initial_stop_price),
            "best_favorable_close": format_canonical_decimal(self.best_favorable_close),
            "best_favorable_close_by_checkpoint": {
                k: format_canonical_decimal(v)
                for k, v in self.best_favorable_close_by_checkpoint.items()
            },
            "booked_fills": [fill.to_canonical_dict() for fill in self.booked_fills],
        }


@dataclass(frozen=True, slots=True)
class ModelInferenceResult:
    """Deterministic pure-Decimal inference output from ModelArtifactSpec."""

    status: str
    passed: bool
    score: Decimal | None
    probability: Decimal | None
    artifact_id: str
    artifact_sha256: str
    feature_schema_version: str
    missing_features: tuple[str, ...] = ()
    matched_rules: tuple[str, ...] = ()

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "passed": self.passed,
            "score": format_canonical_decimal(self.score),
            "probability": format_canonical_decimal(self.probability),
            "artifact_id": self.artifact_id,
            "artifact_sha256": self.artifact_sha256,
            "feature_schema_version": self.feature_schema_version,
            "missing_features": list(self.missing_features),
            "matched_rules": list(self.matched_rules),
        }


def _artifact_body(
    *,
    artifact_id: str,
    model_kind: str,
    feature_schema_version: str,
    feature_names: tuple[str, ...],
    means: Mapping[str, Decimal],
    scales: Mapping[str, Decimal],
    weights: Mapping[str, Decimal],
    intercept: Decimal,
    threshold: Decimal,
    threshold_rules: tuple[Mapping[str, Any], ...],
    missing_value_policy: str,
    blinding_invariants: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": MODEL_ARTIFACT_V2_SCHEMA,
        "artifact_id": artifact_id,
        "model_kind": model_kind,
        "feature_schema_version": feature_schema_version,
        "feature_names": list(feature_names),
        "means": {k: format_canonical_decimal(means[k]) for k in sorted(means)},
        "scales": {k: format_canonical_decimal(scales[k]) for k in sorted(scales)},
        "weights": {k: format_canonical_decimal(weights[k]) for k in sorted(weights)},
        "intercept": format_canonical_decimal(intercept),
        "threshold": format_canonical_decimal(threshold),
        "threshold_rules": [
            {
                "rule_id": rule["rule_id"],
                "feature": rule["feature"],
                "op": rule["op"],
                "value": format_canonical_decimal(rule["value"]),
                "weight": format_canonical_decimal(rule["weight"]),
            }
            for rule in threshold_rules
        ],
        "missing_value_policy": missing_value_policy,
        "blinding_invariants": dict(blinding_invariants),
    }


@dataclass(frozen=True, slots=True)
class ModelArtifactSpec:
    """Canonical JSON linear Ridge / L2-logistic / threshold table with verified SHA-256."""

    artifact_id: str
    model_kind: str
    feature_schema_version: str
    feature_names: tuple[str, ...]
    blinding_invariants: Mapping[str, Any]
    artifact_sha256: str
    means: Mapping[str, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    scales: Mapping[str, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    weights: Mapping[str, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    intercept: Decimal = ZERO
    threshold: Decimal = ZERO
    threshold_rules: tuple[Mapping[str, Any], ...] = ()
    missing_value_policy: str = "FALLBACK_TO_PARENT"
    schema_version: str = field(default=MODEL_ARTIFACT_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_contract(
            type(self.artifact_id) is str and ARTIFACT_ID_RE.fullmatch(self.artifact_id) is not None,
            "INVALID_ARTIFACT_ID",
        )
        require_contract(
            type(self.model_kind) is str and self.model_kind in MODEL_ARTIFACT_KINDS,
            "INVALID_MODEL_KIND",
        )
        require_contract(
            type(self.feature_schema_version) is str and 1 <= len(self.feature_schema_version) <= 64,
            "INVALID_FEATURE_SCHEMA_VERSION",
        )
        if isinstance(self.feature_names, str) or not isinstance(self.feature_names, Sequence):
            raise StrategyContractError("INVALID_FEATURE_NAMES")
        fnames = tuple(self.feature_names)
        require_contract(
            len(fnames) > 0
            and len(set(fnames)) == len(fnames)
            and all(type(n) is str and 1 <= len(n) <= 128 for n in fnames),
            "INVALID_FEATURE_NAMES",
        )
        object.__setattr__(self, "feature_names", fnames)
        require_contract(
            self.missing_value_policy in MISSING_VALUE_POLICIES,
            "INVALID_MISSING_VALUE_POLICY",
        )
        require_contract(
            isinstance(self.blinding_invariants, Mapping) and len(self.blinding_invariants) > 0,
            "BLINDING_INVARIANTS_REQUIRED",
        )
        frozen_blinding = freeze_value(self.blinding_invariants)
        object.__setattr__(self, "blinding_invariants", frozen_blinding)

        intercept = parse_strict_decimal(self.intercept, "intercept")
        threshold = parse_strict_decimal(self.threshold, "threshold")
        assert intercept is not None and threshold is not None
        object.__setattr__(self, "intercept", intercept)
        object.__setattr__(self, "threshold", threshold)

        clean_means: dict[str, Decimal] = {}
        clean_scales: dict[str, Decimal] = {}
        clean_weights: dict[str, Decimal] = {}
        clean_rules: list[Mapping[str, Any]] = []

        if self.model_kind in ("LINEAR_RIDGE", "L2_LOGISTIC"):
            require_contract(
                set(self.means.keys()) == set(fnames)
                and set(self.scales.keys()) == set(fnames)
                and set(self.weights.keys()) == set(fnames),
                "LINEAR_FEATURE_PARAMETER_MISMATCH",
            )
            for name in sorted(fnames):
                m = parse_strict_decimal(self.means[name], f"means[{name}]")
                s = parse_strict_decimal(self.scales[name], f"scales[{name}]", positive=True)
                w = parse_strict_decimal(self.weights[name], f"weights[{name}]")
                assert m is not None and s is not None and w is not None
                clean_means[name] = m
                clean_scales[name] = s
                clean_weights[name] = w
            require_contract(len(self.threshold_rules) == 0, "UNEXPECTED_THRESHOLD_RULES")
        else:
            require_contract(
                isinstance(self.threshold_rules, Sequence) and len(self.threshold_rules) > 0,
                "THRESHOLD_RULES_REQUIRED",
            )
            fset = set(fnames)
            for idx, rule in enumerate(self.threshold_rules):
                require_contract(isinstance(rule, Mapping), "INVALID_THRESHOLD_RULE", str(idx))
                rule_id = rule.get("rule_id")
                feat = rule.get("feature")
                op = rule.get("op")
                require_contract(
                    type(rule_id) is str and 1 <= len(rule_id) <= 64,
                    "INVALID_RULE_ID",
                )
                require_contract(type(feat) is str and feat in fset, "UNDECLARED_RULE_FEATURE")
                require_contract(type(op) is str and op in THRESHOLD_OPS, "INVALID_THRESHOLD_OP")
                val = parse_strict_decimal(rule.get("value"), f"threshold_rules[{idx}].value")
                wt = parse_strict_decimal(rule.get("weight", ONE), f"threshold_rules[{idx}].weight")
                assert val is not None and wt is not None
                clean_rules.append(
                    MappingProxyType(
                        {
                            "rule_id": rule_id,
                            "feature": feat,
                            "op": op,
                            "value": val,
                            "weight": wt,
                        }
                    )
                )

        object.__setattr__(self, "means", MappingProxyType(clean_means))
        object.__setattr__(self, "scales", MappingProxyType(clean_scales))
        object.__setattr__(self, "weights", MappingProxyType(clean_weights))
        object.__setattr__(self, "threshold_rules", tuple(clean_rules))

        require_sha256(self.artifact_sha256, "artifact_sha256")
        expected = canonical_sha256(
            _artifact_body(
                artifact_id=self.artifact_id,
                model_kind=self.model_kind,
                feature_schema_version=self.feature_schema_version,
                feature_names=self.feature_names,
                means=self.means,
                scales=self.scales,
                weights=self.weights,
                intercept=self.intercept,
                threshold=self.threshold,
                threshold_rules=self.threshold_rules,
                missing_value_policy=self.missing_value_policy,
                blinding_invariants=self.blinding_invariants,
            )
        )
        require_contract(self.artifact_sha256 == expected, "ARTIFACT_SHA256_MISMATCH")

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            **_artifact_body(
                artifact_id=self.artifact_id,
                model_kind=self.model_kind,
                feature_schema_version=self.feature_schema_version,
                feature_names=self.feature_names,
                means=self.means,
                scales=self.scales,
                weights=self.weights,
                intercept=self.intercept,
                threshold=self.threshold,
                threshold_rules=self.threshold_rules,
                missing_value_policy=self.missing_value_policy,
                blinding_invariants=self.blinding_invariants,
            ),
            "artifact_sha256": self.artifact_sha256,
        }

    def to_json(self) -> str:
        return canonical_encode(self.to_canonical_dict())

    @classmethod
    def build(
        cls,
        *,
        artifact_id: str,
        model_kind: str,
        feature_schema_version: str,
        feature_names: Sequence[str],
        blinding_invariants: Mapping[str, Any],
        means: Mapping[str, Decimal | str | int] = (),  # type: ignore[assignment]
        scales: Mapping[str, Decimal | str | int] = (),  # type: ignore[assignment]
        weights: Mapping[str, Decimal | str | int] = (),  # type: ignore[assignment]
        intercept: Decimal | str | int = ZERO,
        threshold: Decimal | str | int = ZERO,
        threshold_rules: Sequence[Mapping[str, Any]] = (),
        missing_value_policy: str = "FALLBACK_TO_PARENT",
    ) -> ModelArtifactSpec:
        """Build a ModelArtifactSpec and compute its verified canonical artifact_sha256."""
        fnames = tuple(feature_names)
        parsed_means = (
            {k: parse_strict_decimal(v, f"means[{k}]") for k, v in dict(means).items()}
            if means
            else {}
        )
        parsed_scales = (
            {k: parse_strict_decimal(v, f"scales[{k}]", positive=True) for k, v in dict(scales).items()}
            if scales
            else {}
        )
        parsed_weights = (
            {k: parse_strict_decimal(v, f"weights[{k}]") for k, v in dict(weights).items()}
            if weights
            else {}
        )
        parsed_intercept = parse_strict_decimal(intercept, "intercept")
        parsed_threshold = parse_strict_decimal(threshold, "threshold")
        assert parsed_intercept is not None and parsed_threshold is not None
        parsed_rules = tuple(
            {
                "rule_id": r["rule_id"],
                "feature": r["feature"],
                "op": r["op"],
                "value": parse_strict_decimal(r["value"], "rule.value"),
                "weight": parse_strict_decimal(r.get("weight", ONE), "rule.weight"),
            }
            for r in threshold_rules
        )
        frozen_blinding = freeze_value(blinding_invariants)
        sha = canonical_sha256(
            _artifact_body(
                artifact_id=artifact_id,
                model_kind=model_kind,
                feature_schema_version=feature_schema_version,
                feature_names=fnames,
                means={k: v for k, v in parsed_means.items() if v is not None},
                scales={k: v for k, v in parsed_scales.items() if v is not None},
                weights={k: v for k, v in parsed_weights.items() if v is not None},
                intercept=parsed_intercept,
                threshold=parsed_threshold,
                threshold_rules=parsed_rules,
                missing_value_policy=missing_value_policy,
                blinding_invariants=frozen_blinding,
            )
        )
        return cls(
            artifact_id=artifact_id,
            model_kind=model_kind,
            feature_schema_version=feature_schema_version,
            feature_names=fnames,
            blinding_invariants=frozen_blinding,
            artifact_sha256=sha,
            means={k: v for k, v in parsed_means.items() if v is not None},
            scales={k: v for k, v in parsed_scales.items() if v is not None},
            weights={k: v for k, v in parsed_weights.items() if v is not None},
            intercept=parsed_intercept,
            threshold=parsed_threshold,
            threshold_rules=parsed_rules,
            missing_value_policy=missing_value_policy,
        )

    @classmethod
    def from_json(cls, raw: str | Mapping[str, Any]) -> ModelArtifactSpec:
        data = json.loads(raw) if isinstance(raw, str) else raw
        require_contract(isinstance(data, Mapping), "INVALID_ARTIFACT_JSON")
        require_contract(data.get("schema_version") == MODEL_ARTIFACT_V2_SCHEMA, "INVALID_ARTIFACT_SCHEMA")
        return cls(
            artifact_id=data["artifact_id"],
            model_kind=data["model_kind"],
            feature_schema_version=data["feature_schema_version"],
            feature_names=tuple(data["feature_names"]),
            blinding_invariants=data["blinding_invariants"],
            artifact_sha256=data["artifact_sha256"],
            means=data.get("means") or {},
            scales=data.get("scales") or {},
            weights=data.get("weights") or {},
            intercept=data.get("intercept", "0"),
            threshold=data.get("threshold", "0"),
            threshold_rules=tuple(data.get("threshold_rules") or ()),
            missing_value_policy=data.get("missing_value_policy", "FALLBACK_TO_PARENT"),
        )


def evaluate_model_artifact(
    artifact: ModelArtifactSpec,
    features: Mapping[str, Decimal | str | int | None],
) -> ModelInferenceResult:
    """Pure-stdlib 40-digit Decimal deterministic inference engine."""
    require_contract(isinstance(artifact, ModelArtifactSpec), "INVALID_MODEL_ARTIFACT")
    require_contract(isinstance(features, Mapping), "INVALID_FEATURES_MAPPING")

    missing: list[str] = []
    parsed: dict[str, Decimal] = {}
    for name in artifact.feature_names:
        raw_val = features.get(name)
        if raw_val is None:
            missing.append(name)
        else:
            val = parse_strict_decimal(raw_val, f"features[{name}]")
            assert val is not None
            parsed[name] = val

    if missing:
        if artifact.missing_value_policy == "FALLBACK_TO_PARENT":
            return ModelInferenceResult(
                status="FALLBACK_TO_PARENT",
                passed=True,
                score=None,
                probability=None,
                artifact_id=artifact.artifact_id,
                artifact_sha256=artifact.artifact_sha256,
                feature_schema_version=artifact.feature_schema_version,
                missing_features=tuple(missing),
            )
        return ModelInferenceResult(
            status="MISSING_FEATURES_REJECTED",
            passed=False,
            score=None,
            probability=None,
            artifact_id=artifact.artifact_id,
            artifact_sha256=artifact.artifact_sha256,
            feature_schema_version=artifact.feature_schema_version,
            missing_features=tuple(missing),
        )

    with localcontext() as ctx:
        ctx.prec = 40
        if artifact.model_kind == "LINEAR_RIDGE":
            score = artifact.intercept
            for name in artifact.feature_names:
                z = (parsed[name] - artifact.means[name]) / artifact.scales[name]
                score += artifact.weights[name] * z
            score = score.quantize(_QUANT_12, rounding=ROUND_HALF_EVEN)
            return ModelInferenceResult(
                status="EVALUATED",
                passed=score >= artifact.threshold,
                score=score,
                probability=None,
                artifact_id=artifact.artifact_id,
                artifact_sha256=artifact.artifact_sha256,
                feature_schema_version=artifact.feature_schema_version,
            )

        if artifact.model_kind == "L2_LOGISTIC":
            logit = artifact.intercept
            for name in artifact.feature_names:
                z = (parsed[name] - artifact.means[name]) / artifact.scales[name]
                logit += artifact.weights[name] * z
            clamped = max(-_SIGMOID_CLAMP, min(_SIGMOID_CLAMP, logit))
            prob = (ONE / (ONE + (-clamped).exp())).quantize(_QUANT_12, rounding=ROUND_HALF_EVEN)
            score = logit.quantize(_QUANT_12, rounding=ROUND_HALF_EVEN)
            return ModelInferenceResult(
                status="EVALUATED",
                passed=prob >= artifact.threshold,
                score=score,
                probability=prob,
                artifact_id=artifact.artifact_id,
                artifact_sha256=artifact.artifact_sha256,
                feature_schema_version=artifact.feature_schema_version,
            )

        # THRESHOLD_TABLE
        score = artifact.intercept
        matched: list[str] = []
        for rule in artifact.threshold_rules:
            x = parsed[rule["feature"]]
            v = rule["value"]
            op = rule["op"]
            hit = (
                (op == "gt" and x > v)
                or (op == "ge" and x >= v)
                or (op == "lt" and x < v)
                or (op == "le" and x <= v)
                or (op == "eq" and x == v)
            )
            if hit:
                score += rule["weight"]
                matched.append(rule["rule_id"])
        score = score.quantize(_QUANT_12, rounding=ROUND_HALF_EVEN)
        return ModelInferenceResult(
            status="EVALUATED",
            passed=score >= artifact.threshold,
            score=score,
            probability=None,
            artifact_id=artifact.artifact_id,
            artifact_sha256=artifact.artifact_sha256,
            feature_schema_version=artifact.feature_schema_version,
            matched_rules=tuple(matched),
        )


@dataclass(frozen=True, slots=True)
class StrategyStateV2:
    """Versioned JSON-canonical per-strategy/per-symbol restart-safe state."""

    strategy_id: str
    strategy_version: str
    spec_sha256: str
    symbol: str
    state_version: int
    updated_ms: int
    payload: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    schema_version: str = field(default=STRATEGY_STATE_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_strategy_id(self.strategy_id)
        require_version(self.strategy_version)
        require_sha256(self.spec_sha256, "spec_sha256")
        require_symbol(self.symbol)
        require_exact_int(self.state_version, "state_version", minimum=1)
        require_exact_int(self.updated_ms, "updated_ms", minimum=0)
        require_contract(isinstance(self.payload, Mapping), "INVALID_STATE_PAYLOAD")
        object.__setattr__(self, "payload", freeze_value(self.payload))

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "spec_sha256": self.spec_sha256,
            "symbol": self.symbol,
            "state_version": self.state_version,
            "updated_ms": self.updated_ms,
            "payload": dict(self.payload),
        }

    @property
    def state_sha256(self) -> str:
        return canonical_sha256(self.to_canonical_dict())

    def to_json(self) -> str:
        return canonical_encode({**self.to_canonical_dict(), "state_sha256": self.state_sha256})

    def with_payload(self, new_payload: Mapping[str, Any], *, updated_ms: int) -> StrategyStateV2:
        require_exact_int(updated_ms, "updated_ms", minimum=self.updated_ms)
        return StrategyStateV2(
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            spec_sha256=self.spec_sha256,
            symbol=self.symbol,
            state_version=self.state_version + 1,
            updated_ms=updated_ms,
            payload=new_payload,
        )

    @classmethod
    def from_json(
        cls,
        raw: str | Mapping[str, Any],
        *,
        expected_sha256: str | None = None,
    ) -> StrategyStateV2:
        data = json.loads(raw) if isinstance(raw, str) else raw
        require_contract(isinstance(data, Mapping), "INVALID_STATE_JSON")
        require_contract(data.get("schema_version") == STRATEGY_STATE_V2_SCHEMA, "INVALID_STATE_SCHEMA")
        state = cls(
            strategy_id=data["strategy_id"],
            strategy_version=data["strategy_version"],
            spec_sha256=data["spec_sha256"],
            symbol=data["symbol"],
            state_version=data["state_version"],
            updated_ms=data["updated_ms"],
            payload=data.get("payload") or {},
        )
        embedded_sha = data.get("state_sha256")
        if embedded_sha is not None:
            require_contract(state.state_sha256 == embedded_sha, "STATE_SHA256_MISMATCH")
        if expected_sha256 is not None:
            require_contract(state.state_sha256 == expected_sha256, "STATE_SHA256_MISMATCH")
        return state


@dataclass(frozen=True, slots=True)
class ExitPolicySpec:
    """Explicit exit policy metadata supporting fixed-TP and dynamic exits."""

    policy_kind: str
    has_fixed_tp: bool
    hard_stop_required: bool = True
    max_hold_bars: int | None = None
    params: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    summary: str = ""

    def __post_init__(self) -> None:
        require_contract(
            type(self.policy_kind) is str and POLICY_KIND_RE.fullmatch(self.policy_kind) is not None,
            "INVALID_EXIT_POLICY_KIND",
        )
        require_contract(type(self.has_fixed_tp) is bool, "INVALID_BOOLEAN", "has_fixed_tp")
        require_contract(type(self.hard_stop_required) is bool, "INVALID_BOOLEAN", "hard_stop_required")
        if self.max_hold_bars is not None:
            require_exact_int(self.max_hold_bars, "max_hold_bars", minimum=1, maximum=100_000)
        require_contract(isinstance(self.params, Mapping), "INVALID_EXIT_POLICY_PARAMS")
        object.__setattr__(self, "params", freeze_value(self.params))
        require_contract(
            type(self.summary) is str and len(self.summary) <= 240 and self.summary.isprintable(),
            "INVALID_EXIT_POLICY_SUMMARY",
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "policy_kind": self.policy_kind,
            "has_fixed_tp": self.has_fixed_tp,
            "hard_stop_required": self.hard_stop_required,
            "max_hold_bars": self.max_hold_bars,
            "params": dict(self.params),
            "summary": self.summary or self.policy_kind,
        }


@dataclass(frozen=True, slots=True)
class ExecutionPolicyHint:
    """Execution profile hint for entry/exit order construction."""

    profile: str
    ttl_ms: int | None = None
    fallback_to_taker: bool = False
    max_slippage_bps: Decimal | None = None

    def __post_init__(self) -> None:
        require_contract(
            type(self.profile) is str and self.profile in EXECUTION_PROFILES,
            "INVALID_EXECUTION_PROFILE",
        )
        require_contract(type(self.fallback_to_taker) is bool, "INVALID_BOOLEAN", "fallback_to_taker")
        if self.profile == "TAKER":
            require_contract(self.ttl_ms is None, "TAKER_FORBIDS_TTL")
        else:
            require_exact_int(self.ttl_ms, "ttl_ms", minimum=1, maximum=86_400_000)
        slip = parse_strict_decimal(
            self.max_slippage_bps, "max_slippage_bps", allow_none=True, nonnegative=True
        )
        object.__setattr__(self, "max_slippage_bps", slip)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "profile": self.profile,
            "ttl_ms": self.ttl_ms,
            "fallback_to_taker": self.fallback_to_taker,
            "max_slippage_bps": format_canonical_decimal(self.max_slippage_bps),
        }


@dataclass(frozen=True, slots=True)
class TargetLegV2:
    """Optional fixed take-profit target leg."""

    label: str
    price: Decimal
    fraction: Decimal

    def __post_init__(self) -> None:
        require_contract(
            type(self.label) is str and 1 <= len(self.label) <= 32 and self.label.isprintable(),
            "INVALID_TARGET_LABEL",
        )
        px = parse_strict_decimal(self.price, "target.price", positive=True)
        frac = parse_strict_decimal(self.fraction, "target.fraction", positive=True)
        assert px is not None and frac is not None
        require_contract(frac <= ONE, "INVALID_TARGET_FRACTION")
        object.__setattr__(self, "price", px)
        object.__setattr__(self, "fraction", frac)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "price": format_canonical_decimal(self.price),
            "fraction": format_canonical_decimal(self.fraction),
        }


@dataclass(frozen=True, slots=True)
class StrategyDecisionV2:
    """Unified StrategyPluginV2 decision output."""

    decision_kind: str
    symbol: str
    episode_id: str | None = None
    direction: str | None = None
    entry_price: Decimal | None = None
    stop_price: Decimal | None = None
    tp_targets: tuple[TargetLegV2, ...] = ()
    requested_risk_fraction: Decimal | None = None
    exit_policy: ExitPolicySpec | None = None
    execution_hint: ExecutionPolicyHint | None = None
    filter_meta: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    batch_sync_count: int = 0
    expiry_ms: int | None = None
    reasons: tuple[str, ...] = ()
    next_state: StrategyStateV2 | None = None
    schema_version: str = field(default=STRATEGY_DECISION_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_contract(
            type(self.decision_kind) is str and self.decision_kind in DECISION_KINDS,
            "INVALID_DECISION_KIND",
        )
        require_symbol(self.symbol)
        if self.episode_id is not None:
            require_episode_id_v2(self.episode_id)
        if self.direction is not None:
            require_contract(self.direction in ("LONG", "SHORT"), "INVALID_DIRECTION")
        entry_px = parse_strict_decimal(self.entry_price, "entry_price", allow_none=True, positive=True)
        stop_px = parse_strict_decimal(self.stop_price, "stop_price", allow_none=True, positive=True)
        risk_f = parse_strict_decimal(
            self.requested_risk_fraction, "requested_risk_fraction", allow_none=True, positive=True
        )
        if risk_f is not None:
            require_contract(risk_f <= ONE, "INVALID_RISK_FRACTION")
        object.__setattr__(self, "entry_price", entry_px)
        object.__setattr__(self, "stop_price", stop_px)
        object.__setattr__(self, "requested_risk_fraction", risk_f)

        targets = tuple(self.tp_targets)
        for target in targets:
            require_contract(isinstance(target, TargetLegV2), "INVALID_TP_TARGET")
        if targets:
            require_contract(sum((t.fraction for t in targets), ZERO) <= ONE, "TP_FRACTION_SUM_EXCEEDS_ONE")
        object.__setattr__(self, "tp_targets", targets)

        if self.exit_policy is not None:
            require_contract(isinstance(self.exit_policy, ExitPolicySpec), "INVALID_EXIT_POLICY")
        if self.execution_hint is not None:
            require_contract(isinstance(self.execution_hint, ExecutionPolicyHint), "INVALID_EXECUTION_HINT")

        if self.decision_kind == "ENTRY_INTENT":
            require_contract(self.direction in ("LONG", "SHORT"), "ENTRY_DIRECTION_REQUIRED")
            require_contract(stop_px is not None, "ENTRY_STOP_PRICE_REQUIRED")
            require_contract(self.exit_policy is not None, "ENTRY_EXIT_POLICY_REQUIRED")
            require_contract(self.execution_hint is not None, "ENTRY_EXECUTION_HINT_REQUIRED")
            if entry_px is not None and stop_px is not None:
                if self.direction == "LONG":
                    require_contract(stop_px < entry_px, "ENTRY_STOP_ORDER_INVALID")
                    for t in targets:
                        require_contract(t.price > entry_px, "ENTRY_TP_ORDER_INVALID")
                else:
                    require_contract(stop_px > entry_px, "ENTRY_STOP_ORDER_INVALID")
                    for t in targets:
                        require_contract(t.price < entry_px, "ENTRY_TP_ORDER_INVALID")
        elif self.decision_kind == "MODIFY_STOP_INTENT":
            require_contract(stop_px is not None, "MODIFY_STOP_PRICE_REQUIRED")

        require_contract(isinstance(self.filter_meta, Mapping), "INVALID_FILTER_META")
        object.__setattr__(self, "filter_meta", freeze_value(self.filter_meta))
        require_exact_int(self.batch_sync_count, "batch_sync_count", minimum=0, maximum=1000)
        if self.expiry_ms is not None:
            require_exact_int(self.expiry_ms, "expiry_ms", minimum=1)
        clean_reasons = tuple(self.reasons)
        require_contract(
            all(type(r) is str and bool(r.strip()) for r in clean_reasons),
            "INVALID_REASONS",
        )
        object.__setattr__(self, "reasons", clean_reasons)
        if self.next_state is not None:
            require_contract(isinstance(self.next_state, StrategyStateV2), "INVALID_NEXT_STATE")
            require_contract(self.next_state.symbol == self.symbol, "STATE_SYMBOL_MISMATCH")

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "decision_kind": self.decision_kind,
            "symbol": self.symbol,
            "episode_id": self.episode_id,
            "direction": self.direction,
            "entry_price": format_canonical_decimal(self.entry_price),
            "stop_price": format_canonical_decimal(self.stop_price),
            "tp_targets": [t.to_canonical_dict() for t in self.tp_targets],
            "requested_risk_fraction": format_canonical_decimal(self.requested_risk_fraction),
            "exit_policy": self.exit_policy.to_canonical_dict() if self.exit_policy else None,
            "execution_hint": self.execution_hint.to_canonical_dict() if self.execution_hint else None,
            "filter_meta": dict(self.filter_meta),
            "batch_sync_count": self.batch_sync_count,
            "expiry_ms": self.expiry_ms,
            "reasons": list(self.reasons),
            "next_state_sha256": self.next_state.state_sha256 if self.next_state else None,
        }

    @property
    def decision_sha256(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


@dataclass(frozen=True, slots=True)
class StrategySpecV2:
    """Immutable StrategyPluginV2 specification and exact hash pins."""

    strategy_id: str
    version: str
    parameters: Mapping[str, Any]
    data_requirements: DataRequirementsV2
    governance_ceiling: str
    code_sha256: str
    dependency_digests: Mapping[str, str]
    model_artifact_sha256: str | None = None
    default_exit_policy: ExitPolicySpec | None = None
    default_execution_hint: ExecutionPolicyHint | None = None
    description: str = ""
    schema_version: str = field(default=STRATEGY_SPEC_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_strategy_id(self.strategy_id)
        require_version(self.version)
        require_contract(isinstance(self.parameters, Mapping), "INVALID_PARAMETERS")
        object.__setattr__(self, "parameters", freeze_value(self.parameters))
        require_contract(
            isinstance(self.data_requirements, DataRequirementsV2),
            "INVALID_DATA_REQUIREMENTS_V2",
        )
        require_contract(
            type(self.governance_ceiling) is str and self.governance_ceiling in GOVERNANCE_CEILINGS,
            "INVALID_GOVERNANCE_CEILING",
        )
        require_sha256(self.code_sha256, "code_sha256")
        require_contract(
            isinstance(self.dependency_digests, Mapping) and len(self.dependency_digests) > 0,
            "INVALID_DEPENDENCY_DIGESTS",
        )
        clean_deps = {
            k: require_sha256(v, f"dependency_digests[{k}]")
            for k, v in sorted(self.dependency_digests.items())
        }
        object.__setattr__(self, "dependency_digests", MappingProxyType(clean_deps))
        if self.model_artifact_sha256 is not None:
            require_sha256(self.model_artifact_sha256, "model_artifact_sha256")
        if self.default_exit_policy is not None:
            require_contract(isinstance(self.default_exit_policy, ExitPolicySpec), "INVALID_EXIT_POLICY")
        if self.default_execution_hint is not None:
            require_contract(
                isinstance(self.default_execution_hint, ExecutionPolicyHint),
                "INVALID_EXECUTION_HINT",
            )
        require_contract(
            type(self.description) is str and len(self.description) <= 500 and self.description.isprintable(),
            "INVALID_DESCRIPTION",
        )

    @property
    def parameters_sha256(self) -> str:
        return canonical_sha256(self.parameters)

    @property
    def dependency_sha256(self) -> str:
        return canonical_sha256(self.dependency_digests)

    def spec_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "strategy_id": self.strategy_id,
            "version": self.version,
            "parameters": dict(self.parameters),
            "data_requirements": self.data_requirements.to_canonical_dict(),
            "governance_ceiling": self.governance_ceiling,
            "model_artifact_sha256": self.model_artifact_sha256,
            "default_exit_policy": (
                self.default_exit_policy.to_canonical_dict() if self.default_exit_policy else None
            ),
            "default_execution_hint": (
                self.default_execution_hint.to_canonical_dict() if self.default_execution_hint else None
            ),
        }

    @property
    def spec_sha256(self) -> str:
        return canonical_sha256(self.spec_payload())

    def identity(self, observation_mode: str) -> StrategyIdentity:
        return StrategyIdentity(
            strategy_id=self.strategy_id,
            strategy_version=self.version,
            spec_sha256=self.spec_sha256,
            parameters_sha256=self.parameters_sha256,
            code_sha256=self.code_sha256,
            dependency_sha256=self.dependency_sha256,
            governance_ceiling=self.governance_ceiling,
            observation_mode=observation_mode,
        )


@runtime_checkable
class StrategyPluginV2(Protocol):
    """Additive StrategyPluginV2 protocol for dual-clock cross-asset stateful plugins."""

    @property
    def spec_v2(self) -> StrategySpecV2: ...

    def initial_state(self, symbol: str, cycle_ms: int) -> StrategyStateV2: ...

    def evaluate_v2(
        self,
        frame: CrossAssetFrameV2,
        symbol: str,
        *,
        state: StrategyStateV2 | None = None,
        position: PositionLifecycleView | None = None,
    ) -> StrategyDecisionV2: ...


class V1ToV2StrategyAdapter:
    """Thin adapter wrapping any V1 StrategyProtocol implementation as StrategyPluginV2."""

    def __init__(self, v1_strategy: StrategyProtocol) -> None:
        require_contract(isinstance(v1_strategy, StrategyProtocol), "INVALID_V1_STRATEGY")
        self._v1 = v1_strategy
        v1_spec = v1_strategy.spec
        self._spec_v2 = StrategySpecV2(
            strategy_id=v1_spec.strategy_id,
            version=v1_spec.version,
            parameters=v1_spec.parameters,
            data_requirements=DataRequirementsV2.from_v1(v1_spec.data_requirements),
            governance_ceiling=v1_spec.governance_ceiling,
            code_sha256=v1_spec.code_sha256,
            dependency_digests=v1_spec.dependency_digests,
            default_exit_policy=ExitPolicySpec(
                policy_kind="FIXED_TP_SL",
                has_fixed_tp=True,
                hard_stop_required=True,
                summary="V1_ADAPTED_FIXED_TP_SL",
            ),
            default_execution_hint=ExecutionPolicyHint(profile="TAKER"),
            description=v1_spec.description,
        )

    @property
    def spec_v2(self) -> StrategySpecV2:
        return self._spec_v2

    def initial_state(self, symbol: str, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._spec_v2.strategy_id,
            strategy_version=self._spec_v2.version,
            spec_sha256=self._spec_v2.spec_sha256,
            symbol=symbol,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"adapter": "V1_TO_V2", "prior_card": None},
        )

    def evaluate_v2(
        self,
        frame: CrossAssetFrameV2,
        symbol: str,
        *,
        state: StrategyStateV2 | None = None,
        position: PositionLifecycleView | None = None,
    ) -> StrategyDecisionV2:
        del position  # V1 strategies do not consume PositionLifecycleView.
        prior_state = state or self.initial_state(symbol, frame.cycle_ms)
        prior_card = prior_state.payload.get("prior_card")
        v1_context: dict[str, Any] = dict(frame.context)
        if symbol in frame.mark:
            v1_context["mark"] = dict(frame.mark[symbol])
        if symbol in frame.quote:
            v1_context["quote"] = dict(frame.quote[symbol])

        eval_input = StrategyEvaluationInput(
            generation_id=frame.generation_id,
            cycle_ms=frame.cycle_ms,
            bar_cutoff_ms=frame.bar_cutoff_ms,
            symbol=symbol,
            evidence_lane=frame.evidence_lane,
            source_origin=frame.source_origin,
            source_publication_sha256=frame.source_publication_sha256,
            bars=frame.bars.get(symbol, {}),
            funding=frame.funding.get(symbol, ()),
            oi=frame.oi.get(symbol, ()),
            context=v1_context,
            prior_card=prior_card if isinstance(prior_card, Mapping) else None,
        )
        out: StrategyEvaluationOutput = self._v1.evaluate_cycle(eval_input)
        next_card: dict[str, Any] | None = None
        if out.episode_id is not None:
            next_card = {
                "market_status": out.market_status,
                "episode_id": out.episode_id,
                "episode_state": out.episode_state,
                "episode": dict(out.episode) if out.episode else None,
                "plan": dict(out.plan) if out.plan else None,
            }
        next_state = prior_state.with_payload(
            {"adapter": "V1_TO_V2", "prior_card": next_card},
            updated_ms=frame.cycle_ms,
        )
        ep = out.episode or {}
        plan = out.plan or {}
        direction = ep.get("direction") if ep.get("direction") in ("LONG", "SHORT") else None
        expiry_ms = ep.get("expires_at_ms") if type(ep.get("expires_at_ms")) is int else None
        entry_raw = (
            plan.get("entry_fill")
            or plan.get("entry_price")
            or plan.get("entry_reference")
            or plan.get("entry_low")
        )
        stop_raw = plan.get("hard_stop") or ep.get("structural_invalidation")
        raw_targets = plan.get("targets") if isinstance(plan.get("targets"), Sequence) else ()
        targets: list[TargetLegV2] = []
        valid_tp_items = [t for t in raw_targets if isinstance(t, Mapping) and t.get("price") is not None]
        if valid_tp_items:
            default_frac = (ONE / Decimal(len(valid_tp_items))).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_EVEN
            )
            for idx, item in enumerate(valid_tp_items):
                frac = item.get("fraction") if item.get("fraction") is not None else default_frac
                targets.append(
                    TargetLegV2(
                        label=str(item.get("label") or f"TP{idx + 1}"),
                        price=parse_strict_decimal(item["price"], "target.price", positive=True),  # type: ignore[arg-type]
                        fraction=parse_strict_decimal(frac, "target.fraction", positive=True),  # type: ignore[arg-type]
                    )
                )

        if out.market_status == "EXECUTABLE" and direction is not None and stop_raw is not None:
            return StrategyDecisionV2(
                decision_kind="ENTRY_INTENT",
                symbol=symbol,
                episode_id=out.episode_id,
                direction=direction,
                entry_price=parse_strict_decimal(entry_raw, "entry_price", allow_none=True, positive=True),
                stop_price=parse_strict_decimal(stop_raw, "stop_price", positive=True),
                tp_targets=tuple(targets),
                exit_policy=ExitPolicySpec(
                    policy_kind="FIXED_TP_SL" if targets else "DYNAMIC_STOP_ONLY",
                    has_fixed_tp=bool(targets),
                    hard_stop_required=True,
                    summary="V1_ADAPTED_EXIT_POLICY",
                ),
                execution_hint=ExecutionPolicyHint(profile="TAKER"),
                filter_meta={"v1_market_status": out.market_status, "v1_diagnostics": dict(out.diagnostics)},
                batch_sync_count=1,
                expiry_ms=expiry_ms,
                reasons=out.reasons,
                next_state=next_state,
            )

        if out.market_status == "WATCH" and out.episode_id is not None:
            return StrategyDecisionV2(
                decision_kind="DEFER",
                symbol=symbol,
                episode_id=out.episode_id,
                direction=direction,
                entry_price=parse_strict_decimal(entry_raw, "entry_price", allow_none=True, positive=True),
                stop_price=parse_strict_decimal(stop_raw, "stop_price", allow_none=True, positive=True),
                tp_targets=tuple(targets),
                exit_policy=ExitPolicySpec(
                    policy_kind="FIXED_TP_SL" if targets else "DYNAMIC_STOP_ONLY",
                    has_fixed_tp=bool(targets),
                    hard_stop_required=True,
                    summary="V1_WATCH_PENDING",
                ),
                execution_hint=ExecutionPolicyHint(profile="TAKER"),
                filter_meta={"v1_market_status": out.market_status, "v1_diagnostics": dict(out.diagnostics)},
                batch_sync_count=1 if direction else 0,
                expiry_ms=expiry_ms,
                reasons=out.reasons,
                next_state=next_state,
            )

        return StrategyDecisionV2(
            decision_kind="NO_ACTION",
            symbol=symbol,
            episode_id=out.episode_id,
            direction=direction,
            filter_meta={"v1_market_status": out.market_status, "v1_diagnostics": dict(out.diagnostics)},
            expiry_ms=expiry_ms,
            reasons=out.reasons,
            next_state=next_state,
        )
