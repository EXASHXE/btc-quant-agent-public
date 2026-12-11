"""Versioned v1.5 strategy candidate descriptors and opt-in portfolio conflict specs.

Implements Wave 1 Track C (``PKG-V15-STRATEGY-SCORING-CORE-20261205``):

- Clean, immutable, versioned candidate descriptors and theoretical regime
  compatibility metadata (explicitly tagged as theoretical compatibility, NEVER
  calibrated win probabilities) for:
  1. ``SIMPLE_DONCHIAN_ATR_BASELINE_V1`` (96h)
  2. ``RH1_SWING_SHORT_48H_V1`` (48h)
  3. ``PURE_RANGE_SWEEP_12H_24H_V1`` (12h/24h)
  4. ``PRICE_ONLY_SQUEEZE_48H_V1`` (48h; strictly price-only, distinct from
     ``SQUEEZE_OI_SHADOW_V1``, preserving V2 ``Volatility.LOW < 0.70`` vs V3
     ``< 0.65`` compression threshold distinction).
- Deterministic, strictly opt-in / policy-parameterized portfolio conflict
  specification helpers (same-symbol exclusivity, opposing-direction conflict
  flags, deterministic priority tie-break, and exact UTC 8-hour funding reserve
  specifications) that NEVER change default production allocation or Fixed-R
  sizing authority.

Pure Python stdlib + internal ``quant_core`` imports only; exact ``Decimal``
under ``@exact``; zero binary float literals; zero network, filesystem, or
wall-clock I/O; zero direct imports of unmerged Track B source.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal

from quant_core.market_context.contracts import ONE, ZERO, exact
from quant_core.strategy_contracts import (
    HOUR_MS,
    AdvisoryEligibility,
    EconomicStatus,
    HorizonLane,
    StrategyContractError,
    _normalize_for_json,
    canonical_sha256,
    require_contract,
    require_exact_int,
    require_strategy_id,
    require_symbol,
    require_version,
)

from .opportunity_scoring_v2 import (
    ADMISSION_STATUS_ECONOMICALLY_VERIFIED,
    ADMISSION_STATUS_INCOMPLETE_RESEARCH_ONLY,
    ADMISSION_STATUS_REJECTED,
    COMPRESSION_SEMANTICS_V3,
    FROZEN_B2_EXEMPT_STRATEGY_ID,
    FUNDING_SETTLEMENT_INTERVAL_HOURS,
    PRICE_ONLY_SQUEEZE_48H_ID,
    PURE_RANGE_SWEEP_12H_24H_ID,
    REGIME_V3_ADMITTING_STATES,
    REGIME_V3_PRIMARY_STATES,
    RESEARCH_CANDIDATE_ADMISSION_MATRIX_V2,
    RH1_SWING_SHORT_48H_ID,
    SIMPLE_DONCHIAN_ATR_BASELINE_ID,
    VALID_TRADE_DIRECTIONS,
    ActiveExposureV2,
    AdmissionStatusV2,
    RegimeSnapshotV3Protocol,
    conservative_funding_settlement_ceiling,
    count_utc_8h_funding_settlements,
    validate_regime_snapshot_v3,
)
from .regime_router import SQUEEZE_OI_SHADOW_V1, SWEEP_RECLAIM_SHADOW_V1

CANDIDATE_POOL_SCHEMA_V2 = "QUANT_STRATEGY_CANDIDATE_POOL_V2"
CANDIDATE_DESCRIPTOR_SCHEMA_V2 = "QUANT_STRATEGY_CANDIDATE_DESCRIPTOR_V2"
FUNDING_RESERVE_SPEC_SCHEMA_V2 = "QUANT_FUNDING_RESERVE_SPEC_V2"
PORTFOLIO_CONFLICT_RESOLUTION_SCHEMA_V2 = "QUANT_PORTFOLIO_CONFLICT_RESOLUTION_V2"

COMPATIBILITY_SEMANTIC_TAG = (
    "THEORETICAL_REGIME_COMPATIBILITY_NOT_CALIBRATED_WIN_PROBABILITY"
)
FUNDING_COUNTING_MODE = "EXACT_UTC_8H_BOUNDARIES_WITH_CONSERVATIVE_CEILING_FALLBACK"

V2_VOLATILITY_LOW_THRESHOLD = Decimal("0.70")
V3_COMPRESSION_THRESHOLD = Decimal("0.65")

# Canonical versioned candidate IDs.
SIMPLE_DONCHIAN_ATR_BASELINE_V1 = SIMPLE_DONCHIAN_ATR_BASELINE_ID
RH1_SWING_SHORT_48H_V1 = RH1_SWING_SHORT_48H_ID
PURE_RANGE_SWEEP_12H_24H_V1 = PURE_RANGE_SWEEP_12H_24H_ID
PRICE_ONLY_SQUEEZE_48H_V1 = PRICE_ONLY_SQUEEZE_48H_ID

CANDIDATE_IDS_V2: tuple[str, ...] = (
    SIMPLE_DONCHIAN_ATR_BASELINE_V1,
    RH1_SWING_SHORT_48H_V1,
    PURE_RANGE_SWEEP_12H_24H_V1,
    PRICE_ONLY_SQUEEZE_48H_V1,
)

# Conflict flag codes.
CONFLICT_OPPOSING_DIRECTION = "OPPOSING_DIRECTION_CONFLICT"
CONFLICT_SAME_SYMBOL_MULTI_CANDIDATE = "SAME_SYMBOL_MULTI_CANDIDATE_CONFLICT"
CONFLICT_OPPOSING_EXISTING_POSITION = "OPPOSING_EXISTING_POSITION_CONFLICT"
CONFLICT_SAME_SYMBOL_EXISTING_POSITION = "SAME_SYMBOL_EXISTING_POSITION_CONFLICT"

# Disposition codes.
DISPOSITION_UNCHANGED_OPT_IN_DISABLED = "UNCHANGED_OPT_IN_DISABLED"
DISPOSITION_SELECTED = "SELECTED"
DISPOSITION_SUPPRESSED_NOT_ADMITTED = "SUPPRESSED_NOT_ADMITTED"
DISPOSITION_SUPPRESSED_SAME_SYMBOL_EXCLUSIVITY = "SUPPRESSED_SAME_SYMBOL_EXCLUSIVITY"
DISPOSITION_SUPPRESSED_OPPOSING_EXISTING_POSITION = "SUPPRESSED_OPPOSING_EXISTING_POSITION"


def _require_decimal(value: object, field_name: str) -> Decimal:
    if type(value) is bool or isinstance(value, float):
        raise StrategyContractError("BINARY_FLOAT_OR_BOOL_FORBIDDEN", field_name)
    if not isinstance(value, Decimal) or not value.is_finite():
        raise StrategyContractError("INVALID_DECIMAL", field_name)
    return value


def _require_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise StrategyContractError("INVALID_BOOLEAN", field_name)
    return value


# ---------------------------------------------------------------------------
# Funding Reserve Specification (Exact UTC 8h Boundaries + Ceiling Fallback)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FundingReserveSpecV2:
    """Deterministic funding reserve specification for a candidate holding window.

    Uses exact UTC 8-hour boundary counting when an anchor timestamp is given,
    and falls back to the conservative ceiling ``ceil(planned_hold_hours / 8)``
    (never ``planned_hold_hours // 8`` truncation) when unanchored. Strictly
    disjoint from ``u_carry`` (adverse funding is never double-penalized).
    """

    planned_hold_hours: int
    adverse_funding_floor_rate: Decimal = ZERO
    settlement_interval_hours: int = FUNDING_SETTLEMENT_INTERVAL_HOURS
    counting_mode: str = FUNDING_COUNTING_MODE
    conservative_settlement_ceiling: int = 0
    disjoint_from_u_carry: Literal[True] = True
    schema_version: str = FUNDING_RESERVE_SPEC_SCHEMA_V2

    def __post_init__(self) -> None:
        require_contract(self.schema_version == FUNDING_RESERVE_SPEC_SCHEMA_V2, "INVALID_RESERVE_SCHEMA")
        require_exact_int(self.planned_hold_hours, "planned_hold_hours", minimum=1, maximum=720)
        require_exact_int(
            self.settlement_interval_hours,
            "settlement_interval_hours",
            minimum=FUNDING_SETTLEMENT_INTERVAL_HOURS,
            maximum=FUNDING_SETTLEMENT_INTERVAL_HOURS,
        )
        floor_rate = _require_decimal(self.adverse_funding_floor_rate, "adverse_funding_floor_rate")
        require_contract(ZERO <= floor_rate <= Decimal("0.05"), "INVALID_ADVERSE_FUNDING_FLOOR_RATE")
        require_contract(self.counting_mode == FUNDING_COUNTING_MODE, "INVALID_FUNDING_COUNTING_MODE")
        require_contract(self.disjoint_from_u_carry is True, "FUNDING_RESERVE_MUST_BE_DISJOINT_FROM_U_CARRY")
        expected_ceiling = conservative_funding_settlement_ceiling(self.planned_hold_hours * HOUR_MS)
        if self.conservative_settlement_ceiling == 0:
            object.__setattr__(self, "conservative_settlement_ceiling", expected_ceiling)
        else:
            require_exact_int(self.conservative_settlement_ceiling, "conservative_settlement_ceiling", minimum=1)
            require_contract(
                self.conservative_settlement_ceiling == expected_ceiling,
                "INCONSISTENT_FUNDING_SETTLEMENT_CEILING",
                f"expected={expected_ceiling} got={self.conservative_settlement_ceiling}",
            )

    def settlement_count_for_interval(
        self,
        *,
        entry_ms: int | None = None,
        override_hold_hours: int | None = None,
        include_start_boundary: bool = False,
    ) -> tuple[int, str]:
        """Return ``(settlement_count, method_label)`` for exact or unanchored intervals."""
        hold_hours = self.planned_hold_hours
        if override_hold_hours is not None:
            require_exact_int(override_hold_hours, "override_hold_hours", minimum=1, maximum=720)
            hold_hours = override_hold_hours
        hold_ms = hold_hours * HOUR_MS
        if entry_ms is not None:
            require_exact_int(entry_ms, "entry_ms", minimum=0)
            count = count_utc_8h_funding_settlements(
                entry_ms,
                entry_ms + hold_ms,
                include_start_boundary=include_start_boundary,
            )
            return (count, "EXACT_UTC_8H_BOUNDARIES")
        return (conservative_funding_settlement_ceiling(hold_ms), "CONSERVATIVE_CEILING_8H_UTC")

    def to_canonical_dict(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "planned_hold_hours": self.planned_hold_hours,
                "settlement_interval_hours": self.settlement_interval_hours,
                "counting_mode": self.counting_mode,
                "conservative_settlement_ceiling": self.conservative_settlement_ceiling,
                "adverse_funding_floor_rate": self.adverse_funding_floor_rate,
                "disjoint_from_u_carry": self.disjoint_from_u_carry,
            }
        )


# ---------------------------------------------------------------------------
# Versioned Candidate Descriptor Contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StrategyCandidateDescriptorV2:
    """Immutable, versioned v1.5 strategy candidate specification.

    ``regime_compatibility_v3`` stores theoretical compatibility scores in
    ``[0, 1]`` tagged ``THEORETICAL_REGIME_COMPATIBILITY_NOT_CALIBRATED_WIN_PROBABILITY``;
    it is NEVER a calibrated win probability and NEVER grants production
    allocation authority.
    """

    strategy_id: str
    version: str
    family: str
    horizon_lane: HorizonLane
    planned_hold_hours_min: int
    planned_hold_hours_max: int
    default_planned_hold_hours: int
    supported_hold_hours: tuple[int, ...]
    signal_frame: str
    setup_frames: tuple[str, ...]
    requires_oi: bool
    requires_funding: bool
    distinct_from_strategy_ids: tuple[str, ...]
    regime_compatibility_v3: Mapping[str, Decimal]
    funding_reserve_spec: FundingReserveSpecV2
    priority_rank_default: int
    description: str
    governance_ceiling: str = "SHADOW_ONLY"
    economic_status: EconomicStatus = EconomicStatus.UNVALIDATED
    advisory_eligibility: AdvisoryEligibility = AdvisoryEligibility.ENGINEERING_QUALIFIED
    compression_threshold_v3: Decimal | None = None
    compression_threshold_v2_reference: Decimal | None = None
    compression_semantics_note: str | None = None
    compatibility_semantic: str = COMPATIBILITY_SEMANTIC_TAG
    schema_version: str = CANDIDATE_DESCRIPTOR_SCHEMA_V2
    default_production_allocation_unchanged: Literal[True] = True
    descriptor_sha256: str = ""

    def __post_init__(self) -> None:
        require_contract(self.schema_version == CANDIDATE_DESCRIPTOR_SCHEMA_V2, "INVALID_DESCRIPTOR_SCHEMA")
        require_strategy_id(self.strategy_id)
        require_contract(
            self.strategy_id != FROZEN_B2_EXEMPT_STRATEGY_ID,
            "FORBIDDEN_FROZEN_B2_INJECTION",
            self.strategy_id,
        )
        require_version(self.version)
        require_contract(type(self.family) is str and bool(self.family), "INVALID_STRATEGY_FAMILY")
        require_contract(isinstance(self.horizon_lane, HorizonLane), "INVALID_HORIZON_LANE")
        require_exact_int(self.planned_hold_hours_min, "planned_hold_hours_min", minimum=1, maximum=720)
        require_exact_int(self.planned_hold_hours_max, "planned_hold_hours_max", minimum=1, maximum=720)
        require_exact_int(self.default_planned_hold_hours, "default_planned_hold_hours", minimum=1, maximum=720)
        require_contract(
            self.planned_hold_hours_min <= self.default_planned_hold_hours <= self.planned_hold_hours_max,
            "INVALID_HOLD_HOURS_RANGE",
        )
        require_contract(
            type(self.supported_hold_hours) is tuple
            and len(self.supported_hold_hours) >= 1
            and all(
                type(h) is int and self.planned_hold_hours_min <= h <= self.planned_hold_hours_max
                for h in self.supported_hold_hours
            )
            and self.default_planned_hold_hours in self.supported_hold_hours
            and len(set(self.supported_hold_hours)) == len(self.supported_hold_hours),
            "INVALID_SUPPORTED_HOLD_HOURS",
        )
        require_contract(type(self.signal_frame) is str and bool(self.signal_frame), "INVALID_SIGNAL_FRAME")
        require_contract(
            type(self.setup_frames) is tuple
            and len(self.setup_frames) >= 1
            and all(type(f) is str and bool(f) for f in self.setup_frames),
            "INVALID_SETUP_FRAMES",
        )
        _require_bool(self.requires_oi, "requires_oi")
        _require_bool(self.requires_funding, "requires_funding")
        require_contract(
            type(self.distinct_from_strategy_ids) is tuple
            and all(type(sid) is str and bool(sid) and sid != self.strategy_id for sid in self.distinct_from_strategy_ids)
            and len(set(self.distinct_from_strategy_ids)) == len(self.distinct_from_strategy_ids),
            "INVALID_DISTINCT_FROM_STRATEGY_IDS",
        )
        require_contract(isinstance(self.funding_reserve_spec, FundingReserveSpecV2), "INVALID_FUNDING_RESERVE_SPEC")
        require_contract(
            self.funding_reserve_spec.planned_hold_hours == self.default_planned_hold_hours,
            "FUNDING_RESERVE_HOLD_HOURS_MISMATCH",
        )
        require_exact_int(self.priority_rank_default, "priority_rank_default", minimum=1, maximum=1000)
        require_contract(type(self.description) is str and bool(self.description), "INVALID_DESCRIPTION")
        require_contract(self.governance_ceiling == "SHADOW_ONLY", "CANDIDATE_MUST_BE_SHADOW_ONLY")
        require_contract(isinstance(self.economic_status, EconomicStatus), "INVALID_ECONOMIC_STATUS")
        require_contract(isinstance(self.advisory_eligibility, AdvisoryEligibility), "INVALID_ADVISORY_ELIGIBILITY")
        require_contract(
            self.compatibility_semantic == COMPATIBILITY_SEMANTIC_TAG,
            "INVALID_COMPATIBILITY_SEMANTIC",
            repr(self.compatibility_semantic),
        )
        require_contract(
            self.default_production_allocation_unchanged is True,
            "PRODUCTION_ALLOCATION_MUTATION_FORBIDDEN",
        )

        # Validate theoretical V3 regime compatibility matrix (all 6 primary states, [0, 1], E/F strictly 0).
        require_contract(isinstance(self.regime_compatibility_v3, Mapping), "INVALID_REGIME_COMPATIBILITY")
        frozen_compat: dict[str, Decimal] = {}
        for state in REGIME_V3_PRIMARY_STATES:
            require_contract(state in self.regime_compatibility_v3, "MISSING_REGIME_COMPATIBILITY_STATE", state)
            weight = _require_decimal(self.regime_compatibility_v3[state], f"regime_compatibility_v3[{state}]")
            require_contract(ZERO <= weight <= ONE, "COMPATIBILITY_SCORE_OUT_OF_RANGE", state)
            frozen_compat[state] = weight
        require_contract(
            len(self.regime_compatibility_v3) == len(REGIME_V3_PRIMARY_STATES),
            "UNEXPECTED_REGIME_COMPATIBILITY_KEYS",
        )
        require_contract(
            frozen_compat["TRANSITION_OR_DRIFTING_RANGE"] == ZERO
            and frozen_compat["SHOCK_DISLOCATION"] == ZERO,
            "STATE_E_OR_F_COMPATIBILITY_MUST_BE_ZERO",
        )
        require_contract(
            any(frozen_compat[s] > ZERO for s in REGIME_V3_ADMITTING_STATES),
            "CANDIDATE_MUST_HAVE_AT_LEAST_ONE_COMPATIBLE_STATE",
        )
        object.__setattr__(self, "regime_compatibility_v3", MappingProxyType(frozen_compat))

        # Validate optional compression threshold metadata (preserving V2 <0.70 vs V3 <0.65).
        if self.compression_threshold_v3 is not None or self.compression_threshold_v2_reference is not None:
            v3_th = _require_decimal(self.compression_threshold_v3, "compression_threshold_v3")
            v2_th = _require_decimal(self.compression_threshold_v2_reference, "compression_threshold_v2_reference")
            require_contract(
                v3_th == V3_COMPRESSION_THRESHOLD and v2_th == V2_VOLATILITY_LOW_THRESHOLD,
                "COMPRESSION_THRESHOLD_V2_V3_DRIFT",
            )
            require_contract(
                self.compression_semantics_note == COMPRESSION_SEMANTICS_V3,
                "INVALID_COMPRESSION_SEMANTICS_NOTE",
            )

        expected_sha = canonical_sha256(self._canonical_payload_without_sha())
        if not self.descriptor_sha256:
            object.__setattr__(self, "descriptor_sha256", expected_sha)
        else:
            require_contract(
                self.descriptor_sha256 == expected_sha,
                "CANDIDATE_DESCRIPTOR_SHA256_MISMATCH",
            )

    @property
    def compatible_v3_states(self) -> tuple[str, ...]:
        return tuple(
            state
            for state in REGIME_V3_PRIMARY_STATES
            if self.regime_compatibility_v3[state] > ZERO
        )

    def _canonical_payload_without_sha(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "strategy_id": self.strategy_id,
            "version": self.version,
            "family": self.family,
            "horizon_lane": self.horizon_lane.value,
            "planned_hold_hours_min": self.planned_hold_hours_min,
            "planned_hold_hours_max": self.planned_hold_hours_max,
            "default_planned_hold_hours": self.default_planned_hold_hours,
            "supported_hold_hours": list(self.supported_hold_hours),
            "signal_frame": self.signal_frame,
            "setup_frames": list(self.setup_frames),
            "requires_oi": self.requires_oi,
            "requires_funding": self.requires_funding,
            "distinct_from_strategy_ids": list(self.distinct_from_strategy_ids),
            "regime_compatibility_v3": dict(self.regime_compatibility_v3),
            "compatible_v3_states": list(self.compatible_v3_states),
            "compatibility_semantic": self.compatibility_semantic,
            "funding_reserve_spec": self.funding_reserve_spec.to_canonical_dict(),
            "priority_rank_default": self.priority_rank_default,
            "governance_ceiling": self.governance_ceiling,
            "economic_status": self.economic_status.value,
            "advisory_eligibility": self.advisory_eligibility.value,
            "compression_threshold_v3": self.compression_threshold_v3,
            "compression_threshold_v2_reference": self.compression_threshold_v2_reference,
            "compression_semantics_note": self.compression_semantics_note,
            "default_production_allocation_unchanged": self.default_production_allocation_unchanged,
            "description": self.description,
        }

    def to_canonical_dict(self) -> dict[str, Any]:
        payload = self._canonical_payload_without_sha()
        payload["descriptor_sha256"] = self.descriptor_sha256
        return _normalize_for_json(payload)


# ---------------------------------------------------------------------------
# Frozen Versioned Candidate Descriptors (4 Required Mechanisms)
# ---------------------------------------------------------------------------

SIMPLE_DONCHIAN_ATR_BASELINE_DESCRIPTOR = StrategyCandidateDescriptorV2(
    strategy_id=SIMPLE_DONCHIAN_ATR_BASELINE_V1,
    version="1",
    family="TREND_DONCHIAN_BREAKOUT",
    horizon_lane=HorizonLane.SWING_MEDIUM,
    planned_hold_hours_min=72,
    planned_hold_hours_max=96,
    default_planned_hold_hours=96,
    supported_hold_hours=(96,),
    signal_frame="4h",
    setup_frames=("1d", "4h"),
    requires_oi=False,
    requires_funding=True,
    distinct_from_strategy_ids=(),
    regime_compatibility_v3={
        "ALIGNED_TREND": ONE,
        "TREND_PULLBACK_CONTINUATION": Decimal("0.6"),
        "PURE_RANGE": ZERO,
        "VOLATILITY_COMPRESSION_SQUEEZE": Decimal("0.4"),
        "TRANSITION_OR_DRIFTING_RANGE": ZERO,
        "SHOCK_DISLOCATION": ZERO,
    },
    funding_reserve_spec=FundingReserveSpecV2(
        planned_hold_hours=96,
        adverse_funding_floor_rate=Decimal("0.00010"),
    ),
    priority_rank_default=1,
    economic_status=EconomicStatus.UNVALIDATED,
    description=(
        "Parameter-locked Donchian(20) + ATR(14) 96h trend breakout baseline descriptor "
        "with theoretical V3 regime compatibility (not a calibrated win probability)."
    ),
)

RH1_SWING_SHORT_48H_DESCRIPTOR = StrategyCandidateDescriptorV2(
    strategy_id=RH1_SWING_SHORT_48H_V1,
    version="1",
    family="SWING_TREND_PULLBACK_CONTINUATION",
    horizon_lane=HorizonLane.SWING_SHORT,
    planned_hold_hours_min=24,
    planned_hold_hours_max=48,
    default_planned_hold_hours=48,
    supported_hold_hours=(24, 48),
    signal_frame="1h",
    setup_frames=("1d", "4h", "1h"),
    requires_oi=False,
    requires_funding=True,
    distinct_from_strategy_ids=(),
    regime_compatibility_v3={
        "ALIGNED_TREND": Decimal("0.8"),
        "TREND_PULLBACK_CONTINUATION": ONE,
        "PURE_RANGE": ZERO,
        "VOLATILITY_COMPRESSION_SQUEEZE": ZERO,
        "TRANSITION_OR_DRIFTING_RANGE": ZERO,
        "SHOCK_DISLOCATION": ZERO,
    },
    funding_reserve_spec=FundingReserveSpecV2(
        planned_hold_hours=48,
        adverse_funding_floor_rate=ZERO,
    ),
    priority_rank_default=2,
    economic_status=EconomicStatus.UNVALIDATED,
    description=(
        "RH1 48h swing-short trend pullback continuation candidate descriptor targeting "
        "State B (TREND_PULLBACK_CONTINUATION) and State A (ALIGNED_TREND)."
    ),
)

PURE_RANGE_SWEEP_12H_24H_DESCRIPTOR = StrategyCandidateDescriptorV2(
    strategy_id=PURE_RANGE_SWEEP_12H_24H_V1,
    version="1",
    family="PURE_RANGE_SWEEP_RECLAIM",
    horizon_lane=HorizonLane.INTRADAY,
    planned_hold_hours_min=12,
    planned_hold_hours_max=24,
    default_planned_hold_hours=12,
    supported_hold_hours=(12, 24),
    signal_frame="15m",
    setup_frames=("1d", "4h", "1h", "15m"),
    requires_oi=False,
    requires_funding=True,
    distinct_from_strategy_ids=(SWEEP_RECLAIM_SHADOW_V1,),
    regime_compatibility_v3={
        "ALIGNED_TREND": ZERO,
        "TREND_PULLBACK_CONTINUATION": ZERO,
        "PURE_RANGE": ONE,
        "VOLATILITY_COMPRESSION_SQUEEZE": ZERO,
        "TRANSITION_OR_DRIFTING_RANGE": ZERO,
        "SHOCK_DISLOCATION": ZERO,
    },
    funding_reserve_spec=FundingReserveSpecV2(
        planned_hold_hours=12,
        adverse_funding_floor_rate=ZERO,
    ),
    priority_rank_default=3,
    economic_status=EconomicStatus.UNVALIDATED,
    description=(
        "PURE_RANGE 12h/24h sweep-reclaim candidate descriptor restricted strictly to "
        "V3 State C (PURE_RANGE), excluding directional DRIFTING_RANGE (State E)."
    ),
)

PRICE_ONLY_SQUEEZE_48H_DESCRIPTOR = StrategyCandidateDescriptorV2(
    strategy_id=PRICE_ONLY_SQUEEZE_48H_V1,
    version="1",
    family="PRICE_ONLY_VOLATILITY_COMPRESSION_BREAKOUT",
    horizon_lane=HorizonLane.SWING_SHORT,
    planned_hold_hours_min=24,
    planned_hold_hours_max=48,
    default_planned_hold_hours=48,
    supported_hold_hours=(24, 48),
    signal_frame="4h",
    setup_frames=("1d", "4h", "1h"),
    requires_oi=False,
    requires_funding=True,
    distinct_from_strategy_ids=(SQUEEZE_OI_SHADOW_V1,),
    regime_compatibility_v3={
        "ALIGNED_TREND": ZERO,
        "TREND_PULLBACK_CONTINUATION": ZERO,
        "PURE_RANGE": ZERO,
        "VOLATILITY_COMPRESSION_SQUEEZE": ONE,
        "TRANSITION_OR_DRIFTING_RANGE": ZERO,
        "SHOCK_DISLOCATION": ZERO,
    },
    funding_reserve_spec=FundingReserveSpecV2(
        planned_hold_hours=48,
        adverse_funding_floor_rate=ZERO,
    ),
    priority_rank_default=4,
    economic_status=EconomicStatus.UNVALIDATED,
    compression_threshold_v3=V3_COMPRESSION_THRESHOLD,
    compression_threshold_v2_reference=V2_VOLATILITY_LOW_THRESHOLD,
    compression_semantics_note=COMPRESSION_SEMANTICS_V3,
    description=(
        "Price-only 48h volatility compression breakout candidate descriptor, explicitly "
        "distinct from SQUEEZE_OI_SHADOW_V1 (requires_oi=False) and preserving V3 <0.65 "
        "compression semantics vs V2 Volatility.LOW <0.70."
    ),
)

CANDIDATE_POOL_V2: Mapping[str, StrategyCandidateDescriptorV2] = MappingProxyType(
    {
        SIMPLE_DONCHIAN_ATR_BASELINE_V1: SIMPLE_DONCHIAN_ATR_BASELINE_DESCRIPTOR,
        RH1_SWING_SHORT_48H_V1: RH1_SWING_SHORT_48H_DESCRIPTOR,
        PURE_RANGE_SWEEP_12H_24H_V1: PURE_RANGE_SWEEP_12H_24H_DESCRIPTOR,
        PRICE_ONLY_SQUEEZE_48H_V1: PRICE_ONLY_SQUEEZE_48H_DESCRIPTOR,
    }
)

# Compile-time synchronization invariant between CANDIDATE_POOL_V2 and RESEARCH_CANDIDATE_ADMISSION_MATRIX_V2.
for _state in REGIME_V3_PRIMARY_STATES:
    _expected_ids = tuple(
        desc.strategy_id
        for desc in sorted(
            (d for d in CANDIDATE_POOL_V2.values() if d.regime_compatibility_v3[_state] > ZERO),
            key=lambda d: (-d.regime_compatibility_v3[_state], d.priority_rank_default, d.strategy_id),
        )
    )
    assert RESEARCH_CANDIDATE_ADMISSION_MATRIX_V2[_state] == _expected_ids, (
        f"Research candidate admission drift for {_state}: "
        f"{RESEARCH_CANDIDATE_ADMISSION_MATRIX_V2[_state]} != {_expected_ids}"
    )


def get_candidate_descriptor_v2(strategy_id: str) -> StrategyCandidateDescriptorV2:
    """Return immutable versioned candidate descriptor for ``strategy_id``."""
    require_strategy_id(strategy_id)
    descriptor = CANDIDATE_POOL_V2.get(strategy_id)
    if descriptor is None:
        raise StrategyContractError("UNKNOWN_CANDIDATE_DESCRIPTOR_V2", strategy_id)
    return descriptor


def list_candidate_descriptors_v2() -> tuple[StrategyCandidateDescriptorV2, ...]:
    """Return all versioned v1.5 candidate descriptors in deterministic priority order."""
    return tuple(CANDIDATE_POOL_V2[sid] for sid in CANDIDATE_IDS_V2)


def classify_compression_v2_v3_distinction(vol_ratio_4h: Decimal) -> str:
    """Explicitly classify V2 (<0.70) vs V3 (<0.65) compression threshold regimes."""
    ratio = _require_decimal(vol_ratio_4h, "vol_ratio_4h")
    require_contract(ratio > ZERO, "NON_POSITIVE_VOL_RATIO_4H")
    if ratio < V3_COMPRESSION_THRESHOLD:
        return "COMPRESSED_BOTH_V2_AND_V3"
    if ratio < V2_VOLATILITY_LOW_THRESHOLD:
        return "V2_LOW_ONLY_GAP_0_65_TO_0_70_NOT_V3_COMPRESSED"
    return "NOT_COMPRESSED_V2_OR_V3"


def compatible_candidates_for_regime_v3(
    snapshot: RegimeSnapshotV3Protocol,
    *,
    min_compatibility: Decimal = ZERO,
) -> tuple[tuple[StrategyCandidateDescriptorV2, Decimal], ...]:
    """Return theoretically compatible candidate descriptors for a validated V3 snapshot.

    Note: Returned weights are explicitly theoretical regime compatibility metadata
    (NOT calibrated win probabilities) and NEVER override router eligibility.
    """
    view = validate_regime_snapshot_v3(snapshot)
    min_compat = _require_decimal(min_compatibility, "min_compatibility")
    require_contract(ZERO <= min_compat <= ONE, "INVALID_MIN_COMPATIBILITY")
    if not view.warmup_ok or view.state not in REGIME_V3_ADMITTING_STATES:
        return ()
    matches: list[tuple[StrategyCandidateDescriptorV2, Decimal]] = []
    for desc in list_candidate_descriptors_v2():
        weight = desc.regime_compatibility_v3[view.state]
        if weight > ZERO and weight >= min_compat:
            matches.append((desc, weight))
    matches.sort(key=lambda pair: (-pair[1], pair[0].priority_rank_default, pair[0].strategy_id))
    return tuple(matches)


def candidate_pool_manifest_v2() -> dict[str, Any]:
    """Return canonical, float-free SHA-256 sealed manifest of the v1.5 candidate pool."""
    entries = [desc.to_canonical_dict() for desc in list_candidate_descriptors_v2()]
    return _normalize_for_json(
        {
            "schema_version": CANDIDATE_POOL_SCHEMA_V2,
            "compatibility_semantic": COMPATIBILITY_SEMANTIC_TAG,
            "default_production_allocation_unchanged": True,
            "candidate_count": len(entries),
            "candidates": entries,
            "manifest_sha256": canonical_sha256(entries),
        }
    )


# ---------------------------------------------------------------------------
# Opt-In Deterministic Portfolio Conflict Specification Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PortfolioConflictPolicyV2:
    """Strictly opt-in policy for deterministic portfolio conflict specification.

    Defaults to ``enabled=False`` so default production allocation is NEVER
    altered unless explicitly opted in by caller policy.
    """

    enabled: bool = False
    same_symbol_exclusivity: bool = True
    flag_opposing_direction_conflicts: bool = True
    reject_opposing_to_existing_position: bool = True
    priority_tie_break_order: tuple[str, ...] = CANDIDATE_IDS_V2
    fixed_r_authority_preserved: Literal[True] = True
    default_production_allocation_unchanged: Literal[True] = True

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "enabled")
        _require_bool(self.same_symbol_exclusivity, "same_symbol_exclusivity")
        _require_bool(self.flag_opposing_direction_conflicts, "flag_opposing_direction_conflicts")
        _require_bool(self.reject_opposing_to_existing_position, "reject_opposing_to_existing_position")
        require_contract(
            type(self.priority_tie_break_order) is tuple
            and all(type(sid) is str and bool(sid) for sid in self.priority_tie_break_order)
            and FROZEN_B2_EXEMPT_STRATEGY_ID not in self.priority_tie_break_order
            and len(set(self.priority_tie_break_order)) == len(self.priority_tie_break_order),
            "INVALID_PRIORITY_TIE_BREAK_ORDER",
        )
        require_contract(self.fixed_r_authority_preserved is True, "FIXED_R_AUTHORITY_VIOLATION")
        require_contract(
            self.default_production_allocation_unchanged is True,
            "PRODUCTION_ALLOCATION_MUTATION_FORBIDDEN",
        )


@dataclass(frozen=True, slots=True)
class ConflictCandidateInputV2:
    """Immutable candidate item fed into ``resolve_portfolio_conflicts_v2``."""

    candidate_id: str
    symbol: str
    strategy_id: str
    direction: Literal["LONG", "SHORT"]
    horizon_lane: HorizonLane
    composite_score: Decimal | None
    admitted: bool = True
    admission_status: AdmissionStatusV2 | None = None
    planned_entry_ms: int | None = None
    planned_hold_hours: int | None = None

    def __post_init__(self) -> None:
        require_contract(
            type(self.candidate_id) is str and 1 <= len(self.candidate_id) <= 128,
            "INVALID_CANDIDATE_ID",
        )
        require_symbol(self.symbol)
        require_strategy_id(self.strategy_id)
        require_contract(
            self.strategy_id != FROZEN_B2_EXEMPT_STRATEGY_ID,
            "FORBIDDEN_FROZEN_B2_INJECTION",
            self.strategy_id,
        )
        require_contract(
            type(self.direction) is str and self.direction in VALID_TRADE_DIRECTIONS,
            "INVALID_CANDIDATE_DIRECTION",
            repr(self.direction),
        )
        require_contract(isinstance(self.horizon_lane, HorizonLane), "INVALID_HORIZON_LANE")
        _require_bool(self.admitted, "admitted")
        if self.admission_status is not None:
            require_contract(
                self.admission_status
                in (
                    ADMISSION_STATUS_ECONOMICALLY_VERIFIED,
                    ADMISSION_STATUS_INCOMPLETE_RESEARCH_ONLY,
                    ADMISSION_STATUS_REJECTED,
                ),
                "INVALID_ADMISSION_STATUS",
                repr(self.admission_status),
            )
            if self.admission_status != ADMISSION_STATUS_ECONOMICALLY_VERIFIED:
                require_contract(
                    not self.admitted,
                    "UNVERIFIED_CANDIDATE_CANNOT_BE_ADMITTED",
                    self.admission_status,
                )
        if self.composite_score is not None:
            score = _require_decimal(self.composite_score, "composite_score")
            require_contract(ZERO <= score <= ONE, "COMPOSITE_SCORE_OUT_OF_RANGE")
        if self.admitted:
            require_contract(self.composite_score is not None, "ADMITTED_CANDIDATE_REQUIRES_SCORE")
        if self.planned_entry_ms is not None:
            require_exact_int(self.planned_entry_ms, "planned_entry_ms", minimum=0)
        if self.planned_hold_hours is not None:
            require_exact_int(self.planned_hold_hours, "planned_hold_hours", minimum=1, maximum=720)


@dataclass(frozen=True, slots=True)
class ConflictFlagV2:
    """Immutable machine-readable conflict flag between candidates or active exposures."""

    code: str
    symbol: str
    candidate_ids: tuple[str, ...]
    directions: tuple[str, ...]
    detail: str

    def to_canonical_dict(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "code": self.code,
                "symbol": self.symbol,
                "candidate_ids": list(self.candidate_ids),
                "directions": list(self.directions),
                "detail": self.detail,
            }
        )


@dataclass(frozen=True, slots=True)
class ConflictDecisionV2:
    """Immutable per-candidate disposition from ``resolve_portfolio_conflicts_v2``."""

    candidate_id: str
    symbol: str
    strategy_id: str
    direction: Literal["LONG", "SHORT"]
    horizon_lane: HorizonLane
    disposition: str
    reason_codes: tuple[str, ...]
    conflict_flags: tuple[str, ...]
    priority_rank: int
    funding_settlement_count: int | None
    funding_settlement_method: str | None
    adverse_funding_floor_rate: Decimal | None

    def to_canonical_dict(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "candidate_id": self.candidate_id,
                "symbol": self.symbol,
                "strategy_id": self.strategy_id,
                "direction": self.direction,
                "horizon_lane": self.horizon_lane.value,
                "disposition": self.disposition,
                "reason_codes": list(self.reason_codes),
                "conflict_flags": list(self.conflict_flags),
                "priority_rank": self.priority_rank,
                "funding_settlement_count": self.funding_settlement_count,
                "funding_settlement_method": self.funding_settlement_method,
                "adverse_funding_floor_rate": self.adverse_funding_floor_rate,
            }
        )


@dataclass(frozen=True, slots=True)
class PortfolioConflictResolutionV2:
    """Immutable result of opt-in deterministic portfolio conflict resolution."""

    policy_enabled: bool
    allocation_changed: bool
    allocation_mode: Literal[
        "OPT_IN_DISABLED_NO_ALLOCATION_CHANGE",
        "OPT_IN_CONFLICT_SPEC_APPLIED",
    ]
    selected_candidate_ids: tuple[str, ...]
    suppressed_candidate_ids: tuple[str, ...]
    decisions: tuple[ConflictDecisionV2, ...]
    conflict_flags: tuple[ConflictFlagV2, ...]
    resolution_sha256: str
    schema_version: str = PORTFOLIO_CONFLICT_RESOLUTION_SCHEMA_V2
    fixed_r_authority_preserved: Literal[True] = True
    default_production_allocation_unchanged: Literal[True] = True

    def to_canonical_dict(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "policy_enabled": self.policy_enabled,
                "allocation_changed": self.allocation_changed,
                "allocation_mode": self.allocation_mode,
                "selected_candidate_ids": list(self.selected_candidate_ids),
                "suppressed_candidate_ids": list(self.suppressed_candidate_ids),
                "decisions": [item.to_canonical_dict() for item in self.decisions],
                "conflict_flags": [flag.to_canonical_dict() for flag in self.conflict_flags],
                "fixed_r_authority_preserved": self.fixed_r_authority_preserved,
                "default_production_allocation_unchanged": self.default_production_allocation_unchanged,
                "resolution_sha256": self.resolution_sha256,
            }
        )


def _priority_sort_key(
    cand: ConflictCandidateInputV2,
    priority_index: Mapping[str, int],
) -> tuple[Decimal, int, str, str, str, str, str]:
    score_key = -cand.composite_score if cand.composite_score is not None else Decimal("999999")
    return (
        score_key,
        priority_index.get(cand.strategy_id, len(priority_index)),
        cand.strategy_id,
        cand.horizon_lane.value,
        cand.symbol,
        cand.direction,
        cand.candidate_id,
    )


def _resolve_funding_reserve_for_candidate(
    cand: ConflictCandidateInputV2,
) -> tuple[int | None, str | None, Decimal | None]:
    desc = CANDIDATE_POOL_V2.get(cand.strategy_id)
    if desc is not None:
        count, method = desc.funding_reserve_spec.settlement_count_for_interval(
            entry_ms=cand.planned_entry_ms,
            override_hold_hours=cand.planned_hold_hours,
        )
        return (count, method, desc.funding_reserve_spec.adverse_funding_floor_rate)
    if cand.planned_hold_hours is not None:
        spec = FundingReserveSpecV2(planned_hold_hours=cand.planned_hold_hours)
        count, method = spec.settlement_count_for_interval(entry_ms=cand.planned_entry_ms)
        return (count, method, spec.adverse_funding_floor_rate)
    return (None, None, None)


_DEFAULT_POLICY = PortfolioConflictPolicyV2()


@exact
def resolve_portfolio_conflicts_v2(
    candidates: Sequence[ConflictCandidateInputV2],
    *,
    policy: PortfolioConflictPolicyV2 = _DEFAULT_POLICY,
    active_exposures: Sequence[ActiveExposureV2] = (),
) -> PortfolioConflictResolutionV2:
    """Resolve or report deterministic same-symbol & opposing-direction conflicts.

    Strictly opt-in: when ``policy.enabled`` is ``False`` (the default),
    conflict flags and funding reserve specs are computed read-only while
    ``allocation_changed=False`` and ``selected_candidate_ids=()`` so default
    production allocation is never modified.
    """
    require_contract(isinstance(policy, PortfolioConflictPolicyV2), "INVALID_CONFLICT_POLICY")
    seen_ids: set[str] = set()
    validated: list[ConflictCandidateInputV2] = []
    for cand in candidates:
        require_contract(isinstance(cand, ConflictCandidateInputV2), "INVALID_CONFLICT_CANDIDATE")
        require_contract(cand.candidate_id not in seen_ids, "DUPLICATE_CANDIDATE_ID", cand.candidate_id)
        seen_ids.add(cand.candidate_id)
        validated.append(cand)
    for exp in active_exposures:
        require_contract(isinstance(exp, ActiveExposureV2), "INVALID_ACTIVE_EXPOSURE")

    priority_index = {sid: idx for idx, sid in enumerate(policy.priority_tie_break_order)}
    ordered = sorted(validated, key=lambda c: _priority_sort_key(c, priority_index))
    rank_by_id = {cand.candidate_id: idx for idx, cand in enumerate(ordered, start=1)}

    # Group admitted candidates by symbol and active exposures by symbol.
    admitted_by_symbol: dict[str, list[ConflictCandidateInputV2]] = {}
    for cand in ordered:
        if cand.admitted:
            admitted_by_symbol.setdefault(cand.symbol, []).append(cand)
    exposures_by_symbol: dict[str, list[ActiveExposureV2]] = {}
    for exp in active_exposures:
        exposures_by_symbol.setdefault(exp.symbol, []).append(exp)

    # Detect all symbol-level conflict flags deterministically.
    conflict_flags: list[ConflictFlagV2] = []
    per_candidate_flags: dict[str, list[str]] = {cand.candidate_id: [] for cand in ordered}

    for symbol in sorted(admitted_by_symbol):
        group = admitted_by_symbol[symbol]
        cids = tuple(c.candidate_id for c in group)
        dirs = tuple(sorted({c.direction for c in group}))
        if len(group) > 1:
            conflict_flags.append(
                ConflictFlagV2(
                    code=CONFLICT_SAME_SYMBOL_MULTI_CANDIDATE,
                    symbol=symbol,
                    candidate_ids=cids,
                    directions=dirs,
                    detail=f"{len(group)} admitted candidates compete on {symbol}",
                )
            )
            for c in group:
                per_candidate_flags[c.candidate_id].append(CONFLICT_SAME_SYMBOL_MULTI_CANDIDATE)
        if policy.flag_opposing_direction_conflicts and len(dirs) > 1:
            conflict_flags.append(
                ConflictFlagV2(
                    code=CONFLICT_OPPOSING_DIRECTION,
                    symbol=symbol,
                    candidate_ids=cids,
                    directions=dirs,
                    detail=f"Opposing LONG/SHORT candidates on {symbol}",
                )
            )
            for c in group:
                per_candidate_flags[c.candidate_id].append(CONFLICT_OPPOSING_DIRECTION)

        active_for_sym = exposures_by_symbol.get(symbol, [])
        if active_for_sym:
            active_dirs = {exp.direction for exp in active_for_sym}
            for c in group:
                if any(d != c.direction for d in active_dirs):
                    if policy.flag_opposing_direction_conflicts:
                        conflict_flags.append(
                            ConflictFlagV2(
                                code=CONFLICT_OPPOSING_EXISTING_POSITION,
                                symbol=symbol,
                                candidate_ids=(c.candidate_id,),
                                directions=tuple(sorted(active_dirs | {c.direction})),
                                detail=f"Candidate {c.candidate_id} ({c.direction}) opposes active position on {symbol}",
                            )
                        )
                        per_candidate_flags[c.candidate_id].append(CONFLICT_OPPOSING_EXISTING_POSITION)
                        per_candidate_flags[c.candidate_id].append(CONFLICT_OPPOSING_DIRECTION)
                else:
                    conflict_flags.append(
                        ConflictFlagV2(
                            code=CONFLICT_SAME_SYMBOL_EXISTING_POSITION,
                            symbol=symbol,
                            candidate_ids=(c.candidate_id,),
                            directions=(c.direction,),
                            detail=f"Candidate {c.candidate_id} matches active {c.direction} exposure on {symbol}",
                        )
                    )
                    per_candidate_flags[c.candidate_id].append(CONFLICT_SAME_SYMBOL_EXISTING_POSITION)

    # Apply opt-in selection policy or preserve default allocation untouched.
    selected_ids: list[str] = []
    suppressed_ids: list[str] = []
    decisions: list[ConflictDecisionV2] = []
    claimed_symbols: set[str] = set()

    for cand in ordered:
        cid = cand.candidate_id
        flags_tuple = tuple(dict.fromkeys(per_candidate_flags[cid]))
        settlement_count, settlement_method, floor_rate = _resolve_funding_reserve_for_candidate(cand)

        if not policy.enabled:
            decisions.append(
                ConflictDecisionV2(
                    candidate_id=cid,
                    symbol=cand.symbol,
                    strategy_id=cand.strategy_id,
                    direction=cand.direction,
                    horizon_lane=cand.horizon_lane,
                    disposition=DISPOSITION_UNCHANGED_OPT_IN_DISABLED,
                    reason_codes=("OPT_IN_POLICY_DISABLED",),
                    conflict_flags=flags_tuple,
                    priority_rank=rank_by_id[cid],
                    funding_settlement_count=settlement_count,
                    funding_settlement_method=settlement_method,
                    adverse_funding_floor_rate=floor_rate,
                )
            )
            continue

        if not cand.admitted:
            suppressed_ids.append(cid)
            decisions.append(
                ConflictDecisionV2(
                    candidate_id=cid,
                    symbol=cand.symbol,
                    strategy_id=cand.strategy_id,
                    direction=cand.direction,
                    horizon_lane=cand.horizon_lane,
                    disposition=DISPOSITION_SUPPRESSED_NOT_ADMITTED,
                    reason_codes=("CANDIDATE_NOT_ADMITTED",),
                    conflict_flags=flags_tuple,
                    priority_rank=rank_by_id[cid],
                    funding_settlement_count=settlement_count,
                    funding_settlement_method=settlement_method,
                    adverse_funding_floor_rate=floor_rate,
                )
            )
            continue

        active_for_sym = exposures_by_symbol.get(cand.symbol, [])
        opposes_active = any(exp.direction != cand.direction for exp in active_for_sym)
        if policy.reject_opposing_to_existing_position and opposes_active:
            suppressed_ids.append(cid)
            decisions.append(
                ConflictDecisionV2(
                    candidate_id=cid,
                    symbol=cand.symbol,
                    strategy_id=cand.strategy_id,
                    direction=cand.direction,
                    horizon_lane=cand.horizon_lane,
                    disposition=DISPOSITION_SUPPRESSED_OPPOSING_EXISTING_POSITION,
                    reason_codes=(CONFLICT_OPPOSING_EXISTING_POSITION,),
                    conflict_flags=flags_tuple,
                    priority_rank=rank_by_id[cid],
                    funding_settlement_count=settlement_count,
                    funding_settlement_method=settlement_method,
                    adverse_funding_floor_rate=floor_rate,
                )
            )
            continue

        if policy.same_symbol_exclusivity and cand.symbol in claimed_symbols:
            suppressed_ids.append(cid)
            decisions.append(
                ConflictDecisionV2(
                    candidate_id=cid,
                    symbol=cand.symbol,
                    strategy_id=cand.strategy_id,
                    direction=cand.direction,
                    horizon_lane=cand.horizon_lane,
                    disposition=DISPOSITION_SUPPRESSED_SAME_SYMBOL_EXCLUSIVITY,
                    reason_codes=("SAME_SYMBOL_EXCLUSIVITY_LOST",),
                    conflict_flags=flags_tuple,
                    priority_rank=rank_by_id[cid],
                    funding_settlement_count=settlement_count,
                    funding_settlement_method=settlement_method,
                    adverse_funding_floor_rate=floor_rate,
                )
            )
            continue

        claimed_symbols.add(cand.symbol)
        selected_ids.append(cid)
        decisions.append(
            ConflictDecisionV2(
                candidate_id=cid,
                symbol=cand.symbol,
                strategy_id=cand.strategy_id,
                direction=cand.direction,
                horizon_lane=cand.horizon_lane,
                disposition=DISPOSITION_SELECTED,
                reason_codes=("SELECTED_OPT_IN_CONFLICT_SPEC",),
                conflict_flags=flags_tuple,
                priority_rank=rank_by_id[cid],
                funding_settlement_count=settlement_count,
                funding_settlement_method=settlement_method,
                adverse_funding_floor_rate=floor_rate,
            )
        )

    allocation_mode: Literal[
        "OPT_IN_DISABLED_NO_ALLOCATION_CHANGE",
        "OPT_IN_CONFLICT_SPEC_APPLIED",
    ] = (
        "OPT_IN_CONFLICT_SPEC_APPLIED"
        if policy.enabled
        else "OPT_IN_DISABLED_NO_ALLOCATION_CHANGE"
    )
    decisions_tuple = tuple(decisions)
    flags_tuple_all = tuple(conflict_flags)
    selected_tuple = tuple(selected_ids)
    suppressed_tuple = tuple(suppressed_ids)
    resolution_sha256 = canonical_sha256(
        {
            "schema_version": PORTFOLIO_CONFLICT_RESOLUTION_SCHEMA_V2,
            "policy_enabled": policy.enabled,
            "allocation_changed": policy.enabled,
            "allocation_mode": allocation_mode,
            "selected_candidate_ids": list(selected_tuple),
            "suppressed_candidate_ids": list(suppressed_tuple),
            "decisions": [d.to_canonical_dict() for d in decisions_tuple],
            "conflict_flags": [f.to_canonical_dict() for f in flags_tuple_all],
        }
    )
    return PortfolioConflictResolutionV2(
        policy_enabled=policy.enabled,
        allocation_changed=policy.enabled,
        allocation_mode=allocation_mode,
        selected_candidate_ids=selected_tuple,
        suppressed_candidate_ids=suppressed_tuple,
        decisions=decisions_tuple,
        conflict_flags=flags_tuple_all,
        resolution_sha256=resolution_sha256,
    )


__all__ = [
    "CANDIDATE_DESCRIPTOR_SCHEMA_V2",
    "CANDIDATE_IDS_V2",
    "CANDIDATE_POOL_SCHEMA_V2",
    "CANDIDATE_POOL_V2",
    "COMPATIBILITY_SEMANTIC_TAG",
    "CONFLICT_OPPOSING_DIRECTION",
    "CONFLICT_OPPOSING_EXISTING_POSITION",
    "CONFLICT_SAME_SYMBOL_EXISTING_POSITION",
    "CONFLICT_SAME_SYMBOL_MULTI_CANDIDATE",
    "DISPOSITION_SELECTED",
    "DISPOSITION_SUPPRESSED_NOT_ADMITTED",
    "DISPOSITION_SUPPRESSED_OPPOSING_EXISTING_POSITION",
    "DISPOSITION_SUPPRESSED_SAME_SYMBOL_EXCLUSIVITY",
    "DISPOSITION_UNCHANGED_OPT_IN_DISABLED",
    "FUNDING_COUNTING_MODE",
    "FUNDING_RESERVE_SPEC_SCHEMA_V2",
    "PORTFOLIO_CONFLICT_RESOLUTION_SCHEMA_V2",
    "PRICE_ONLY_SQUEEZE_48H_DESCRIPTOR",
    "PRICE_ONLY_SQUEEZE_48H_V1",
    "PURE_RANGE_SWEEP_12H_24H_DESCRIPTOR",
    "PURE_RANGE_SWEEP_12H_24H_V1",
    "RH1_SWING_SHORT_48H_DESCRIPTOR",
    "RH1_SWING_SHORT_48H_V1",
    "SIMPLE_DONCHIAN_ATR_BASELINE_DESCRIPTOR",
    "SIMPLE_DONCHIAN_ATR_BASELINE_V1",
    "V2_VOLATILITY_LOW_THRESHOLD",
    "V3_COMPRESSION_THRESHOLD",
    "ConflictCandidateInputV2",
    "ConflictDecisionV2",
    "ConflictFlagV2",
    "FundingReserveSpecV2",
    "PortfolioConflictPolicyV2",
    "PortfolioConflictResolutionV2",
    "StrategyCandidateDescriptorV2",
    "candidate_pool_manifest_v2",
    "classify_compression_v2_v3_distinction",
    "compatible_candidates_for_regime_v3",
    "get_candidate_descriptor_v2",
    "list_candidate_descriptors_v2",
    "resolve_portfolio_conflicts_v2",
]
