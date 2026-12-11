"""Opt-in, strictly DEFAULT_OFF passive shadow telemetry recorder for Adaptive Router V3-Core.

Wraps Track B R3 ``compare_v2_v3(...)`` to emit deterministic, immutable,
secret-free, float-free JSON-serializable side-by-side V2-vs-V3 parity records
for offline/shadow diagnostics without altering V2 routing, strategy
eligibility, or Frozen B2 (``B2_TREND_SETUP_V1``).

Hard invariants:
- Strictly ``DEFAULT_OFF`` (``DEFAULT_ENABLED = False``): when disabled,
  recording performs zero V3 evaluation, stores zero records, and returns
  ``None``.
- Pure Python stdlib + internal ``quant_core`` dependencies only: zero
  third-party imports, zero network/filesystem/clock I/O.
- Structurally secret-free and allowlist-enforced by construction: only
  certified enum values, validated symbol names, typed numeric metrics, and
  allowlisted router reason/divergence codes enter telemetry records (raw
  context/credential/identifier blobs and arbitrary untrusted strings are
  rejected fail-closed with ``StrategyContractError``, a ``ValueError``
  subclass).
- External ``comparison`` payloads supplied to
  ``build_v3_shadow_telemetry_record(inputs, comparison=...)`` are fail-closed
  verified for outer & nested ``symbol`` / ``cycle_ms`` identity, certified
  reason/divergence vocabularies, derived admission parity/diff consistency,
  and exact canonical ``compare_v2_v3(inputs, ...)`` equality.
- Exact ``Decimal`` metrics normalized as strings in canonical JSON (zero
  floats, zero NaN/Inf).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from quant_core.strategy_contracts import (
    StrategyContractError,
    StrategyEvaluationInput,
    _normalize_for_json,
    require_symbol,
)

from .regime_router import (
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
)
from .regime_router_v2 import (
    SWING_MEDIUM_TREND_V1,
    SWING_SHORT_TREND_V1,
    Direction,
    Liquidity,
    RegimeRouterV2,
    RegimeRouteV2,
    Structure,
    Volatility,
)
from .regime_router_v3 import (
    COMPARISON_SCHEMA_VERSION,
    DEFAULT_REF_NOTIONAL_USDT,
    PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
    REASON_BYPASSED_NO_HISTORICAL_L2,
    REASON_DRIFTING_RANGE,
    REASON_HIGH_VOL_EXCLUSION,
    REASON_INSUFFICIENT_1D_WARMUP_LT_64,
    REASON_INSUFFICIENT_4H_WARMUP_LT_64,
    REASON_LOCAL_BREAKOUT_IN_MACRO_RANGE,
    REASON_OPPOSING_TREND,
    REASON_PROVISIONAL_DEPTH_HEURISTIC,
    REASON_PROVISIONAL_TOP5_DEPTH_BELOW_THRESHOLD,
    REASON_SHOCK_1D_ACTIVE,
    REASON_SHOCK_1D_COOLDOWN,
    REASON_SHOCK_1D_COOLDOWN_AFTERSHOCK,
    REASON_SHOCK_4H_ACTIVE,
    REASON_SHOCK_4H_COOLDOWN,
    REASON_SHOCK_4H_COOLDOWN_AFTERSHOCK,
    REASON_UNCONFIRMED_TRANSITION,
    REASON_V3_COMPRESSION_COIL,
    REASON_V3_COMPRESSION_RELEASE,
    SHADOW_ADMISSION_MATRIX_V3,
    STATE_CODES_V3,
    WARMUP_V3,
    LiquidityModeV3,
    RegimeRouterV3,
    RegimeSnapshotV3,
    RegimeStateV3,
    RouterComparisonV2V3,
    VolStateV3,
    compare_v2_v3,
)

SCHEMA_VERSION = "QUANT_REGIME_V3_SHADOW_TELEMETRY_V1"
SUMMARY_SCHEMA_VERSION = "QUANT_REGIME_V3_SHADOW_SUMMARY_V1"

DEFAULT_ENABLED = False
MODE_DISABLED = "DEFAULT_OFF"
MODE_PASSIVE_SHADOW = "PASSIVE_SHADOW_OPT_IN"

NON_AUTHORITATIVE_TAG = "PASSIVE_SHADOW_NON_AUTHORITATIVE_ZERO_ROUTING_IMPACT"
B2_EXEMPTION_TAG = "B2_TREND_SETUP_V1_EXEMPT_FROZEN_CONTROL"
DEFAULT_MAX_RECORDS = 4096

_VALID_DIRECTIONS: frozenset[str] = frozenset(item.value for item in Direction)
_VALID_STRUCTURES: frozenset[str] = frozenset(item.value for item in Structure)
_VALID_VOLATILITIES: frozenset[str] = frozenset(item.value for item in Volatility)
_VALID_LIQUIDITIES: frozenset[str] = frozenset(item.value for item in Liquidity)
_VALID_V3_STATES: frozenset[str] = frozenset(item.value for item in RegimeStateV3)
_VALID_V3_VOL_STATES: frozenset[str] = frozenset(item.value for item in VolStateV3)
_VALID_LIQUIDITY_MODES: frozenset[str] = frozenset(item.value for item in LiquidityModeV3)
_VALID_V3_LIQUIDITY_STATUSES: frozenset[str] = frozenset(
    {
        Liquidity.NORMAL.value,
        Liquidity.STRESS.value,
        Liquidity.UNKNOWN.value,
        REASON_BYPASSED_NO_HISTORICAL_L2,
    }
)

_FACTOR_WINDOW_ERROR_CODES: tuple[str, ...] = (
    "FACTOR_WARMUP_INSUFFICIENT",
    "FACTOR_BAR_NOT_FINAL_OR_VISIBLE",
    "FACTOR_INVALID_OHLCV",
    "FACTOR_INVALID_BAR_TIME",
    "FACTOR_STALE_OR_GAPPED",
)

CERTIFIED_STRATEGY_IDS: frozenset[str] = frozenset(
    {
        TREND_PULLBACK_SHADOW_V1,
        SWEEP_RECLAIM_SHADOW_V1,
        SQUEEZE_OI_SHADOW_V1,
        SWING_SHORT_TREND_V1,
        SWING_MEDIUM_TREND_V1,
    }
)

CERTIFIED_V2_REASON_CODES: frozenset[str] = frozenset(
    {
        "ADMITTED",
        "NO_MATCHING_MECHANISM",
        "TRANSITION",
        "UNKNOWN_REGIME",
        f"LIQUIDITY_{Liquidity.STRESS.value}",
        f"LIQUIDITY_{Liquidity.UNKNOWN.value}",
        "FACTOR_STALE_CUTOFF",
        *_FACTOR_WINDOW_ERROR_CODES,
    }
)

CERTIFIED_V3_REASON_CODES: frozenset[str] = frozenset(
    {
        REASON_INSUFFICIENT_1D_WARMUP_LT_64,
        REASON_INSUFFICIENT_4H_WARMUP_LT_64,
        REASON_PROVISIONAL_DEPTH_HEURISTIC,
        REASON_PROVISIONAL_TOP5_DEPTH_BELOW_THRESHOLD,
        REASON_BYPASSED_NO_HISTORICAL_L2,
        REASON_V3_COMPRESSION_COIL,
        REASON_V3_COMPRESSION_RELEASE,
        REASON_SHOCK_1D_ACTIVE,
        REASON_SHOCK_1D_COOLDOWN,
        REASON_SHOCK_1D_COOLDOWN_AFTERSHOCK,
        REASON_SHOCK_4H_ACTIVE,
        REASON_SHOCK_4H_COOLDOWN,
        REASON_SHOCK_4H_COOLDOWN_AFTERSHOCK,
        REASON_HIGH_VOL_EXCLUSION,
        REASON_DRIFTING_RANGE,
        REASON_OPPOSING_TREND,
        REASON_LOCAL_BREAKOUT_IN_MACRO_RANGE,
        REASON_UNCONFIRMED_TRANSITION,
        "ALIGNED_1D_4H_TREND",
        "MACRO_TREND_LOCAL_NEUTRAL_RANGE_PULLBACK",
        "STRICT_A3_PURE_RANGE",
        f"LIQUIDITY_{Liquidity.STRESS.value}",
        f"LIQUIDITY_{Liquidity.UNKNOWN.value}",
        "NON_POSITIVE_ATR_1D",
        "NON_POSITIVE_ATR_4H",
        "FACTOR_STALE_CUTOFF",
        *_FACTOR_WINDOW_ERROR_CODES,
        *(f"{code}_1D" for code in _FACTOR_WINDOW_ERROR_CODES),
        *(f"{code}_4H" for code in _FACTOR_WINDOW_ERROR_CODES),
    }
)

CERTIFIED_DIVERGENCE_CODES: frozenset[str] = frozenset(
    {
        "V3_INSUFFICIENT_WARMUP",
        "V2_DRIFTING_RANGE_SWEEP_LEAK",
        "V3_RH1_PULLBACK_CONTINUATION",
        "COMPRESSION_THRESHOLD_GAP_0_65_VS_0_70",
        "V3_COMPRESSION_RELEASE_BAR",
        "V3_SHOCK_COOLDOWN_ACTIVE",
        "V3_HIGH_VOL_EXCLUSION",
        "V3_STAGE2A_L2_BYPASS",
        "PROVISIONAL_DEPTH_HEURISTIC_FLAGGED",
        "ADMISSION_DIVERGENCE",
        "AGREEMENT",
    }
)


def _require_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise StrategyContractError("INVALID_BOOLEAN", field_name)
    return value


def _require_non_negative_int(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise StrategyContractError("INVALID_NON_NEGATIVE_INT", field_name)
    return value


def _require_str_tuple(value: object, field_name: str, *, allow_empty_item: bool = False) -> tuple[str, ...]:
    if type(value) is not tuple:
        raise StrategyContractError("INVALID_TUPLE", field_name)
    for item in value:
        if type(item) is not str or (not allow_empty_item and not item):
            raise StrategyContractError("INVALID_TUPLE_ELEMENT", field_name)
    return value


def _require_allowlisted_str(value: object, allowed: frozenset[str], error_code: str, field_name: str) -> str:
    if type(value) is not str or value not in allowed:
        raise StrategyContractError(error_code, f"{field_name}={value!r}")
    return value


def _require_allowlisted_tuple(
    value: object,
    allowed: frozenset[str],
    error_code: str,
    field_name: str,
    *,
    require_unique: bool = True,
) -> tuple[str, ...]:
    items = _require_str_tuple(value, field_name)
    seen: set[str] = set()
    for item in items:
        if item not in allowed:
            raise StrategyContractError(error_code, f"{field_name}={item!r}")
        if require_unique and item in seen:
            raise StrategyContractError("DUPLICATE_TUPLE_ELEMENT", f"{field_name}={item!r}")
        seen.add(item)
    return items


def _compute_admission_diff(
    v2_ids: tuple[str, ...],
    v3_ids: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...], bool]:
    v2_set = frozenset(v2_ids)
    v3_set = frozenset(v3_ids)
    v2_only = tuple(sid for sid in v2_ids if sid not in v3_set)
    v3_only = tuple(sid for sid in v3_ids if sid not in v2_set)
    return v2_only, v3_only, v2_set == v3_set


def _require_optional_finite_decimal(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, Decimal) or not value.is_finite():
        raise StrategyContractError("INVALID_DECIMAL", field_name)
    return value


def _canonical_json_dumps(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        _normalize_for_json(dict(payload)),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _compute_record_digest(payload_without_digest: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_dumps(payload_without_digest).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ShadowTelemetryConfig:
    """Immutable opt-in configuration for V3-Core passive shadow telemetry.

    ``enabled`` defaults strictly to ``False`` (``DEFAULT_OFF``).
    """

    enabled: bool = DEFAULT_ENABLED
    liquidity_mode: LiquidityModeV3 = LiquidityModeV3.LIVE_L2_STRICT
    ref_notional_usdt: Decimal = DEFAULT_REF_NOTIONAL_USDT
    max_records: int = DEFAULT_MAX_RECORDS

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "enabled")
        if not isinstance(self.liquidity_mode, LiquidityModeV3):
            raise StrategyContractError("INVALID_LIQUIDITY_MODE", repr(self.liquidity_mode))
        if not isinstance(self.ref_notional_usdt, Decimal) or not self.ref_notional_usdt.is_finite():
            raise StrategyContractError("INVALID_DECIMAL", "ref_notional_usdt")
        if self.ref_notional_usdt < Decimal(0):
            raise StrategyContractError("NEGATIVE_REF_NOTIONAL", repr(self.ref_notional_usdt))
        if type(self.max_records) is not int or self.max_records < 1:
            raise StrategyContractError("INVALID_MAX_RECORDS", repr(self.max_records))

    @property
    def telemetry_mode(self) -> str:
        return MODE_PASSIVE_SHADOW if self.enabled else MODE_DISABLED


@dataclass(frozen=True, slots=True)
class V3ShadowTelemetryRecord:
    """Immutable, secret-free side-by-side V2-vs-V3 passive shadow telemetry record."""

    cycle_ms: int
    symbol: str
    observed_1d_bars: int
    observed_4h_bars: int
    v3_warmup_ok: bool
    v2_direction: str
    v2_structure: str
    v2_volatility: str
    v2_liquidity: str
    v2_reason: str
    v2_eligible_strategy_ids: tuple[str, ...]
    v3_state: str
    v3_state_code: str
    v3_direction: str
    v3_direction_1d: str
    v3_direction_4h: str
    v3_structure_1d: str
    v3_structure_4h: str
    v3_vol_state_4h: str
    v3_er_1d: Decimal | None
    v3_er_4h: Decimal | None
    v3_vol_ratio_4h: Decimal | None
    v3_shock_active: bool
    v3_compression_active: bool
    v3_comp_release_bar: bool
    v3_eligible_strategy_ids: tuple[str, ...]
    v3_reason_codes: tuple[str, ...]
    liquidity_mode: str
    liquidity_status: str
    provisional_liquidity_heuristic_ok: bool | None
    observed_cost_scientific_qualification: bool
    direction_match: bool
    direction_diff: str
    state_diff: str
    admission_parity: bool
    v2_only_strategy_ids: tuple[str, ...]
    v3_only_strategy_ids: tuple[str, ...]
    divergence_codes: tuple[str, ...]
    record_sha256: str = ""
    schema_version: str = SCHEMA_VERSION
    telemetry_mode: str = MODE_PASSIVE_SHADOW
    authority_tag: str = NON_AUTHORITATIVE_TAG
    b2_exemption_tag: str = B2_EXEMPTION_TAG
    warmup_required_bars: int = WARMUP_V3
    provisional_liquidity_tag: str = PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise StrategyContractError("INVALID_SCHEMA_VERSION", repr(self.schema_version))
        if self.telemetry_mode != MODE_PASSIVE_SHADOW:
            raise StrategyContractError("INVALID_TELEMETRY_MODE", repr(self.telemetry_mode))
        if self.authority_tag != NON_AUTHORITATIVE_TAG:
            raise StrategyContractError("INVALID_AUTHORITY_TAG", repr(self.authority_tag))
        if self.b2_exemption_tag != B2_EXEMPTION_TAG:
            raise StrategyContractError("INVALID_B2_EXEMPTION_TAG", repr(self.b2_exemption_tag))
        if self.warmup_required_bars != WARMUP_V3:
            raise StrategyContractError("INVALID_WARMUP_REQUIRED_BARS", repr(self.warmup_required_bars))
        if self.provisional_liquidity_tag != PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL:
            raise StrategyContractError(
                "INVALID_PROVISIONAL_LIQUIDITY_TAG", repr(self.provisional_liquidity_tag)
            )
        _require_non_negative_int(self.cycle_ms, "cycle_ms")
        require_symbol(self.symbol)
        _require_non_negative_int(self.observed_1d_bars, "observed_1d_bars")
        _require_non_negative_int(self.observed_4h_bars, "observed_4h_bars")
        for flag_name in (
            "v3_warmup_ok",
            "v3_shock_active",
            "v3_compression_active",
            "v3_comp_release_bar",
            "observed_cost_scientific_qualification",
            "direction_match",
            "admission_parity",
        ):
            _require_bool(getattr(self, flag_name), flag_name)
        if self.provisional_liquidity_heuristic_ok is not None:
            _require_bool(self.provisional_liquidity_heuristic_ok, "provisional_liquidity_heuristic_ok")

        # Enforce closed certified enum vocabularies.
        _require_allowlisted_str(self.v2_direction, _VALID_DIRECTIONS, "INVALID_DIRECTION", "v2_direction")
        _require_allowlisted_str(self.v2_structure, _VALID_STRUCTURES, "INVALID_STRUCTURE", "v2_structure")
        _require_allowlisted_str(self.v2_volatility, _VALID_VOLATILITIES, "INVALID_VOLATILITY", "v2_volatility")
        _require_allowlisted_str(self.v2_liquidity, _VALID_LIQUIDITIES, "INVALID_LIQUIDITY", "v2_liquidity")
        _require_allowlisted_str(
            self.v2_reason, CERTIFIED_V2_REASON_CODES, "UNTRUSTED_V2_REASON_CODE", "v2_reason"
        )
        _require_allowlisted_str(self.v3_state, _VALID_V3_STATES, "INVALID_REGIME_STATE_V3", "v3_state")
        v3_state_enum = RegimeStateV3(self.v3_state)
        if self.v3_state_code != STATE_CODES_V3[v3_state_enum]:
            raise StrategyContractError("INVALID_STATE_CODE_V3", repr(self.v3_state_code))
        _require_allowlisted_str(self.v3_direction, _VALID_DIRECTIONS, "INVALID_DIRECTION", "v3_direction")
        _require_allowlisted_str(self.v3_direction_1d, _VALID_DIRECTIONS, "INVALID_DIRECTION", "v3_direction_1d")
        _require_allowlisted_str(self.v3_direction_4h, _VALID_DIRECTIONS, "INVALID_DIRECTION", "v3_direction_4h")
        _require_allowlisted_str(self.v3_structure_1d, _VALID_STRUCTURES, "INVALID_STRUCTURE", "v3_structure_1d")
        _require_allowlisted_str(self.v3_structure_4h, _VALID_STRUCTURES, "INVALID_STRUCTURE", "v3_structure_4h")
        _require_allowlisted_str(self.v3_vol_state_4h, _VALID_V3_VOL_STATES, "INVALID_VOL_STATE_4H", "v3_vol_state_4h")
        _require_allowlisted_str(
            self.liquidity_mode, _VALID_LIQUIDITY_MODES, "INVALID_LIQUIDITY_MODE", "liquidity_mode"
        )
        _require_allowlisted_str(
            self.liquidity_status, _VALID_V3_LIQUIDITY_STATUSES, "INVALID_LIQUIDITY_STATUS", "liquidity_status"
        )

        for dec_field in ("v3_er_1d", "v3_er_4h", "v3_vol_ratio_4h"):
            _require_optional_finite_decimal(getattr(self, dec_field), dec_field)

        # Enforce allowlisted strategy IDs, V3 reason codes, and divergence codes.
        _require_allowlisted_tuple(
            self.v2_eligible_strategy_ids,
            CERTIFIED_STRATEGY_IDS,
            "UNTRUSTED_STRATEGY_ID",
            "v2_eligible_strategy_ids",
        )
        _require_allowlisted_tuple(
            self.v3_eligible_strategy_ids,
            CERTIFIED_STRATEGY_IDS,
            "UNTRUSTED_STRATEGY_ID",
            "v3_eligible_strategy_ids",
        )
        _require_allowlisted_tuple(
            self.v2_only_strategy_ids,
            CERTIFIED_STRATEGY_IDS,
            "UNTRUSTED_STRATEGY_ID",
            "v2_only_strategy_ids",
        )
        _require_allowlisted_tuple(
            self.v3_only_strategy_ids,
            CERTIFIED_STRATEGY_IDS,
            "UNTRUSTED_STRATEGY_ID",
            "v3_only_strategy_ids",
        )
        _require_allowlisted_tuple(
            self.v3_reason_codes,
            CERTIFIED_V3_REASON_CODES,
            "UNTRUSTED_V3_REASON_CODE",
            "v3_reason_codes",
        )
        _require_allowlisted_tuple(
            self.divergence_codes,
            CERTIFIED_DIVERGENCE_CODES,
            "UNTRUSTED_DIVERGENCE_CODE",
            "divergence_codes",
        )

        # Enforce V3 state <-> admission matrix invariant.
        if self.v3_eligible_strategy_ids != SHADOW_ADMISSION_MATRIX_V3[v3_state_enum]:
            raise StrategyContractError("INCONSISTENT_V3_ADMISSION_FOR_STATE", repr(self.v3_state))

        # Enforce all derived difference & admission parity invariants.
        expected_dir_match = self.v2_direction == self.v3_direction
        if self.direction_match != expected_dir_match:
            raise StrategyContractError("INCONSISTENT_DIRECTION_MATCH")
        expected_dir_diff = "MATCH" if expected_dir_match else f"{self.v2_direction}->{self.v3_direction}"
        if self.direction_diff != expected_dir_diff:
            raise StrategyContractError("INCONSISTENT_DIRECTION_DIFF", repr(self.direction_diff))
        expected_state_diff = (
            f"{self.v2_structure}/{self.v2_volatility}->{self.v3_state_code}:{self.v3_state}"
        )
        if self.state_diff != expected_state_diff:
            raise StrategyContractError("INCONSISTENT_STATE_DIFF", repr(self.state_diff))

        expected_v2_only, expected_v3_only, expected_parity = _compute_admission_diff(
            self.v2_eligible_strategy_ids,
            self.v3_eligible_strategy_ids,
        )
        if self.v2_only_strategy_ids != expected_v2_only:
            raise StrategyContractError("INCONSISTENT_V2_ONLY_STRATEGIES")
        if self.v3_only_strategy_ids != expected_v3_only:
            raise StrategyContractError("INCONSISTENT_V3_ONLY_STRATEGIES")
        if self.admission_parity != expected_parity:
            raise StrategyContractError("INCONSISTENT_ADMISSION_PARITY")

        expected_digest = _compute_record_digest(self._payload_without_digest())
        if not self.record_sha256:
            object.__setattr__(self, "record_sha256", expected_digest)
        elif self.record_sha256 != expected_digest:
            raise StrategyContractError("RECORD_DIGEST_MISMATCH", repr(self.record_sha256))

    def _payload_without_digest(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "telemetry_mode": self.telemetry_mode,
                "authority_tag": self.authority_tag,
                "b2_exemption_tag": self.b2_exemption_tag,
                "cycle_ms": self.cycle_ms,
                "symbol": self.symbol,
                "warmup": {
                    "required_bars": self.warmup_required_bars,
                    "observed_1d_bars": self.observed_1d_bars,
                    "observed_4h_bars": self.observed_4h_bars,
                    "v3_warmup_ok": self.v3_warmup_ok,
                },
                "v2": {
                    "direction": self.v2_direction,
                    "structure": self.v2_structure,
                    "volatility": self.v2_volatility,
                    "liquidity": self.v2_liquidity,
                    "reason": self.v2_reason,
                    "eligible_strategy_ids": list(self.v2_eligible_strategy_ids),
                },
                "v3": {
                    "state": self.v3_state,
                    "state_code": self.v3_state_code,
                    "direction": self.v3_direction,
                    "direction_1d": self.v3_direction_1d,
                    "direction_4h": self.v3_direction_4h,
                    "structure_1d": self.v3_structure_1d,
                    "structure_4h": self.v3_structure_4h,
                    "vol_state_4h": self.v3_vol_state_4h,
                    "er_1d": self.v3_er_1d,
                    "er_4h": self.v3_er_4h,
                    "vol_ratio_4h": self.v3_vol_ratio_4h,
                    "shock_active": self.v3_shock_active,
                    "compression_active": self.v3_compression_active,
                    "comp_release_bar": self.v3_comp_release_bar,
                    "eligible_strategy_ids": list(self.v3_eligible_strategy_ids),
                    "reason_codes": list(self.v3_reason_codes),
                },
                "liquidity_telemetry": {
                    "liquidity_mode": self.liquidity_mode,
                    "liquidity_status": self.liquidity_status,
                    "provisional_liquidity_heuristic_ok": self.provisional_liquidity_heuristic_ok,
                    "provisional_liquidity_tag": self.provisional_liquidity_tag,
                    "observed_cost_scientific_qualification": self.observed_cost_scientific_qualification,
                },
                "diff": {
                    "direction_match": self.direction_match,
                    "direction_diff": self.direction_diff,
                    "state_diff": self.state_diff,
                    "admission_parity": self.admission_parity,
                    "v2_only_strategy_ids": list(self.v2_only_strategy_ids),
                    "v3_only_strategy_ids": list(self.v3_only_strategy_ids),
                    "divergence_codes": list(self.divergence_codes),
                },
            }
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return a fresh float-free, secret-free JSON-serializable dictionary."""
        payload = self._payload_without_digest()
        payload["record_sha256"] = self.record_sha256
        return payload

    def to_canonical_json(self) -> str:
        """Return deterministic canonical JSON text (no floats, no NaN/Inf)."""
        return _canonical_json_dumps(self.to_canonical_dict())


