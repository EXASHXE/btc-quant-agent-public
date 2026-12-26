"""Pure-stdlib immutable strategy runtime contracts for S9.

Zero third-party dependencies, zero network/filesystem/clock I/O, zero imports
from quant_research, quant_agent_bridge, quant_transport, or legacy B2 engines.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from json.encoder import encode_basestring
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class OiPublicationReferenceProtocol(Protocol):
    publication_sha256: str

    def verify(
        self,
        *,
        symbol: str,
        origin: str,
        lane: str,
        trigger_ms: int,
        cutoff_ms: int,
        cycle_ms: int,
        publication_sha256: str,
    ) -> tuple[Any, ...]: ...

STRATEGY_SPEC_SCHEMA = "QUANT_STRATEGY_SPEC_V1"
DATA_REQUIREMENTS_SCHEMA = "QUANT_STRATEGY_DATA_REQUIREMENTS_V1"
STRATEGY_IDENTITY_SCHEMA = "QUANT_STRATEGY_IDENTITY_V1"

GOVERNANCE_CEILINGS: frozenset[str] = frozenset({"ELIGIBLE_ALLOWED", "SHADOW_ONLY"})
OBSERVATION_MODES: frozenset[str] = frozenset({"ELIGIBLE", "SHADOW_OBSERVATION", "DRAIN_ONLY"})
JOURNAL_LANES: frozenset[str] = frozenset({"ELIGIBLE", "SHADOW"})
CONFLICT_POLICIES: frozenset[str] = frozenset({"EXCLUSIVE_PER_SYMBOL", "ALLOW_COEXISTENCE"})

ALLOWED_RAW_FRAMES: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")
ALLOWED_RAW_FRAME_SET: frozenset[str] = frozenset(ALLOWED_RAW_FRAMES)
ALLOWED_DERIVED_FRAMES: tuple[str, ...] = ("1w",)
ALLOWED_DERIVED_FRAME_SET: frozenset[str] = frozenset(ALLOWED_DERIVED_FRAMES)
ALL_ALLOWED_FRAMES: frozenset[str] = ALLOWED_RAW_FRAME_SET | ALLOWED_DERIVED_FRAME_SET

MINUTE_MS = 60_000
HOUR_MS = 60 * MINUTE_MS
DAY_MS = 24 * HOUR_MS
WEEK_MS = 7 * DAY_MS
# 1970-01-01T00:00:00Z was Thursday; Monday 1970-01-05T00:00:00Z is +4 days.
WEEK_EPOCH_OFFSET_MS = 4 * DAY_MS

FRAME_WIDTH_MS: Mapping[str, int] = MappingProxyType(
    {
        "5m": 5 * MINUTE_MS,
        "15m": 15 * MINUTE_MS,
        "1h": HOUR_MS,
        "4h": 4 * HOUR_MS,
        "1d": DAY_MS,
        "1w": WEEK_MS,
    }
)
ALLOWED_CADENCES: frozenset[str] = frozenset({"5m", "15m", "1h", "4h", "1d", "1w", "EVERY_CYCLE"})

KNOWN_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT")
KNOWN_SYMBOL_SET: frozenset[str] = frozenset(KNOWN_SYMBOLS)


class HorizonLane(StrEnum):
    INTRADAY = "INTRADAY"
    SWING_SHORT = "SWING_SHORT"
    SWING_MEDIUM = "SWING_MEDIUM"


HORIZON_HOURS_V1: Mapping[HorizonLane, tuple[int, int]] = MappingProxyType({
    HorizonLane.INTRADAY: (4, 12),
    HorizonLane.SWING_SHORT: (24, 48),
    HorizonLane.SWING_MEDIUM: (72, 120),
})


class AdvisoryEligibility(StrEnum):
    ENGINEERING_QUALIFIED = "ENGINEERING_QUALIFIED"
    ADVISORY_ELIGIBLE = "ADVISORY_ELIGIBLE"


class EconomicStatus(StrEnum):
    UNVALIDATED = "UNVALIDATED"
    FROZEN_CONTROL = "FROZEN_CONTROL"
    ECONOMICALLY_QUALIFIED = "ECONOMICALLY_QUALIFIED"

EPISODE_STATES: frozenset[str] = frozenset(
    {"CANDIDATE", "TRIGGERED", "EXECUTABLE", "INVALID", "EXPIRED"}
)
ACTIVE_EPISODE_STATES: frozenset[str] = frozenset({"CANDIDATE", "TRIGGERED", "EXECUTABLE"})
TERMINAL_EPISODE_STATES: frozenset[str] = frozenset({"INVALID", "EXPIRED"})
MARKET_STATUSES: frozenset[str] = frozenset(
    {
        "NOT_EVALUATED",
        "SOURCE_BLOCKED",
        "NO_SETUP",
        "WATCH",
        "EXECUTABLE",
        "INVALID",
        "EXPIRED",
        "SKIPPED_OFF_SCHEDULE",
        "SHADOW_EVAL_ERROR",
    }
)

# Explicit separation: quant_core owns signal-episode lifecycle ONLY.
# Actual manual exchange positions remain strictly operator-owned.
ACCOUNT_UNAVAILABLE: Mapping[str, str] = MappingProxyType(
    {
        "account_context_status": "UNAVAILABLE",
        "account_overlay": "MANUAL_ACCOUNT_CHECK_REQUIRED",
        "portfolio_exposure_limits": "UNKNOWN",
    }
)
EPISODE_DOMAIN_DISCLAIMER = (
    "SIGNAL_EPISODE_ONLY: quant_core has account_context_status=UNAVAILABLE and does NOT "
    "track, open, modify, or close live exchange positions."
)

MAX_INT64 = (1 << 63) - 1
# The single-character J2 primary is the sole exception to the legacy ID grammar.
PILOT_PRIMARY = "P"
PILOT_CHALLENGER = "ALPHA_01_ANY_HI_PLUS_04"
STRATEGY_ID_RE = re.compile(r"\A(?:P|[A-Z][A-Z0-9_]{2,63})\Z")
VERSION_RE = re.compile(r"\A[0-9]+(?:\.[0-9]+){0,2}\Z")
SYMBOL_RE = re.compile(r"\A[A-Z0-9]{4,20}\Z")
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")


class StrategyContractError(ValueError):
    """Typed fail-closed error for S9 contract, identity, or validation violations."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail

    def data(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


def require_contract(condition: object, code: str, detail: str = "") -> None:
    if not condition:
        raise StrategyContractError(code, detail)


def require_exact_int(
    value: object,
    field_name: str,
    *,
    minimum: int | None = None,
    maximum: int | None = MAX_INT64,
) -> int:
    if type(value) is not int:
        raise StrategyContractError("INVALID_INTEGER", field_name)
    if minimum is not None and value < minimum:
        raise StrategyContractError("INVALID_INTEGER", f"{field_name}<{minimum}")
    if maximum is not None and value > maximum:
        raise StrategyContractError("INVALID_INTEGER", f"{field_name}>{maximum}")
    return value


def require_sha256(value: object, field_name: str) -> str:
    if type(value) is not str or SHA256_RE.fullmatch(value) is None:
        raise StrategyContractError("INVALID_SHA256", field_name)
    return value


def require_strategy_id(value: object) -> str:
    if type(value) is not str or STRATEGY_ID_RE.fullmatch(value) is None:
        raise StrategyContractError("INVALID_STRATEGY_ID", repr(value))
    return value


def require_version(value: object) -> str:
    if type(value) is not str or VERSION_RE.fullmatch(value) is None:
        raise StrategyContractError("INVALID_STRATEGY_VERSION", repr(value))
    return value


def require_symbol(value: object) -> str:
    if type(value) is not str or SYMBOL_RE.fullmatch(value) is None:
        raise StrategyContractError("INVALID_SYMBOL", repr(value))
    return value


@dataclass(frozen=True, slots=True)
class HorizonCandidateV1:
    """Causal research geometry for a versioned strategy and horizon lane."""

    symbol: str
    horizon_lane: HorizonLane
    strategy_id: str
    strategy_version: str
    direction: str
    trigger_close_ms: int
    reference_price: Decimal
    invalidation_price: Decimal
    staged_targets: tuple[Decimal, Decimal]
    expiry_ms: int
    advisory_eligibility: AdvisoryEligibility = field(default=AdvisoryEligibility.ENGINEERING_QUALIFIED, init=False)
    economic_status: EconomicStatus = field(default=EconomicStatus.UNVALIDATED, init=False)

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_strategy_id(self.strategy_id)
        require_version(self.strategy_version)
        require_contract(isinstance(self.horizon_lane, HorizonLane), "INVALID_HORIZON_LANE")
        require_contract(self.direction in ("LONG", "SHORT"), "INVALID_CANDIDATE_DIRECTION")
        require_exact_int(self.trigger_close_ms, "trigger_close_ms", minimum=1)
        require_exact_int(self.expiry_ms, "expiry_ms", minimum=1)
        minimum, maximum = HORIZON_HOURS_V1[self.horizon_lane]
        require_contract(
            minimum * HOUR_MS <= self.expiry_ms - self.trigger_close_ms <= maximum * HOUR_MS,
            "INVALID_HORIZON_EXPIRY",
        )
        require_contract(type(self.staged_targets) is tuple and len(self.staged_targets) == 2,
                         "INVALID_STAGED_TARGETS")
        prices = (self.invalidation_price, self.reference_price, *self.staged_targets)
        require_contract(
            all(isinstance(price, Decimal) and price.is_finite() and price > 0 for price in prices)
            and len(set(prices)) == len(prices)
            and tuple(sorted(prices, reverse=self.direction == "SHORT")) == prices,
            "INVALID_RESEARCH_GEOMETRY",
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema": "QUANT_HORIZON_CANDIDATE_V1",
            "symbol": self.symbol,
            "horizon_lane": self.horizon_lane.value,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "direction": self.direction,
            "trigger_close_ms": self.trigger_close_ms,
            "reference_price": self.reference_price,
            "invalidation_price": self.invalidation_price,
            "staged_targets": self.staged_targets,
            "expiry_ms": self.expiry_ms,
            "advisory_eligibility": self.advisory_eligibility.value,
            "economic_status": self.economic_status.value,
        }


_PRIMITIVE_TYPES: frozenset[type] = frozenset((str, int, bool, type(None)))
_STR_TYPE_SET: frozenset[type] = frozenset((str,))
_FROZEN_TOKEN_COUNTER = itertools.count(1)
_MAX_WRAPPER_SHA_CACHE = 8
_REGISTER_FLAT_DICT_MIN_LEN = 7
_NO_SIG = object()


class _FrozenBackingDict(dict[str, Any]):
    """Private backing dict for freeze_value-created MappingProxyType instances.

    Never exposed outside this module; its lifetime is strictly 1-to-1 with its
    owning MappingProxyType so weakref eviction runs synchronously before the
    proxy's memory address can ever be reused.
    """

    __slots__ = ("__weakref__",)


class _FrozenMeta:
    __slots__ = (
        "backing_ref",
        "canonical_json",
        "canonical_sha256",
        "token",
        "wrapper_sha_cache",
    )

    def __init__(self, token: int, backing_ref: weakref.ReferenceType[_FrozenBackingDict]) -> None:
        self.token = token
        self.backing_ref = backing_ref
        self.canonical_json: str | None = None
        self.canonical_sha256: str | None = None
        self.wrapper_sha_cache: dict[Any, str] | None = None


_FROZEN_PROXIES: dict[int, _FrozenMeta] = {}


class _FrozenEvictor:
    __slots__ = ("pid",)

    def __init__(self, pid: int) -> None:
        self.pid = pid

    def __call__(self, _ref: Any, _pop: Any = _FROZEN_PROXIES.pop) -> None:
        _pop(self.pid, None)


def _register_frozen_dict(sorted_items: dict[str, Any]) -> MappingProxyType[str, Any]:
    backing = _FrozenBackingDict(sorted_items)
    mp = MappingProxyType(backing)
    pid = id(mp)
    _FROZEN_PROXIES[pid] = _FrozenMeta(
        next(_FROZEN_TOKEN_COUNTER),
        weakref.ref(backing, _FrozenEvictor(pid)),
    )
    return mp


_EMPTY_FROZEN_MAPPING: MappingProxyType[str, Any] = _register_frozen_dict({})
_EMPTY_FROZEN_META: _FrozenMeta = _FROZEN_PROXIES[id(_EMPTY_FROZEN_MAPPING)]
_EMPTY_FROZEN_META.canonical_json = "{}"
_EMPTY_FROZEN_META.canonical_sha256 = hashlib.sha256(b"{}").hexdigest()


def _get_frozen_meta(mp: MappingProxyType[Any, Any]) -> _FrozenMeta | None:
    meta = _FROZEN_PROXIES.get(id(mp))
    if meta is not None and meta.backing_ref() is not None:
        return meta
    return None


def _frozen_json_default(obj: object) -> Any:
    t = type(obj)
    if t is MappingProxyType:
        meta = _get_frozen_meta(obj)  # type: ignore[arg-type]
        if meta is not None:
            backing = meta.backing_ref()
            if backing is not None:
                return backing
        # Unregistered flat frozen MappingProxyType inside a registered frozen parent.
        return dict(obj)  # type: ignore[arg-type]
    if isinstance(obj, Decimal):
        return format(obj, "f")
    raise StrategyContractError("UNSUPPORTED_CANONICAL_TYPE", t.__name__)


_FROZEN_JSON_ENCODER = json.JSONEncoder(
    sort_keys=False,
    separators=(",", ":"),
    ensure_ascii=False,
    allow_nan=False,
    default=_frozen_json_default,
)
_SORTED_JSON_ENCODER = json.JSONEncoder(
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=False,
    allow_nan=False,
)


def _encode_frozen_meta(meta: _FrozenMeta) -> str:
    cached = meta.canonical_json
    if cached is not None:
        return cached
    backing = meta.backing_ref()
    assert backing is not None
    encoded = _FROZEN_JSON_ENCODER.encode(backing)
    meta.canonical_json = encoded
    return encoded


def _normalize_for_json(value: object) -> Any:
    t = type(value)
    if value is None or t is str or t is int or t is bool:
        return value
    if t is dict:
        if not value:
            return {}
        for key in value:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
        result: dict[str, Any] = {}
        for key in sorted(value):
            v = value[key]
            vt = type(v)
            if v is None or vt is str or vt is int or vt is bool:
                result[key] = v
            else:
                result[key] = _normalize_for_json(v)
        return result
    if t is list:
        n = len(value)
        if n == 0:
            return []
        if n >= 8 and set(map(type, value)) <= _PRIMITIVE_TYPES:
            return value.copy()
        return [
            v
            if (v is None or type(v) is str or type(v) is int or type(v) is bool)
            else _normalize_for_json(v)
            for v in value
        ]
    if t is tuple:
        n = len(value)
        if n == 0:
            return []
        if n >= 8 and set(map(type, value)) <= _PRIMITIVE_TYPES:
            return list(value)
        return [
            v
            if (v is None or type(v) is str or type(v) is int or type(v) is bool)
            else _normalize_for_json(v)
            for v in value
        ]
    if t is MappingProxyType:
        meta = _get_frozen_meta(value)
        if meta is not None:
            backing = meta.backing_ref()
            if backing is not None:
                # Keys are already validated sorted strings; produce a fresh mutable dict.
                out: dict[str, Any] = {}
                for key, v in backing.items():
                    vt = type(v)
                    if v is None or vt is str or vt is int or vt is bool:
                        out[key] = v
                    else:
                        out[key] = _normalize_for_json(v)
                return out
        for key in value:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
        return {key: _normalize_for_json(value[key]) for key in sorted(value)}
    if t is Decimal:
        if not value.is_finite():
            raise StrategyContractError("NON_FINITE_DECIMAL", repr(value))
        return format(value, "f")
    if t is float:
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", repr(value))
    # Subclass fallbacks
    if isinstance(value, float):
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", repr(value))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise StrategyContractError("NON_FINITE_DECIMAL", repr(value))
        return format(value, "f")
    if isinstance(value, Mapping):
        for key in value:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
        return {key: _normalize_for_json(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_normalize_for_json(item) for item in value]
    raise StrategyContractError("UNSUPPORTED_CANONICAL_TYPE", t.__name__)


def freeze_value(value: object) -> Any:
    """Recursively freeze canonical JSON-compatible values (rejecting binary floats)."""
    t = type(value)
    if value is None or t is str or t is int or t is bool:
        return value
    if t is MappingProxyType:
        if not value:
            return _EMPTY_FROZEN_MAPPING
        if _get_frozen_meta(value) is not None:
            return value
        for key in value:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
        frozen_ext: dict[str, Any] = {}
        has_nested_ext = False
        for key in sorted(value):
            v = value[key]
            vt = type(v)
            if v is None or vt is str or vt is int or vt is bool:
                frozen_ext[key] = v
            else:
                fv = freeze_value(v)
                frozen_ext[key] = fv
                if type(fv) is not Decimal:
                    has_nested_ext = True
        if has_nested_ext or len(frozen_ext) >= _REGISTER_FLAT_DICT_MIN_LEN:
            return _register_frozen_dict(frozen_ext)
        return MappingProxyType(frozen_ext)
    if t is dict:
        n = len(value)
        if n == 0:
            return _EMPTY_FROZEN_MAPPING
        try:
            keys = sorted(value)
        except TypeError:
            for key in value:
                if type(key) is not str:
                    raise StrategyContractError(
                        "NON_STRING_MAPPING_KEY", type(key).__name__
                    ) from None
            raise
        frozen: dict[str, Any] = {}
        has_nested = False
        for key in keys:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
            v = value[key]
            vt = type(v)
            if v is None or vt is str or vt is int or vt is bool:
                frozen[key] = v
            else:
                fv = freeze_value(v)
                frozen[key] = fv
                if type(fv) is not Decimal:
                    has_nested = True
        if has_nested or n >= _REGISTER_FLAT_DICT_MIN_LEN:
            return _register_frozen_dict(frozen)
        return MappingProxyType(frozen)
    if t is list:
        n = len(value)
        if n == 0:
            return ()
        if n >= 8 and set(map(type, value)) <= _PRIMITIVE_TYPES:
            return tuple(value)
        return tuple(
            [
                v
                if (v is None or type(v) is str or type(v) is int or type(v) is bool)
                else freeze_value(v)
                for v in value
            ]
        )
    if t is tuple:
        n = len(value)
        if n == 0:
            return value
        if n >= 8 and set(map(type, value)) <= _PRIMITIVE_TYPES:
            return value
        changed = False
        out_items: list[Any] = []
        for v in value:
            vt = type(v)
            if v is None or vt is str or vt is int or vt is bool:
                out_items.append(v)
            else:
                fv = freeze_value(v)
                if fv is not v:
                    changed = True
                out_items.append(fv)
        return tuple(out_items) if changed else value
    if t is Decimal:
        if not value.is_finite():
            raise StrategyContractError("NON_FINITE_DECIMAL", repr(value))
        return value
    if t is float:
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", repr(value))
    # Subclass fallbacks
    if isinstance(value, float):
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", repr(value))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise StrategyContractError("NON_FINITE_DECIMAL", repr(value))
        return value
    if isinstance(value, Mapping):
        if not value:
            return _EMPTY_FROZEN_MAPPING
        for key in value:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
        frozen_sub: dict[str, Any] = {}
        has_nested_sub = False
        for key in sorted(value):
            fv = freeze_value(value[key])
            frozen_sub[key] = fv
            if not (fv is None or type(fv) is str or type(fv) is int or type(fv) is bool or type(fv) is Decimal):
                has_nested_sub = True
        if has_nested_sub or len(frozen_sub) >= _REGISTER_FLAT_DICT_MIN_LEN:
            return _register_frozen_dict(frozen_sub)
        return MappingProxyType(frozen_sub)
    if isinstance(value, (list, tuple)):
        return tuple([freeze_value(item) for item in value])
    raise StrategyContractError("UNSUPPORTED_CANONICAL_TYPE", t.__name__)


def canonical_encode(value: object) -> str:
    """Serialize value deterministically to canonical UTF-8 JSON (no floats/NaN)."""
    t = type(value)
    if value is None:
        return "null"
    if t is str:
        return encode_basestring(value)
    if t is bool:
        return "true" if value else "false"
    if t is int:
        return str(value)
    if t is MappingProxyType:
        meta = _get_frozen_meta(value)
        if meta is not None:
            return _encode_frozen_meta(meta)
        for key in value:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
        return (
            "{"
            + ",".join(f"{encode_basestring(k)}:{canonical_encode(value[k])}" for k in sorted(value))
            + "}"
        )
    if t is dict:
        n = len(value)
        if n == 0:
            return "{}"
        if (
            n >= 8
            and set(map(type, value)) == _STR_TYPE_SET
            and set(map(type, value.values())) <= _PRIMITIVE_TYPES
        ):
            return _SORTED_JSON_ENCODER.encode(value)
        for key in value:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
        parts: list[str] = []
        for k in sorted(value):
            v = value[k]
            vt = type(v)
            if v is None:
                vs = "null"
            elif vt is str:
                vs = encode_basestring(v)
            elif vt is bool:
                vs = "true" if v else "false"
            elif vt is int:
                vs = str(v)
            elif vt is MappingProxyType:
                meta = _get_frozen_meta(v)
                vs = _encode_frozen_meta(meta) if meta is not None else canonical_encode(v)
            else:
                vs = canonical_encode(v)
            parts.append(f"{encode_basestring(k)}:{vs}")
        return "{" + ",".join(parts) + "}"
    if t is list or t is tuple:
        n = len(value)
        if n == 0:
            return "[]"
        if n >= 8 and set(map(type, value)) <= _PRIMITIVE_TYPES:
            return _SORTED_JSON_ENCODER.encode(value)
        seq_parts: list[str] = []
        for item in value:
            it = type(item)
            if item is None:
                seq_parts.append("null")
            elif it is str:
                seq_parts.append(encode_basestring(item))
            elif it is bool:
                seq_parts.append("true" if item else "false")
            elif it is int:
                seq_parts.append(str(item))
            elif it is MappingProxyType:
                meta = _get_frozen_meta(item)
                seq_parts.append(_encode_frozen_meta(meta) if meta is not None else canonical_encode(item))
            else:
                seq_parts.append(canonical_encode(item))
        return "[" + ",".join(seq_parts) + "]"
    if t is Decimal:
        if not value.is_finite():
            raise StrategyContractError("NON_FINITE_DECIMAL", repr(value))
        return encode_basestring(format(value, "f"))
    if t is float:
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", repr(value))
    # Subclass fallbacks
    if isinstance(value, float):
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", repr(value))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise StrategyContractError("NON_FINITE_DECIMAL", repr(value))
        return encode_basestring(format(value, "f"))
    if isinstance(value, Mapping):
        for key in value:
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
        return (
            "{"
            + ",".join(f"{encode_basestring(k)}:{canonical_encode(value[k])}" for k in sorted(value))
            + "}"
        )
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_encode(item) for item in value) + "]"
    raise StrategyContractError("UNSUPPORTED_CANONICAL_TYPE", t.__name__)


def _wrapper_sha_signature(
    value: object,
    depth: int,
    anchor_box: list[_FrozenMeta | None],
) -> Any:
    """Build collision-free structural key for small wrapper dicts holding frozen proxies."""
    t = type(value)
    if value is None:
        return None
    if t is str:
        return value
    if t is bool:
        return ("b", value)
    if t is int:
        return ("i", value)
    if t is MappingProxyType:
        meta = _get_frozen_meta(value)
        if meta is not None:
            if anchor_box[0] is None and meta is not _EMPTY_FROZEN_META:
                anchor_box[0] = meta
            return ("m", meta.token)
        if depth < 3 and len(value) <= 8:
            for k in value:
                if type(k) is not str:
                    return _NO_SIG
            mp_items: list[tuple[str, Any]] = []
            for k in sorted(value):
                sub = _wrapper_sha_signature(value[k], depth + 1, anchor_box)
                if sub is _NO_SIG:
                    return _NO_SIG
                mp_items.append((k, sub))
            return ("D", tuple(mp_items))
        return _NO_SIG
    if t is Decimal:
        if not value.is_finite():
            return _NO_SIG
        return ("d", format(value, "f"))
    if t is dict and depth < 2 and len(value) <= 64:
        for k in value:
            if type(k) is not str:
                return _NO_SIG
        items: list[tuple[str, Any]] = []
        for k in sorted(value):
            sub = _wrapper_sha_signature(value[k], depth + 1, anchor_box)
            if sub is _NO_SIG:
                return _NO_SIG
            items.append((k, sub))
        return ("D", tuple(items))
    if (t is tuple or t is list) and depth < 3 and len(value) <= 16:
        seq_items: list[Any] = []
        for item in value:
            sub = _wrapper_sha_signature(item, depth + 1, anchor_box)
            if sub is _NO_SIG:
                return _NO_SIG
            seq_items.append(sub)
        return ("L", tuple(seq_items))
    return _NO_SIG


def canonical_sha256(value: object) -> str:
    """Compute lowercase 64-hex SHA-256 of canonical UTF-8 JSON representation."""
    t = type(value)
    if t is MappingProxyType:
        meta = _get_frozen_meta(value)
        if meta is not None:
            cached = meta.canonical_sha256
            if cached is not None:
                return cached
            digest = hashlib.sha256(_encode_frozen_meta(meta).encode("utf-8")).hexdigest()
            meta.canonical_sha256 = digest
            return digest
    elif t is dict and len(value) <= 64:
        anchor_box: list[_FrozenMeta | None] = [None]
        sig = _wrapper_sha_signature(value, 0, anchor_box)
        anchor = anchor_box[0]
        if sig is not _NO_SIG and anchor is not None:
            wcache = anchor.wrapper_sha_cache
            if wcache is not None:
                hit = wcache.get(sig)
                if hit is not None:
                    return hit
            digest = hashlib.sha256(canonical_encode(value).encode("utf-8")).hexdigest()
            if wcache is None:
                anchor.wrapper_sha_cache = {sig: digest}
            else:
                if len(wcache) >= _MAX_WRAPPER_SHA_CACHE:
                    wcache.clear()
                wcache[sig] = digest
            return digest
    return hashlib.sha256(canonical_encode(value).encode("utf-8")).hexdigest()


def is_aligned_cadence_time(timestamp_ms: int, cadence: str, offset_ms: int = 0) -> bool:
    """Return True iff timestamp_ms falls on the exact UTC boundary for cadence."""
    require_exact_int(timestamp_ms, "timestamp_ms", minimum=1)
    require_contract(type(cadence) is str and cadence in ALLOWED_CADENCES, "INVALID_CADENCE", str(cadence))
    require_exact_int(offset_ms, "cadence_offset_ms", minimum=0)
    if cadence == "EVERY_CYCLE":
        return offset_ms == 0
    width = FRAME_WIDTH_MS[cadence]
    require_contract(offset_ms < width, "INVALID_CADENCE_OFFSET", f"{offset_ms}>={width}")
    if cadence == "1w":
        return (timestamp_ms - WEEK_EPOCH_OFFSET_MS - offset_ms) % WEEK_MS == 0
    return (timestamp_ms - offset_ms) % width == 0


@dataclass(frozen=True, slots=True)
class DataRequirements:
    """Immutable declaration of symbols, frames, warmup, cadence, OI, and funding."""

    symbols: tuple[str, ...]
    raw_frames: tuple[str, ...]
    warmup_bars: Mapping[str, int]
    decision_cadence: str
    derived_frames: tuple[str, ...] = ()
    cadence_offset_ms: int = 0
    requires_funding: bool = False
    min_funding_points: int = 0
    requires_oi: bool = False
    requires_oi_unit_cert: bool = False
    min_oi_points: int = 0
    requires_fast_context: bool = False
    schema_version: str = field(default=DATA_REQUIREMENTS_SCHEMA, init=False)

    def __post_init__(self) -> None:
        if isinstance(self.symbols, str) or not isinstance(self.symbols, Sequence):
            raise StrategyContractError("INVALID_SYMBOLS", "sequence required")
        syms = tuple(require_symbol(sym) for sym in self.symbols)
        require_contract(len(syms) > 0 and len(set(syms)) == len(syms), "INVALID_SYMBOLS", "empty or duplicate")
        object.__setattr__(self, "symbols", syms)

        if isinstance(self.raw_frames, str) or not isinstance(self.raw_frames, Sequence):
            raise StrategyContractError("INVALID_RAW_FRAMES", "sequence required")
        raws = tuple(self.raw_frames)
        require_contract(
            len(raws) > 0
            and len(set(raws)) == len(raws)
            and all(type(f) is str and f in ALLOWED_RAW_FRAME_SET for f in raws),
            "INVALID_RAW_FRAMES",
            repr(raws),
        )
        object.__setattr__(self, "raw_frames", raws)

        if isinstance(self.derived_frames, str) or not isinstance(self.derived_frames, Sequence):
            raise StrategyContractError("INVALID_DERIVED_FRAMES", "sequence required")
        derived = tuple(self.derived_frames)
        require_contract(
            len(set(derived)) == len(derived)
            and all(type(f) is str and f in ALLOWED_DERIVED_FRAME_SET for f in derived),
            "INVALID_DERIVED_FRAMES",
            repr(derived),
        )
        if "1w" in derived:
            require_contract("1d" in raws, "WEEKLY_REQUIRES_1D_RAW_FRAME")
        object.__setattr__(self, "derived_frames", derived)

        require_contract(isinstance(self.warmup_bars, Mapping), "INVALID_WARMUP_BARS", "mapping required")
        declared_frames = set(raws) | set(derived)
        warmup_clean: dict[str, int] = {}
        for frame, count in sorted(self.warmup_bars.items()):
            require_contract(
                type(frame) is str and frame in declared_frames,
                "UNDECLARED_WARMUP_FRAME",
                repr(frame),
            )
            warmup_clean[frame] = require_exact_int(count, f"warmup_bars[{frame}]", minimum=1, maximum=100_000)
        require_contract(
            set(warmup_clean.keys()) == declared_frames,
            "INCOMPLETE_WARMUP_DECLARATION",
            f"expected={sorted(declared_frames)} got={sorted(warmup_clean.keys())}",
        )
        if "1w" in derived:
            # 1W warmup requires at least 7 * warmup_bars["1w"] closed 1d bars.
            min_daily = warmup_clean["1w"] * 7
            require_contract(
                warmup_clean["1d"] >= min_daily,
                "WEEKLY_DAILY_WARMUP_MISMATCH",
                f"1d warmup {warmup_clean['1d']} < 7 * 1w warmup ({min_daily})",
            )
        object.__setattr__(self, "warmup_bars", MappingProxyType(warmup_clean))

        require_contract(
            type(self.decision_cadence) is str and self.decision_cadence in ALLOWED_CADENCES,
            "INVALID_CADENCE",
            repr(self.decision_cadence),
        )
        offset = require_exact_int(self.cadence_offset_ms, "cadence_offset_ms", minimum=0)
        if self.decision_cadence == "EVERY_CYCLE":
            require_contract(offset == 0, "INVALID_CADENCE_OFFSET", "EVERY_CYCLE requires offset 0")
        else:
            require_contract(offset < FRAME_WIDTH_MS[self.decision_cadence], "INVALID_CADENCE_OFFSET")

        for bname in ("requires_funding", "requires_oi", "requires_oi_unit_cert", "requires_fast_context"):
            require_contract(type(getattr(self, bname)) is bool, "INVALID_BOOLEAN", bname)

        min_f = require_exact_int(self.min_funding_points, "min_funding_points", minimum=0, maximum=10_000)
        if self.requires_funding:
            require_contract(min_f >= 1, "INVALID_FUNDING_REQUIREMENT", "min_funding_points must be >= 1")
        else:
            require_contract(min_f == 0, "INVALID_FUNDING_REQUIREMENT", "min_funding_points must be 0 when unused")

        min_oi = require_exact_int(self.min_oi_points, "min_oi_points", minimum=0, maximum=10_000)
        if self.requires_oi:
            require_contract(min_oi >= 1, "INVALID_OI_REQUIREMENT", "min_oi_points must be >= 1")
        else:
            require_contract(min_oi == 0, "INVALID_OI_REQUIREMENT", "min_oi_points must be 0 when unused")
            require_contract(
                not self.requires_oi_unit_cert,
                "INVALID_OI_REQUIREMENT",
                "requires_oi_unit_cert requires requires_oi=True",
            )

    def accepts_decision_time(self, timestamp_ms: int) -> bool:
        return is_aligned_cadence_time(timestamp_ms, self.decision_cadence, self.cadence_offset_ms)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "symbols": list(self.symbols),
            "raw_frames": list(self.raw_frames),
            "derived_frames": list(self.derived_frames),
            "warmup_bars": dict(self.warmup_bars),
            "decision_cadence": self.decision_cadence,
            "cadence_offset_ms": self.cadence_offset_ms,
            "requires_funding": self.requires_funding,
            "min_funding_points": self.min_funding_points,
            "requires_oi": self.requires_oi,
            "requires_oi_unit_cert": self.requires_oi_unit_cert,
            "min_oi_points": self.min_oi_points,
            "requires_fast_context": self.requires_fast_context,
        }

    @property
    def requirements_sha256(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


@dataclass(frozen=True, slots=True)
class StrategyIdentity:
    """Immutable pinned runtime identity of a strategy instance in a specific mode."""

    strategy_id: str
    strategy_version: str
    spec_sha256: str
    parameters_sha256: str
    code_sha256: str
    dependency_sha256: str
    governance_ceiling: str
    observation_mode: str
    schema_version: str = field(default=STRATEGY_IDENTITY_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_strategy_id(self.strategy_id)
        require_version(self.strategy_version)
        require_sha256(self.spec_sha256, "spec_sha256")
        require_sha256(self.parameters_sha256, "parameters_sha256")
        require_sha256(self.code_sha256, "code_sha256")
        require_sha256(self.dependency_sha256, "dependency_sha256")
        require_contract(
            type(self.governance_ceiling) is str and self.governance_ceiling in GOVERNANCE_CEILINGS,
            "INVALID_GOVERNANCE_CEILING",
            repr(self.governance_ceiling),
        )
        require_contract(
            type(self.observation_mode) is str and self.observation_mode in OBSERVATION_MODES,
            "INVALID_OBSERVATION_MODE",
            repr(self.observation_mode),
        )
        if self.governance_ceiling == "SHADOW_ONLY" and self.observation_mode == "ELIGIBLE":
            raise StrategyContractError(
                "STRATEGY_CEILING_VIOLATION",
                f"{self.strategy_id}@{self.strategy_version} ceiling=SHADOW_ONLY forbids mode=ELIGIBLE",
            )

    @property
    def journal_key(self) -> str:
        return f"{self.strategy_id}__v{self.strategy_version}__{self.spec_sha256[:8]}"

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "spec_sha256": self.spec_sha256,
            "parameters_sha256": self.parameters_sha256,
            "code_sha256": self.code_sha256,
            "dependency_sha256": self.dependency_sha256,
            "governance_ceiling": self.governance_ceiling,
            "observation_mode": self.observation_mode,
        }

    @property
    def identity_sha256(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


@dataclass(frozen=True, slots=True)
class StrategySpec:
    """Immutable specification of an allowlisted strategy version and its exact pins."""

    strategy_id: str
    version: str
    parameters: Mapping[str, Any]
    data_requirements: DataRequirements
    governance_ceiling: str
    code_sha256: str
    dependency_digests: Mapping[str, str]
    description: str = ""
    schema_version: str = field(default=STRATEGY_SPEC_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_strategy_id(self.strategy_id)
        require_version(self.version)
        require_contract(isinstance(self.parameters, Mapping), "INVALID_PARAMETERS", "mapping required")
        object.__setattr__(self, "parameters", freeze_value(self.parameters))
        require_contract(
            isinstance(self.data_requirements, DataRequirements),
            "INVALID_DATA_REQUIREMENTS",
            type(self.data_requirements).__name__,
        )
        require_contract(
            type(self.governance_ceiling) is str and self.governance_ceiling in GOVERNANCE_CEILINGS,
            "INVALID_GOVERNANCE_CEILING",
            repr(self.governance_ceiling),
        )
        require_sha256(self.code_sha256, "code_sha256")
        require_contract(
            isinstance(self.dependency_digests, Mapping) and len(self.dependency_digests) > 0,
            "INVALID_DEPENDENCY_DIGESTS",
            "non-empty mapping required",
        )
        clean_deps: dict[str, str] = {}
        for dep_name, dep_sha in sorted(self.dependency_digests.items()):
            require_contract(
                type(dep_name) is str and 0 < len(dep_name.strip()) <= 128 and dep_name.isprintable(),
                "INVALID_DEPENDENCY_NAME",
                repr(dep_name),
            )
            clean_deps[dep_name] = require_sha256(dep_sha, f"dependency_digests[{dep_name}]")
        object.__setattr__(self, "dependency_digests", _register_frozen_dict(clean_deps))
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
        """Canonical immutable spec body hashed into spec_sha256."""
        return {
            "schema_version": self.schema_version,
            "strategy_id": self.strategy_id,
            "version": self.version,
            "parameters": _normalize_for_json(self.parameters),
            "data_requirements": self.data_requirements.to_canonical_dict(),
            "governance_ceiling": self.governance_ceiling,
        }

    @property
    def spec_sha256(self) -> str:
        return canonical_sha256(self.spec_payload())

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            **self.spec_payload(),
            "parameters_sha256": self.parameters_sha256,
            "spec_sha256": self.spec_sha256,
            "code_sha256": self.code_sha256,
            "dependency_digests": dict(self.dependency_digests),
            "dependency_sha256": self.dependency_sha256,
            "description": self.description,
        }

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


@dataclass(frozen=True, slots=True)
class DerivedBar:
    """Causal derived OHLCV bar (e.g., closed ISO-UTC 1w aggregated from 7 complete 1d bars)."""

    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    source_bar_open_ms: tuple[int, ...]
    source_bar_shas: tuple[str, ...]

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_contract(
            type(self.frame) is str and self.frame in ALLOWED_DERIVED_FRAME_SET,
            "INVALID_DERIVED_FRAME",
            repr(self.frame),
        )
        width = FRAME_WIDTH_MS[self.frame]
        require_exact_int(self.open_ms, "open_ms", minimum=0)
        require_exact_int(self.close_ms, "close_ms", minimum=1)
        require_exact_int(self.available_ms, "available_ms", minimum=1)
        require_contract(self.close_ms == self.open_ms + width, "INVALID_DERIVED_BAR_WIDTH")
        require_contract(self.available_ms >= self.close_ms, "INVALID_DERIVED_BAR_AVAILABILITY")
        if self.frame == "1w":
            require_contract((self.open_ms - WEEK_EPOCH_OFFSET_MS) % WEEK_MS == 0, "UNALIGNED_WEEKLY_BAR")
            require_contract(len(self.source_bar_open_ms) == 7, "INCOMPLETE_WEEKLY_BAR")
        for attr in ("open", "high", "low", "close", "volume"):
            val = getattr(self, attr)
            require_contract(isinstance(val, Decimal) and val.is_finite(), "INVALID_DECIMAL", attr)
        require_contract(
            Decimal(0) < self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high,
            "INVALID_OHLC_ENVELOPE",
        )
        require_contract(self.volume >= Decimal(0), "INVALID_VOLUME")
        require_contract(
            len(self.source_bar_open_ms) == len(self.source_bar_shas) and len(self.source_bar_open_ms) > 0,
            "INVALID_DERIVED_PROVENANCE",
        )
        for sha in self.source_bar_shas:
            require_sha256(sha, "source_bar_shas")


@dataclass(frozen=True, slots=True)
class StrategyEvaluationInput:
    """Immutable per-cycle, per-symbol causal input view delivered to one strategy."""

    generation_id: str
    cycle_ms: int
    bar_cutoff_ms: int
    symbol: str
    evidence_lane: str
    source_origin: str
    source_publication_sha256: str
    bars: Mapping[str, tuple[Any, ...]]
    funding: tuple[Any, ...]
    oi: tuple[Any, ...]
    context: Mapping[str, Any]
    prior_card: Mapping[str, Any] | None = None
    drain_only: bool = False
    certified_oi: OiPublicationReferenceProtocol | None = None

    def __post_init__(self) -> None:
        require_sha256(self.generation_id, "generation_id")
        require_exact_int(self.cycle_ms, "cycle_ms", minimum=1)
        require_exact_int(self.bar_cutoff_ms, "bar_cutoff_ms", minimum=1)
        require_contract(self.bar_cutoff_ms <= self.cycle_ms, "FUTURE_BAR_CUTOFF")
        require_symbol(self.symbol)
        require_contract(type(self.evidence_lane) is str and bool(self.evidence_lane), "INVALID_EVIDENCE_LANE")
        require_contract(type(self.source_origin) is str and bool(self.source_origin), "INVALID_SOURCE_ORIGIN")
        require_sha256(self.source_publication_sha256, "source_publication_sha256")
        require_contract(type(self.drain_only) is bool, "INVALID_BOOLEAN", "drain_only")
        require_contract(isinstance(self.bars, Mapping), "INVALID_BARS_MAPPING")
        frozen_bars: dict[str, tuple[Any, ...]] = {}
        for frame, seq in sorted(self.bars.items()):
            require_contract(type(frame) is str and frame in ALL_ALLOWED_FRAMES, "INVALID_FRAME", repr(frame))
            require_contract(isinstance(seq, tuple), "BARS_MUST_BE_TUPLE", frame)
            frozen_bars[frame] = seq
        object.__setattr__(self, "bars", MappingProxyType(frozen_bars))
        require_contract(isinstance(self.funding, tuple), "FUNDING_MUST_BE_TUPLE")
        require_contract(isinstance(self.oi, tuple), "OI_MUST_BE_TUPLE")
        require_contract(isinstance(self.context, Mapping), "INVALID_CONTEXT_MAPPING")
        object.__setattr__(self, "context", freeze_value(self.context))
        if self.prior_card is not None:
            require_contract(isinstance(self.prior_card, Mapping), "INVALID_PRIOR_CARD")
            object.__setattr__(self, "prior_card", freeze_value(self.prior_card))


@dataclass(frozen=True, slots=True)
class StrategyEvaluationOutput:
    """Immutable decision output returned by a StrategyProtocol implementation."""

    market_status: str
    episode_id: str | None = None
    episode_state: str | None = None
    episode: Mapping[str, Any] | None = None
    reasons: tuple[str, ...] = ()
    plan: Mapping[str, Any] | None = None
    diagnostics: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    events: tuple[tuple[str, Mapping[str, Any]], ...] = ()

    def __post_init__(self) -> None:
        require_contract(
            type(self.market_status) is str and self.market_status in MARKET_STATUSES,
            "INVALID_MARKET_STATUS",
            repr(self.market_status),
        )
        if self.episode_id is not None:
            require_contract(type(self.episode_id) is str and 0 < len(self.episode_id) <= 128, "INVALID_EPISODE_ID")
            require_contract(
                type(self.episode_state) is str and self.episode_state in EPISODE_STATES,
                "INVALID_EPISODE_STATE",
                repr(self.episode_state),
            )
            require_contract(isinstance(self.episode, Mapping), "EPISODE_PAYLOAD_REQUIRED")
            object.__setattr__(self, "episode", freeze_value(self.episode))
        else:
            require_contract(self.episode_state is None and self.episode is None, "ORPHAN_EPISODE_FIELDS")
        if isinstance(self.reasons, str) or not isinstance(self.reasons, Sequence):
            raise StrategyContractError("INVALID_REASONS")
        clean_reasons = tuple(self.reasons)
        require_contract(all(type(r) is str and bool(r.strip()) for r in clean_reasons), "INVALID_REASONS")
        object.__setattr__(self, "reasons", clean_reasons)
        if self.plan is not None:
            require_contract(isinstance(self.plan, Mapping), "INVALID_PLAN")
            object.__setattr__(self, "plan", freeze_value(self.plan))
        require_contract(isinstance(self.diagnostics, Mapping), "INVALID_DIAGNOSTICS")
        object.__setattr__(self, "diagnostics", freeze_value(self.diagnostics))
        clean_events: list[tuple[str, Mapping[str, Any]]] = []
        for item in self.events:
            require_contract(isinstance(item, tuple) and len(item) == 2, "INVALID_EVENT_TUPLE")
            kind, detail = item
            require_contract(type(kind) is str and bool(kind.strip()), "INVALID_EVENT_KIND")
            require_contract(isinstance(detail, Mapping), "INVALID_EVENT_DETAIL")
            clean_events.append((kind, freeze_value(detail)))
        object.__setattr__(self, "events", tuple(clean_events))


@runtime_checkable
class StrategyProtocol(Protocol):
    """Runtime strategy protocol implemented by allowlisted catalog entries."""

    @property
    def spec(self) -> StrategySpec: ...

    def evaluate_cycle(self, eval_input: StrategyEvaluationInput) -> StrategyEvaluationOutput: ...