def _validate_external_comparison(
    inputs: StrategyEvaluationInput,
    comparison: RouterComparisonV2V3,
    *,
    router_v2: RegimeRouterV2 | None,
    router_v3: RegimeRouterV3 | None,
    liquidity_mode: LiquidityModeV3,
    ref_notional_usdt: Decimal,
) -> RouterComparisonV2V3:
    """Fail-closed validation of an externally supplied ``RouterComparisonV2V3``."""
    if not isinstance(comparison, RouterComparisonV2V3):
        raise StrategyContractError("INVALID_ROUTER_COMPARISON", type(comparison).__name__)
    if comparison.schema_version != COMPARISON_SCHEMA_VERSION:
        raise StrategyContractError("INVALID_COMPARISON_SCHEMA_VERSION", repr(comparison.schema_version))
    if not isinstance(comparison.v2_route, RegimeRouteV2):
        raise StrategyContractError("INVALID_V2_ROUTE", type(comparison.v2_route).__name__)
    if not isinstance(comparison.v3_snapshot, RegimeSnapshotV3):
        raise StrategyContractError("INVALID_V3_SNAPSHOT", type(comparison.v3_snapshot).__name__)

    # 1) Outer & nested symbol / cycle_ms identity across inputs, V2, and V3.
    if comparison.cycle_ms != inputs.cycle_ms or comparison.symbol != inputs.symbol:
        raise StrategyContractError(
            "COMPARISON_INPUT_MISMATCH",
            f"comp=({comparison.cycle_ms},{comparison.symbol}) inputs=({inputs.cycle_ms},{inputs.symbol})",
        )
    if comparison.v2_route.cycle_ms != inputs.cycle_ms:
        raise StrategyContractError(
            "NESTED_V2_CYCLE_MISMATCH",
            f"v2_cycle_ms={comparison.v2_route.cycle_ms} expected={inputs.cycle_ms}",
        )
    if comparison.v3_snapshot.cycle_ms != inputs.cycle_ms or comparison.v3_snapshot.symbol != inputs.symbol:
        raise StrategyContractError(
            "NESTED_V3_IDENTITY_MISMATCH",
            f"v3=({comparison.v3_snapshot.cycle_ms},{comparison.v3_snapshot.symbol}) "
            f"expected=({inputs.cycle_ms},{inputs.symbol})",
        )

    # 2) Certified allowlisted reason and divergence codes (reject untrusted text).
    _require_allowlisted_str(
        comparison.v2_route.reason,
        CERTIFIED_V2_REASON_CODES,
        "UNTRUSTED_V2_REASON_CODE",
        "v2_route.reason",
    )
    _require_allowlisted_tuple(
        comparison.v3_snapshot.reason_codes,
        CERTIFIED_V3_REASON_CODES,
        "UNTRUSTED_V3_REASON_CODE",
        "v3_snapshot.reason_codes",
    )
    _require_allowlisted_tuple(
        comparison.divergence_codes,
        CERTIFIED_DIVERGENCE_CODES,
        "UNTRUSTED_DIVERGENCE_CODE",
        "divergence_codes",
    )

    # 3) Nested admission sets & derived parity/diff consistency.
    if comparison.v2_eligible_strategy_ids != comparison.v2_route.eligible_strategy_ids:
        raise StrategyContractError("COMPARISON_V2_ELIGIBLE_MISMATCH")
    if comparison.v3_eligible_strategy_ids != comparison.v3_snapshot.eligible_strategy_ids:
        raise StrategyContractError("COMPARISON_V3_ELIGIBLE_MISMATCH")
    _require_allowlisted_tuple(
        comparison.v2_eligible_strategy_ids,
        CERTIFIED_STRATEGY_IDS,
        "UNTRUSTED_STRATEGY_ID",
        "v2_eligible_strategy_ids",
    )
    _require_allowlisted_tuple(
        comparison.v3_eligible_strategy_ids,
        CERTIFIED_STRATEGY_IDS,
        "UNTRUSTED_STRATEGY_ID",
        "v3_eligible_strategy_ids",
    )
    expected_v2_only, expected_v3_only, expected_parity = _compute_admission_diff(
        comparison.v2_eligible_strategy_ids,
        comparison.v3_eligible_strategy_ids,
    )
    if comparison.v2_only_strategy_ids != expected_v2_only:
        raise StrategyContractError("INCONSISTENT_V2_ONLY_STRATEGIES")
    if comparison.v3_only_strategy_ids != expected_v3_only:
        raise StrategyContractError("INCONSISTENT_V3_ONLY_STRATEGIES")
    if type(comparison.admission_parity) is not bool or comparison.admission_parity != expected_parity:
        raise StrategyContractError("INCONSISTENT_ADMISSION_PARITY")

    # 4) Exact canonical router certification against inputs.
    canonical = compare_v2_v3(
        inputs,
        router_v2=router_v2,
        router_v3=router_v3,
        liquidity_mode=liquidity_mode,
        ref_notional_usdt=ref_notional_usdt,
    )
    if comparison != canonical:
        raise StrategyContractError("COMPARISON_NOT_CERTIFIED_FOR_INPUTS")
    return canonical


def build_v3_shadow_telemetry_record(
    inputs: StrategyEvaluationInput,
    *,
    comparison: RouterComparisonV2V3 | None = None,
    router_v2: RegimeRouterV2 | None = None,
    router_v3: RegimeRouterV3 | None = None,
    liquidity_mode: LiquidityModeV3 = LiquidityModeV3.LIVE_L2_STRICT,
    ref_notional_usdt: Decimal = DEFAULT_REF_NOTIONAL_USDT,
) -> V3ShadowTelemetryRecord:
    """Build one immutable, deterministic V2-vs-V3 shadow telemetry record.

    Wraps ``compare_v2_v3(...)`` without mutating ``inputs`` or altering V2
    routing decisions. Any externally supplied ``comparison`` is strictly
    validated for nested identity, certified reason/divergence vocabularies,
    derived admission parity, and canonical ``compare_v2_v3(inputs, ...)``
    equivalence before serialization.
    """
    if not isinstance(inputs, StrategyEvaluationInput):
        raise StrategyContractError("INVALID_EVALUATION_INPUT", type(inputs).__name__)
    if router_v2 is not None and not isinstance(router_v2, RegimeRouterV2):
        raise StrategyContractError("INVALID_ROUTER_V2", type(router_v2).__name__)
    if router_v3 is not None and not isinstance(router_v3, RegimeRouterV3):
        raise StrategyContractError("INVALID_ROUTER_V3", type(router_v3).__name__)
    if not isinstance(liquidity_mode, LiquidityModeV3):
        raise StrategyContractError("INVALID_LIQUIDITY_MODE", repr(liquidity_mode))
    if not isinstance(ref_notional_usdt, Decimal) or not ref_notional_usdt.is_finite():
        raise StrategyContractError("INVALID_DECIMAL", "ref_notional_usdt")
    if ref_notional_usdt < Decimal(0):
        raise StrategyContractError("NEGATIVE_REF_NOTIONAL", repr(ref_notional_usdt))

    if comparison is None:
        comp = compare_v2_v3(
            inputs,
            router_v2=router_v2,
            router_v3=router_v3,
            liquidity_mode=liquidity_mode,
            ref_notional_usdt=ref_notional_usdt,
        )
    else:
        comp = _validate_external_comparison(
            inputs,
            comparison,
            router_v2=router_v2,
            router_v3=router_v3,
            liquidity_mode=liquidity_mode,
            ref_notional_usdt=ref_notional_usdt,
        )

    v2_state = comp.v2_route.state
    v3_snap = comp.v3_snapshot
    v2_dir = v2_state.direction.value
    v3_dir = v3_snap.direction.value
    dir_match = v2_dir == v3_dir
    dir_diff = "MATCH" if dir_match else f"{v2_dir}->{v3_dir}"
    state_diff = (
        f"{v2_state.structure.value}/{v2_state.volatility.value}"
        f"->{v3_snap.state_code}:{v3_snap.state.value}"
    )
    v2_only, v3_only, admission_parity = _compute_admission_diff(
        comp.v2_eligible_strategy_ids,
        comp.v3_eligible_strategy_ids,
    )

    observed_1d = len(inputs.bars.get("1d", ()))
    observed_4h = len(inputs.bars.get("4h", ()))

    return V3ShadowTelemetryRecord(
        cycle_ms=comp.cycle_ms,
        symbol=comp.symbol,
        observed_1d_bars=observed_1d,
        observed_4h_bars=observed_4h,
        v3_warmup_ok=v3_snap.warmup_ok,
        v2_direction=v2_dir,
        v2_structure=v2_state.structure.value,
        v2_volatility=v2_state.volatility.value,
        v2_liquidity=v2_state.liquidity.value,
        v2_reason=comp.v2_route.reason,
        v2_eligible_strategy_ids=comp.v2_eligible_strategy_ids,
        v3_state=v3_snap.state.value,
        v3_state_code=v3_snap.state_code,
        v3_direction=v3_dir,
        v3_direction_1d=v3_snap.direction_1d.value,
        v3_direction_4h=v3_snap.direction_4h.value,
        v3_structure_1d=v3_snap.structure_1d.value,
        v3_structure_4h=v3_snap.structure_4h.value,
        v3_vol_state_4h=v3_snap.vol_state_4h.value,
        v3_er_1d=v3_snap.er_1d,
        v3_er_4h=v3_snap.er_4h,
        v3_vol_ratio_4h=v3_snap.vol_ratio_4h,
        v3_shock_active=v3_snap.shock_active,
        v3_compression_active=v3_snap.compression_active,
        v3_comp_release_bar=v3_snap.comp_release_bar,
        v3_eligible_strategy_ids=comp.v3_eligible_strategy_ids,
        v3_reason_codes=v3_snap.reason_codes,
        liquidity_mode=v3_snap.liquidity_mode.value,
        liquidity_status=v3_snap.liquidity_status,
        provisional_liquidity_heuristic_ok=v3_snap.liquidity_heuristic_ok,
        observed_cost_scientific_qualification=v3_snap.observed_cost_scientific_qualification,
        direction_match=dir_match,
        direction_diff=dir_diff,
        state_diff=state_diff,
        admission_parity=admission_parity,
        v2_only_strategy_ids=v2_only,
        v3_only_strategy_ids=v3_only,
        divergence_codes=comp.divergence_codes,
    )


class RegimeV3ShadowTelemetryRecorder:
    """Bounded, opt-in, strictly ``DEFAULT_OFF`` passive shadow telemetry recorder.

    Never alters V2 routing, strategy eligibility, or Frozen B2. Performs zero
    filesystem, network, or wall-clock I/O.
    """

    def __init__(
        self,
        config: ShadowTelemetryConfig | None = None,
        *,
        router_v2: RegimeRouterV2 | None = None,
        router_v3: RegimeRouterV3 | None = None,
    ) -> None:
        cfg = ShadowTelemetryConfig() if config is None else config
        if not isinstance(cfg, ShadowTelemetryConfig):
            raise StrategyContractError("INVALID_TELEMETRY_CONFIG", type(cfg).__name__)
        if router_v2 is not None and not isinstance(router_v2, RegimeRouterV2):
            raise StrategyContractError("INVALID_ROUTER_V2", type(router_v2).__name__)
        if router_v3 is not None and not isinstance(router_v3, RegimeRouterV3):
            raise StrategyContractError("INVALID_ROUTER_V3", type(router_v3).__name__)

        self._config = cfg
        self._router_v2 = router_v2 or RegimeRouterV2()
        self._router_v3 = router_v3 or RegimeRouterV3(
            liquidity_mode=cfg.liquidity_mode,
            ref_notional_usdt=cfg.ref_notional_usdt,
        )
        self._records: list[V3ShadowTelemetryRecord] = []
        self._total_recorded: int = 0
        self._dropped_records: int = 0

    @property
    def config(self) -> ShadowTelemetryConfig:
        return self._config

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def records(self) -> tuple[V3ShadowTelemetryRecord, ...]:
        return tuple(self._records)

    @property
    def total_recorded(self) -> int:
        return self._total_recorded

    @property
    def dropped_records(self) -> int:
        return self._dropped_records

    def record_cycle(
        self,
        inputs: StrategyEvaluationInput,
        *,
        v2_route: RegimeRouteV2 | None = None,
    ) -> V3ShadowTelemetryRecord | None:
        """Passively record one V2-vs-V3 parity snapshot when opted in.

        Returns ``None`` immediately with zero V3 execution when ``DEFAULT_OFF``.
        """
        if not self._config.enabled:
            return None
        if not isinstance(inputs, StrategyEvaluationInput):
            raise StrategyContractError("INVALID_EVALUATION_INPUT", type(inputs).__name__)
        if v2_route is not None and not isinstance(v2_route, RegimeRouteV2):
            raise StrategyContractError("INVALID_V2_ROUTE", type(v2_route).__name__)

        comparison = compare_v2_v3(
            inputs,
            router_v2=self._router_v2,
            router_v3=self._router_v3,
            liquidity_mode=self._config.liquidity_mode,
            ref_notional_usdt=self._config.ref_notional_usdt,
        )
        if v2_route is not None and comparison.v2_route != v2_route:
            raise StrategyContractError("V2_PASSTHROUGH_DRIFT_DETECTED")

        record = build_v3_shadow_telemetry_record(
            inputs,
            comparison=comparison,
            router_v2=self._router_v2,
            router_v3=self._router_v3,
            liquidity_mode=self._config.liquidity_mode,
            ref_notional_usdt=self._config.ref_notional_usdt,
        )
        if len(self._records) >= self._config.max_records:
            self._records.pop(0)
            self._dropped_records += 1
        self._records.append(record)
        self._total_recorded += 1
        return record

    def observe_with_v2_passthrough(
        self,
        inputs: StrategyEvaluationInput,
    ) -> tuple[RegimeRouteV2, V3ShadowTelemetryRecord | None]:
        """Compute unmodified V2 route and optionally attach passive V3 shadow record.

        Guarantees that the returned ``RegimeRouteV2`` is bit-for-bit identical
        whether shadow telemetry is ``DEFAULT_OFF`` or opted in.
        """
        v2_route = self._router_v2.route(inputs)
        record = self.record_cycle(inputs, v2_route=v2_route)
        return v2_route, record

    def export_canonical_json_lines(self) -> tuple[str, ...]:
        """Return immutable tuple of canonical JSON lines for all buffered records."""
        return tuple(rec.to_canonical_json() for rec in self._records)

    def summary(self) -> Mapping[str, Any]:
        """Return an immutable, float-free aggregate telemetry summary."""
        state_counts: dict[str, int] = {state.value: 0 for state in RegimeStateV3}
        divergence_counts: dict[str, int] = {}
        symbols: set[str] = set()
        warmup_ok = 0
        insufficient_warmup = 0
        admission_parity = 0
        direction_match = 0
        provisional_flagged = 0

        for rec in self._records:
            symbols.add(rec.symbol)
            state_counts[rec.v3_state] = state_counts.get(rec.v3_state, 0) + 1
            if rec.v3_warmup_ok:
                warmup_ok += 1
            if rec.v3_state == RegimeStateV3.INSUFFICIENT_WARMUP.value:
                insufficient_warmup += 1
            if rec.admission_parity:
                admission_parity += 1
            if rec.direction_match:
                direction_match += 1
            if rec.provisional_liquidity_heuristic_ok is False:
                provisional_flagged += 1
            for code in rec.divergence_codes:
                divergence_counts[code] = divergence_counts.get(code, 0) + 1

        stored = len(self._records)
        return MappingProxyType(
            {
                "schema_version": SUMMARY_SCHEMA_VERSION,
                "enabled": self._config.enabled,
                "telemetry_mode": self._config.telemetry_mode,
                "authority_tag": NON_AUTHORITATIVE_TAG,
                "b2_exemption_tag": B2_EXEMPTION_TAG,
                "total_recorded": self._total_recorded,
                "stored_records": stored,
                "dropped_records": self._dropped_records,
                "warmup_ok_count": warmup_ok,
                "insufficient_warmup_count": insufficient_warmup,
                "admission_parity_count": admission_parity,
                "admission_divergence_count": stored - admission_parity,
                "direction_match_count": direction_match,
                "provisional_depth_flagged_count": provisional_flagged,
                "v3_state_counts": MappingProxyType(state_counts),
                "divergence_code_counts": MappingProxyType(dict(sorted(divergence_counts.items()))),
                "symbols": tuple(sorted(symbols)),
            }
        )
