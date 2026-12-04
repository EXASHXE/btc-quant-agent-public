"""Pure-stdlib OpportunityScoreV2 peer ranker and RegimeSnapshotV3 protocol adapter.

Implements Wave 1 Track C (``PKG-V15-STRATEGY-SCORING-CORE-20261205``) enforcing
all scientific invariants:

- Consumes Track B's frozen ``RegimeSnapshotV3`` contract via a lightweight
  structural ``Protocol`` (``RegimeSnapshotV3Protocol``) and fail-closed
  cross-field coherence validation, without importing unmerged Track B source.
- Separates mechanism-defining hard gates from bounded ``[0, 1]`` interpretable
  soft sub-scores (``u_regime``, ``u_rr``, ``u_geom``, ``u_rs``, ``u_carry``,
  and optional ``u_flow_var``).
- ``u_rs`` is genuinely volatility-adjusted and cross-sectionally normalized
  relative strength (``vol_adjusted_rs = sign * return_168h / realized_vol_168h``).
- ``u_rr`` and ``u_carry`` are strictly disjoint: adverse funding cost reserve
  enters ``u_rr`` ONLY (using exact UTC 8-hour settlement boundary counting),
  while ``u_carry`` rewards strictly favorable carry ONLY (``0`` for neutral or
  adverse funding), guaranteeing zero double-penalization of adverse funding.
- ``gamma_crowd`` is explicitly a same-direction / cluster crowding penalty
  (NOT a measured correlation estimate).
- Missing features are handled via common-intersection same-tick peer ranking
  (``A_common``) and explicit ``missing_features`` / reason codes; missing
  values are NEVER silently imputed as ``0``.
- ``flow_var`` is omitted by default unless ``>= 336`` finalized 5m bars are
  explicitly supplied (unavailable in Plan A's 64-bar 5m window).
- Strictly a peer ranker / triage signal: NEVER alters Fixed-R position sizing
  or strategy eligibility.

Pure Python stdlib + internal ``quant_core`` imports only; exact ``Decimal``
under ``@exact`` (prec=40, ROUND_HALF_EVEN); zero binary float literals; zero
network, filesystem, or wall-clock I/O.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal, Protocol, runtime_checkable

from .market_context.contracts import ONE, ZERO, exact
from .strategy_contracts import (
    HOUR_MS,
    HorizonLane,
    StrategyContractError,
    _normalize_for_json,
    canonical_sha256,
    require_contract,
    require_exact_int,
    require_strategy_id,
    require_symbol,
)

OPPORTUNITY_SCORE_V2_SCHEMA = "QUANT_OPPORTUNITY_SCORE_V2"
OPPORTUNITY_SCORE_BATCH_V2_SCHEMA = "QUANT_OPPORTUNITY_SCORE_BATCH_V2"
REGIME_V3_EXPECTED_SCHEMA = "QUANT_REGIME_ROUTER_V3_CORE"

MEMBERSHIP_SCORES_SEMANTIC = (
    "NON_PROBABILISTIC_DETERMINISTIC_MEMBERSHIP_NOT_CALIBRATED_POSTERIOR"
)
COMPRESSION_SEMANTICS_V3 = (
    "V3_CORE_UNIFIED_COMPRESSION_LT_0_65_DISTINCT_FROM_V2_LOW_0_70"
)
CROWDING_PENALTY_SEMANTIC = (
    "SAME_DIRECTION_CLUSTER_CROWDING_PENALTY_NOT_MEASURED_CORRELATION"
)
SCORING_AUTHORITY_ROLE = (
    "PEER_RANKER_TRIAGE_ONLY_NEVER_ALTERS_FIXED_R_OR_ELIGIBILITY"
)
RS_METRIC_NAME = "vol_adjusted_rs"
CARRY_DISJOINT_SEMANTIC = (
    "FAVORABLE_CARRY_BONUS_ONLY_ADVERSE_FUNDING_RESERVED_SOLELY_IN_U_RR"
)

FUNDING_SETTLEMENT_INTERVAL_HOURS = 8
FUNDING_SETTLEMENT_INTERVAL_MS = FUNDING_SETTLEMENT_INTERVAL_HOURS * HOUR_MS
FLOW_VAR_MIN_FINALIZED_5M_BARS = 336
DEFAULT_CLUSTER = "CRYPTO_USD_M"

_BPS_DIVISOR = Decimal("10000")
_TWO = Decimal("2")
_HALF = Decimal("0.5")
_FIVE = Decimal("5")
_TEN = Decimal("10")

REGIME_V3_PRIMARY_STATES: tuple[str, ...] = (
    "ALIGNED_TREND",
    "TREND_PULLBACK_CONTINUATION",
    "PURE_RANGE",
    "VOLATILITY_COMPRESSION_SQUEEZE",
    "TRANSITION_OR_DRIFTING_RANGE",
    "SHOCK_DISLOCATION",
)
REGIME_V3_STATE_CODES: Mapping[str, str] = MappingProxyType(
    {
        "ALIGNED_TREND": "A",
        "TREND_PULLBACK_CONTINUATION": "B",
        "PURE_RANGE": "C",
        "VOLATILITY_COMPRESSION_SQUEEZE": "D",
        "TRANSITION_OR_DRIFTING_RANGE": "E",
        "SHOCK_DISLOCATION": "F",
        "INSUFFICIENT_WARMUP": "INSUFFICIENT_WARMUP",
        "UNKNOWN": "UNKNOWN",
    }
)
REGIME_V3_ADMITTING_STATES: frozenset[str] = frozenset(
    {
        "ALIGNED_TREND",
        "TREND_PULLBACK_CONTINUATION",
        "PURE_RANGE",
        "VOLATILITY_COMPRESSION_SQUEEZE",
    }
)
REGIME_V3_DIRECTIONAL_TREND_STATES: frozenset[str] = frozenset(
    {
        "ALIGNED_TREND",
        "TREND_PULLBACK_CONTINUATION",
    }
)
REGIME_V3_NON_ADMITTING_STATES: frozenset[str] = frozenset(
    {
        "TRANSITION_OR_DRIFTING_RANGE",
        "SHOCK_DISLOCATION",
        "INSUFFICIENT_WARMUP",
        "UNKNOWN",
    }
)
REGIME_V3_FAIL_CLOSED_ZERO_SCORE_STATES: frozenset[str] = frozenset(
    {
        "SHOCK_DISLOCATION",
        "INSUFFICIENT_WARMUP",
        "UNKNOWN",
    }
)
VALID_REGIME_DIRECTIONS: frozenset[str] = frozenset({"UP", "DOWN", "NEUTRAL", "UNKNOWN"})
VALID_TRADE_DIRECTIONS: frozenset[str] = frozenset({"LONG", "SHORT"})

CORE_SUBSCORE_ORDER: tuple[str, ...] = (
    "u_regime",
    "u_rr",
    "u_geom",
    "u_rs",
    "u_carry",
)
ALL_SUBSCORE_ORDER: tuple[str, ...] = (*CORE_SUBSCORE_ORDER, "u_flow_var")

DEFAULT_SUBSCORE_WEIGHTS: Mapping[str, Decimal] = MappingProxyType(
    {
        "u_regime": Decimal("0.25"),
        "u_rr": Decimal("0.30"),
        "u_geom": Decimal("0.20"),
        "u_rs": Decimal("0.15"),
        "u_carry": Decimal("0.10"),
        "u_flow_var": ZERO,
    }
)

# Canonical machine-readable reason codes.
REASON_ADMITTED = "ADMITTED"
REASON_REGIME_WARMUP_NOT_OK = "REGIME_WARMUP_NOT_OK"
REASON_REGIME_SHOCK_ACTIVE = "REGIME_SHOCK_ACTIVE"
REASON_REGIME_STATE_NOT_ADMITTING = "REGIME_STATE_NOT_ADMITTING"
REASON_STRATEGY_NOT_ELIGIBLE_FOR_REGIME = "STRATEGY_NOT_ELIGIBLE_FOR_REGIME"
REASON_REGIME_DIRECTION_MISMATCH = "REGIME_DIRECTION_MISMATCH"
REASON_INVALID_GEOMETRY_LEVELS = "INVALID_GEOMETRY_LEVELS"
REASON_SOURCE_STALE = "SOURCE_STALE"
REASON_CANDIDATE_EXPIRED = "CANDIDATE_EXPIRED"
REASON_SPREAD_EXCEEDS_LIMIT = "SPREAD_EXCEEDS_LIMIT"
REASON_NET_RR_BELOW_MINIMUM = "NET_RR_BELOW_MINIMUM"
REASON_EMPTY_COMMON_FEATURE_INTERSECTION = "EMPTY_COMMON_FEATURE_INTERSECTION"
REASON_PROVISIONAL_TOP5_DEPTH_TELEMETRY_ONLY = "PROVISIONAL_TOP5_DEPTH_BELOW_THRESHOLD_TELEMETRY_ONLY"
REASON_FLOW_VAR_OMITTED_BY_DEFAULT = "FLOW_VAR_OMITTED_BY_DEFAULT"
REASON_FLOW_VAR_OMITTED_LT_336_5M_BARS = "FLOW_VAR_OMITTED_LT_336_5M_BARS"
REASON_FLOW_VAR_MISSING_VALUE = "FLOW_VAR_MISSING_VALUE"
REASON_MISSING_FUNDING_NO_ZERO_IMPUTATION = "MISSING_FUNDING_NO_ZERO_IMPUTATION"
REASON_MISSING_ATR_4H_NO_ZERO_IMPUTATION = "MISSING_ATR_4H_NO_ZERO_IMPUTATION"
REASON_MISSING_VOL_ADJ_RS_NO_ZERO_IMPUTATION = "MISSING_VOL_ADJ_RS_NO_ZERO_IMPUTATION"


def _require_decimal(value: object, field_name: str) -> Decimal:
    if type(value) is bool or isinstance(value, float):
        raise StrategyContractError("BINARY_FLOAT_OR_BOOL_FORBIDDEN", field_name)
    if not isinstance(value, Decimal) or not value.is_finite():
        raise StrategyContractError("INVALID_DECIMAL", field_name)
    return value


def _require_optional_decimal(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    return _require_decimal(value, field_name)


def _require_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise StrategyContractError("INVALID_BOOLEAN", field_name)
    return value


def _clip(value: Decimal, lower: Decimal, upper: Decimal) -> Decimal:
    if value < lower:
        return lower
    if value > upper:
        return upper
    return value


# ---------------------------------------------------------------------------
# Frozen RegimeSnapshotV3 Structural Protocol & Fail-Closed Coherence Adapter
# ---------------------------------------------------------------------------


@runtime_checkable
class RegimeSnapshotV3Protocol(Protocol):
    """Lightweight structural protocol matching Track B's frozen RegimeSnapshotV3."""

    @property
    def schema_version(self) -> str: ...

    @property
    def state(self) -> str: ...

    @property
    def state_code(self) -> str: ...

    @property
    def direction(self) -> str: ...

    @property
    def reason_codes(self) -> tuple[str, ...]: ...

    @property
    def warmup_ok(self) -> bool: ...

    @property
    def er_1d(self) -> Decimal | None: ...

    @property
    def er_4h(self) -> Decimal | None: ...

    @property
    def vol_ratio_4h(self) -> Decimal | None: ...

    @property
    def shock_active(self) -> bool: ...

    @property
    def liquidity_heuristic_ok(self) -> bool | None: ...

    @property
    def membership_scores(self) -> Mapping[str, Decimal]: ...

    @property
    def selected_membership_score(self) -> Decimal: ...

    @property
    def eligible_strategy_ids(self) -> tuple[str, ...]: ...


@dataclass(frozen=True, slots=True)
class RegimeSnapshotV3View:
    """Immutable validated adapter/fixture implementing ``RegimeSnapshotV3Protocol``.

    Enforces M-03 cross-field contract coherence (fail-closed against
    contradictory warmup/state/membership/shock/eligibility combinations).
    """

    state: str
    state_code: str
    direction: str
    reason_codes: tuple[str, ...]
    warmup_ok: bool
    er_1d: Decimal | None
    er_4h: Decimal | None
    vol_ratio_4h: Decimal | None
    shock_active: bool
    liquidity_heuristic_ok: bool | None
    membership_scores: Mapping[str, Decimal]
    selected_membership_score: Decimal
    eligible_strategy_ids: tuple[str, ...]
    schema_version: str = REGIME_V3_EXPECTED_SCHEMA
    membership_scores_semantic: str = MEMBERSHIP_SCORES_SEMANTIC
    compression_semantics: str = COMPRESSION_SEMANTICS_V3

    def __post_init__(self) -> None:
        require_contract(
            type(self.schema_version) is str and self.schema_version == REGIME_V3_EXPECTED_SCHEMA,
            "INVALID_REGIME_V3_SCHEMA_VERSION",
            repr(self.schema_version),
        )
        state_str = str(self.state)
        require_contract(
            isinstance(self.state, str) and state_str in REGIME_V3_STATE_CODES,
            "INVALID_REGIME_V3_STATE",
            repr(self.state),
        )
        object.__setattr__(self, "state", state_str)

        expected_code = REGIME_V3_STATE_CODES[state_str]
        require_contract(
            type(self.state_code) is str and self.state_code == expected_code,
            "INVALID_REGIME_V3_STATE_CODE",
            f"state={state_str} expected={expected_code} got={self.state_code!r}",
        )

        direction_str = str(self.direction)
        require_contract(
            isinstance(self.direction, str) and direction_str in VALID_REGIME_DIRECTIONS,
            "INVALID_REGIME_V3_DIRECTION",
            repr(self.direction),
        )
        object.__setattr__(self, "direction", direction_str)

        require_contract(
            type(self.reason_codes) is tuple
            and all(type(code) is str and bool(code) for code in self.reason_codes),
            "INVALID_REGIME_V3_REASON_CODES",
        )
        _require_bool(self.warmup_ok, "warmup_ok")
        _require_bool(self.shock_active, "shock_active")
        if self.liquidity_heuristic_ok is not None:
            _require_bool(self.liquidity_heuristic_ok, "liquidity_heuristic_ok")

        require_contract(
            self.membership_scores_semantic == MEMBERSHIP_SCORES_SEMANTIC,
            "INVALID_MEMBERSHIP_SCORES_SEMANTIC",
            repr(self.membership_scores_semantic),
        )
        require_contract(
            self.compression_semantics == COMPRESSION_SEMANTICS_V3,
            "INVALID_COMPRESSION_SEMANTICS",
            repr(self.compression_semantics),
        )

        er_1d = _require_optional_decimal(self.er_1d, "er_1d")
        er_4h = _require_optional_decimal(self.er_4h, "er_4h")
        vol_ratio_4h = _require_optional_decimal(self.vol_ratio_4h, "vol_ratio_4h")

        metrics = (er_1d, er_4h, vol_ratio_4h)
        all_none = all(val is None for val in metrics)
        all_present = all(val is not None for val in metrics)
        require_contract(all_none or all_present, "INCONSISTENT_PARTIAL_INDICATOR_METRICS")
        if all_present:
            assert er_1d is not None and er_4h is not None and vol_ratio_4h is not None
            require_contract(ZERO <= er_1d <= ONE, "ER_1D_OUT_OF_RANGE", repr(er_1d))
            require_contract(ZERO <= er_4h <= ONE, "ER_4H_OUT_OF_RANGE", repr(er_4h))
            require_contract(vol_ratio_4h > ZERO, "NON_POSITIVE_VOL_RATIO_4H", repr(vol_ratio_4h))

        require_contract(
            type(self.eligible_strategy_ids) is tuple
            and all(type(sid) is str and bool(sid) for sid in self.eligible_strategy_ids)
            and len(set(self.eligible_strategy_ids)) == len(self.eligible_strategy_ids),
            "INVALID_ELIGIBLE_STRATEGY_IDS",
        )

        require_contract(isinstance(self.membership_scores, Mapping), "INVALID_MEMBERSHIP_SCORES")
        frozen_scores: dict[str, Decimal] = {}
        for key in REGIME_V3_PRIMARY_STATES:
            require_contract(key in self.membership_scores, "MISSING_MEMBERSHIP_SCORE", key)
            score = _require_decimal(self.membership_scores[key], f"membership_scores[{key}]")
            require_contract(ZERO <= score <= ONE, "MEMBERSHIP_SCORE_OUT_OF_RANGE", key)
            frozen_scores[key] = score
        require_contract(
            len(self.membership_scores) == len(REGIME_V3_PRIMARY_STATES),
            "UNEXPECTED_MEMBERSHIP_SCORE_KEYS",
        )
        object.__setattr__(self, "membership_scores", MappingProxyType(frozen_scores))

        selected = _require_decimal(self.selected_membership_score, "selected_membership_score")
        require_contract(ZERO <= selected <= ONE, "SELECTED_MEMBERSHIP_SCORE_OUT_OF_RANGE")

        # Cross-field M-03 coherence checks.
        if state_str == "INSUFFICIENT_WARMUP":
            require_contract(not self.warmup_ok, "INCONSISTENT_WARMUP_OK_FOR_INSUFFICIENT_WARMUP")
        if not self.warmup_ok:
            require_contract(
                state_str in ("INSUFFICIENT_WARMUP", "UNKNOWN"),
                "WARMUP_FALSE_WITH_PRIMARY_STATE",
                state_str,
            )
            require_contract(all_none, "WARMUP_FALSE_WITH_POPULATED_METRICS")
            require_contract(not self.shock_active, "WARMUP_FALSE_WITH_ACTIVE_SHOCK")
            require_contract(len(self.eligible_strategy_ids) == 0, "WARMUP_FALSE_WITH_ELIGIBLE_STRATEGIES")
        elif state_str in REGIME_V3_PRIMARY_STATES:
            require_contract(all_present, "PRIMARY_STATE_MISSING_INDICATOR_METRICS", state_str)

        if self.shock_active:
            require_contract(
                state_str == "SHOCK_DISLOCATION",
                "SHOCK_ACTIVE_WITH_NON_SHOCK_STATE",
                state_str,
            )

        if state_str in REGIME_V3_NON_ADMITTING_STATES:
            require_contract(
                len(self.eligible_strategy_ids) == 0,
                "NON_ADMITTING_STATE_HAS_ELIGIBLE_STRATEGIES",
                state_str,
            )
        elif state_str in REGIME_V3_ADMITTING_STATES:
            require_contract(
                len(self.eligible_strategy_ids) >= 1,
                "ADMITTING_STATE_MISSING_ELIGIBLE_STRATEGIES",
                state_str,
            )

        require_contract(
            frozen_scores["TRANSITION_OR_DRIFTING_RANGE"] == ZERO,
            "NONZERO_STATE_E_MEMBERSHIP_SCORE",
        )
        require_contract(
            frozen_scores["SHOCK_DISLOCATION"] == ZERO,
            "NONZERO_STATE_F_MEMBERSHIP_SCORE",
        )
        if state_str in REGIME_V3_FAIL_CLOSED_ZERO_SCORE_STATES:
            require_contract(
                all(val == ZERO for val in frozen_scores.values()),
                "NONZERO_MEMBERSHIP_SCORE_FOR_FAIL_CLOSED_STATE",
                state_str,
            )
            require_contract(
                selected == ZERO,
                "INCONSISTENT_SELECTED_MEMBERSHIP_SCORE",
                f"state={state_str} expected=0 got={selected}",
            )
        else:
            expected_selected = frozen_scores[state_str]
            require_contract(
                selected == expected_selected,
                "INCONSISTENT_SELECTED_MEMBERSHIP_SCORE",
                f"state={state_str} expected={expected_selected} got={selected}",
            )

    def to_canonical_dict(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "state": self.state,
                "state_code": self.state_code,
                "direction": self.direction,
                "reason_codes": list(self.reason_codes),
                "warmup_ok": self.warmup_ok,
                "er_1d": self.er_1d,
                "er_4h": self.er_4h,
                "vol_ratio_4h": self.vol_ratio_4h,
                "shock_active": self.shock_active,
                "liquidity_heuristic_ok": self.liquidity_heuristic_ok,
                "membership_scores": dict(self.membership_scores),
                "selected_membership_score": self.selected_membership_score,
                "eligible_strategy_ids": list(self.eligible_strategy_ids),
                "membership_scores_semantic": self.membership_scores_semantic,
                "compression_semantics": self.compression_semantics,
            }
        )


def validate_regime_snapshot_v3(snapshot: RegimeSnapshotV3Protocol) -> RegimeSnapshotV3View:
    """Adapt and fail-closed validate any object conforming to ``RegimeSnapshotV3Protocol``."""
    require_contract(
        isinstance(snapshot, RegimeSnapshotV3Protocol),
        "INVALID_REGIME_SNAPSHOT_V3_PROTOCOL",
        type(snapshot).__name__,
    )
    membership_semantic = getattr(snapshot, "membership_scores_semantic", MEMBERSHIP_SCORES_SEMANTIC)
    compression_semantic = getattr(snapshot, "compression_semantics", COMPRESSION_SEMANTICS_V3)
    return RegimeSnapshotV3View(
        schema_version=snapshot.schema_version,
        state=snapshot.state,
        state_code=snapshot.state_code,
        direction=snapshot.direction,
        reason_codes=snapshot.reason_codes,
        warmup_ok=snapshot.warmup_ok,
        er_1d=snapshot.er_1d,
        er_4h=snapshot.er_4h,
        vol_ratio_4h=snapshot.vol_ratio_4h,
        shock_active=snapshot.shock_active,
        liquidity_heuristic_ok=snapshot.liquidity_heuristic_ok,
        membership_scores=snapshot.membership_scores,
        selected_membership_score=snapshot.selected_membership_score,
        eligible_strategy_ids=snapshot.eligible_strategy_ids,
        membership_scores_semantic=membership_semantic,
        compression_semantics=compression_semantic,
    )


# ---------------------------------------------------------------------------
# Exact Fixed UTC 8-Hour Funding Settlement Counting
# ---------------------------------------------------------------------------


def count_utc_8h_funding_settlements(
    start_ms: int,
    end_ms: int,
    *,
    include_start_boundary: bool = False,
) -> int:
    """Count exact fixed UTC 8-hour funding settlement boundaries (00/08/16Z).

    By default counts boundaries ``t`` with ``t % 28_800_000 == 0`` satisfying
    ``start_ms < t <= end_ms``. When ``include_start_boundary=True``, counts
    ``start_ms <= t <= end_ms``. Never truncates via ``(end_ms - start_ms) // 8h``.
    """
    require_exact_int(start_ms, "start_ms", minimum=0)
    require_exact_int(end_ms, "end_ms", minimum=1)
    _require_bool(include_start_boundary, "include_start_boundary")
    require_contract(end_ms > start_ms, "INVALID_HOLDING_INTERVAL", f"{start_ms}>={end_ms}")
    width = FUNDING_SETTLEMENT_INTERVAL_MS
    if include_start_boundary:
        if start_ms == 0:
            return (end_ms // width) + 1
        return (end_ms // width) - ((start_ms - 1) // width)
    return (end_ms // width) - (start_ms // width)


def list_utc_8h_funding_settlements(
    start_ms: int,
    end_ms: int,
    *,
    include_start_boundary: bool = False,
) -> tuple[int, ...]:
    """Return exact epoch-ms timestamps of fixed UTC 8h settlements in the interval."""
    count = count_utc_8h_funding_settlements(
        start_ms,
        end_ms,
        include_start_boundary=include_start_boundary,
    )
    if count == 0:
        return ()
    width = FUNDING_SETTLEMENT_INTERVAL_MS
    if include_start_boundary:
        first_idx = (start_ms + width - 1) // width
    else:
        first_idx = (start_ms // width) + 1
    return tuple((first_idx + offset) * width for offset in range(count))


def conservative_funding_settlement_ceiling(planned_hold_ms: int) -> int:
    """Return worst-case maximum UTC 8h settlements for an unanchored holding duration.

    For any interval ``(a, a + L]`` of length ``L > 0``, the maximum number of
    fixed 8h UTC boundaries crossed over all start times ``a`` equals
    ``ceil(L / 8h) = (L + 8h - 1) // 8h``. Never truncates via ``L // 8h``.
    """
    require_exact_int(planned_hold_ms, "planned_hold_ms", minimum=1)
    width = FUNDING_SETTLEMENT_INTERVAL_MS
    return (planned_hold_ms + width - 1) // width


# ---------------------------------------------------------------------------
# Scoring Policy, Exposure & Candidate Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ActiveExposureV2:
    """Read-only active portfolio exposure used solely for ``gamma_crowd`` calculation."""

    symbol: str
    direction: Literal["LONG", "SHORT"]
    cluster: str | None = None

    def __post_init__(self) -> None:
        require_symbol(self.symbol)
        require_contract(
            type(self.direction) is str and self.direction in VALID_TRADE_DIRECTIONS,
            "INVALID_EXPOSURE_DIRECTION",
            repr(self.direction),
        )
        if self.cluster is not None:
            require_contract(type(self.cluster) is str and bool(self.cluster), "INVALID_CLUSTER")


@dataclass(frozen=True, slots=True)
class OpportunityScoringPolicyV2:
    """Deterministic policy separating hard admission gates from bounded [0, 1] soft scoring."""

    max_source_age_ms: int = 300_000
    max_spread_bps: Decimal = Decimal("50")
    fee_bps: Decimal = Decimal("5")
    slippage_bps: Decimal = Decimal("5")
    adverse_funding_floor_rate: Decimal = ZERO
    min_net_rr: Decimal = Decimal("1.0")
    rr_norm_floor: Decimal = Decimal("1.0")
    rr_norm_cap: Decimal = Decimal("4.0")
    # Geometry ATR-scale normalizer parameters (strictly separate from R:R ratio).
    stop_atr_min: Decimal = Decimal("0.25")
    stop_atr_ideal_low: Decimal = Decimal("1.0")
    stop_atr_ideal_high: Decimal = Decimal("2.5")
    stop_atr_max: Decimal = Decimal("5.0")
    target_atr_min: Decimal = Decimal("0.5")
    target_atr_ideal_low: Decimal = Decimal("1.5")
    target_atr_ideal_high: Decimal = Decimal("6.0")
    target_atr_max: Decimal = Decimal("12.0")
    # Single-peer fallback scale for vol_adjusted_rs when only 1 peer is admitted.
    single_peer_rs_scale: Decimal = Decimal("3.0")
    # Disjoint favorable carry bonus cap in bps across planned holding window.
    carry_bonus_cap_bps: Decimal = Decimal("30")
    # Same-direction / cluster crowding penalty (NOT correlation).
    crowding_same_symbol_penalty: Decimal = Decimal("0.20")
    crowding_same_cluster_penalty: Decimal = Decimal("0.10")
    max_crowding_penalty: Decimal = Decimal("0.35")
    # flow_var is omitted by default (unavailable in Plan A's 64-bar 5m input).
    include_flow_var: bool = False
    weights: Mapping[str, Decimal] = DEFAULT_SUBSCORE_WEIGHTS

    def __post_init__(self) -> None:
        require_exact_int(self.max_source_age_ms, "max_source_age_ms", minimum=1_000, maximum=86_400_000)
        _require_bool(self.include_flow_var, "include_flow_var")

        max_spread = _require_decimal(self.max_spread_bps, "max_spread_bps")
        fee = _require_decimal(self.fee_bps, "fee_bps")
        slip = _require_decimal(self.slippage_bps, "slippage_bps")
        fund_floor = _require_decimal(self.adverse_funding_floor_rate, "adverse_funding_floor_rate")
        min_rr = _require_decimal(self.min_net_rr, "min_net_rr")
        rr_floor = _require_decimal(self.rr_norm_floor, "rr_norm_floor")
        rr_cap = _require_decimal(self.rr_norm_cap, "rr_norm_cap")
        s_min = _require_decimal(self.stop_atr_min, "stop_atr_min")
        s_lo = _require_decimal(self.stop_atr_ideal_low, "stop_atr_ideal_low")
        s_hi = _require_decimal(self.stop_atr_ideal_high, "stop_atr_ideal_high")
        s_max = _require_decimal(self.stop_atr_max, "stop_atr_max")
        t_min = _require_decimal(self.target_atr_min, "target_atr_min")
        t_lo = _require_decimal(self.target_atr_ideal_low, "target_atr_ideal_low")
        t_hi = _require_decimal(self.target_atr_ideal_high, "target_atr_ideal_high")
        t_max = _require_decimal(self.target_atr_max, "target_atr_max")
        rs_scale = _require_decimal(self.single_peer_rs_scale, "single_peer_rs_scale")
        carry_cap = _require_decimal(self.carry_bonus_cap_bps, "carry_bonus_cap_bps")
        c_sym = _require_decimal(self.crowding_same_symbol_penalty, "crowding_same_symbol_penalty")
        c_clu = _require_decimal(self.crowding_same_cluster_penalty, "crowding_same_cluster_penalty")
        c_max = _require_decimal(self.max_crowding_penalty, "max_crowding_penalty")

        require_contract(max_spread > ZERO, "INVALID_MAX_SPREAD_BPS")
        require_contract(fee >= ZERO and slip >= ZERO and fund_floor >= ZERO, "INVALID_COST_PARAMS")
        require_contract(min_rr > ZERO, "INVALID_MIN_NET_RR")
        require_contract(ZERO <= rr_floor < rr_cap, "INVALID_RR_NORM_BOUNDS")
        require_contract(ZERO < s_min < s_lo <= s_hi < s_max, "INVALID_STOP_ATR_BOUNDS")
        require_contract(ZERO < t_min < t_lo <= t_hi < t_max, "INVALID_TARGET_ATR_BOUNDS")
        require_contract(rs_scale > ZERO, "INVALID_RS_SCALE")
        require_contract(carry_cap > ZERO, "INVALID_CARRY_BONUS_CAP")
        require_contract(
            ZERO <= c_sym <= ONE and ZERO <= c_clu <= ONE and ZERO <= c_max <= ONE,
            "INVALID_CROWDING_PENALTY_BOUNDS",
        )

        require_contract(isinstance(self.weights, Mapping), "INVALID_WEIGHTS_MAPPING")
        frozen_weights: dict[str, Decimal] = {}
        for key in ALL_SUBSCORE_ORDER:
            raw = self.weights.get(key, ZERO)
            val = _require_decimal(raw, f"weights[{key}]")
            require_contract(val >= ZERO, "NEGATIVE_SUBSCORE_WEIGHT", key)
            frozen_weights[key] = val
        unknown_keys = set(self.weights.keys()) - set(ALL_SUBSCORE_ORDER)
        require_contract(not unknown_keys, "UNKNOWN_SUBSCORE_WEIGHT_KEYS", repr(sorted(unknown_keys)))
        if not self.include_flow_var:
            frozen_weights["u_flow_var"] = ZERO
        enabled_keys = ALL_SUBSCORE_ORDER if self.include_flow_var else CORE_SUBSCORE_ORDER
        require_contract(
            sum((frozen_weights[k] for k in enabled_keys), ZERO) > ZERO,
            "ZERO_TOTAL_SUBSCORE_WEIGHTS",
        )
        object.__setattr__(self, "weights", MappingProxyType(frozen_weights))


@dataclass(frozen=True, slots=True)
class OpportunityCandidateV2:
    """Immutable candidate input for ``OpportunityScoreV2`` peer ranking."""

    candidate_id: str
    symbol: str
    strategy_id: str
    direction: Literal["LONG", "SHORT"]
    horizon_lane: HorizonLane
    regime_snapshot: RegimeSnapshotV3Protocol
    source_published_ms: int
    entry_price: Decimal
    stop_price: Decimal
    target_price: Decimal
    planned_hold_ms: int
    planned_entry_ms: int | None = None
    expiry_ms: int | None = None
    spread_bps: Decimal | None = None
    atr_4h: Decimal | None = None
    return_168h: Decimal | None = None
    realized_vol_168h: Decimal | None = None
    vol_adjusted_rs: Decimal | None = None
    funding_rate_8h: Decimal | None = None
    flow_var_z: Decimal | None = None
    finalized_5m_bar_count: int = 0
    cluster: str | None = None

    def __post_init__(self) -> None:
        require_contract(
            type(self.candidate_id) is str and 1 <= len(self.candidate_id) <= 128,
            "INVALID_CANDIDATE_ID",
        )
        require_symbol(self.symbol)
        require_strategy_id(self.strategy_id)
        require_contract(
            type(self.direction) is str and self.direction in VALID_TRADE_DIRECTIONS,
            "INVALID_CANDIDATE_DIRECTION",
            repr(self.direction),
        )
        require_contract(isinstance(self.horizon_lane, HorizonLane), "INVALID_HORIZON_LANE")
        validated_regime = validate_regime_snapshot_v3(self.regime_snapshot)
        object.__setattr__(self, "regime_snapshot", validated_regime)
        require_exact_int(self.source_published_ms, "source_published_ms", minimum=1)
        _require_decimal(self.entry_price, "entry_price")
        _require_decimal(self.stop_price, "stop_price")
        _require_decimal(self.target_price, "target_price")
        require_exact_int(self.planned_hold_ms, "planned_hold_ms", minimum=1)
        if self.planned_entry_ms is not None:
            require_exact_int(self.planned_entry_ms, "planned_entry_ms", minimum=0)
        if self.expiry_ms is not None:
            require_exact_int(self.expiry_ms, "expiry_ms", minimum=1)
        spread = _require_optional_decimal(self.spread_bps, "spread_bps")
        if spread is not None:
            require_contract(spread >= ZERO, "NEGATIVE_SPREAD_BPS")
        atr = _require_optional_decimal(self.atr_4h, "atr_4h")
        if atr is not None:
            require_contract(atr > ZERO, "NON_POSITIVE_ATR_4H")
        _require_optional_decimal(self.return_168h, "return_168h")
        rvol = _require_optional_decimal(self.realized_vol_168h, "realized_vol_168h")
        if rvol is not None:
            require_contract(rvol > ZERO, "NON_POSITIVE_REALIZED_VOL_168H")
        _require_optional_decimal(self.vol_adjusted_rs, "vol_adjusted_rs")
        _require_optional_decimal(self.funding_rate_8h, "funding_rate_8h")
        _require_optional_decimal(self.flow_var_z, "flow_var_z")
        require_exact_int(self.finalized_5m_bar_count, "finalized_5m_bar_count", minimum=0)
        if self.cluster is not None:
            require_contract(type(self.cluster) is str and bool(self.cluster), "INVALID_CLUSTER")


# ---------------------------------------------------------------------------
# Output Contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class OpportunityScoreResultV2:
    """Immutable per-candidate evaluation result from ``OpportunityScoreV2``."""

    candidate_id: str
    symbol: str
    strategy_id: str
    direction: Literal["LONG", "SHORT"]
    horizon_lane: HorizonLane
    tick_ms: int
    regime_state: str
    regime_state_code: str
    admitted: bool
    hard_gate_reasons: tuple[str, ...]
    telemetry_reasons: tuple[str, ...]
    missing_features: tuple[str, ...]
    a_common: tuple[str, ...]
    excluded_from_a_common: tuple[str, ...]
    effective_weights: Mapping[str, Decimal]
    sub_scores: Mapping[str, Decimal | None]
    vol_adjusted_rs_raw: Decimal | None
    rs_normalization_mode: str | None
    rr_net_fee_slip_only: Decimal | None
    rr_net_conservative: Decimal | None
    funding_settlement_count: int
    funding_settlement_method: str
    adverse_funding_reserve_per_unit: Decimal | None
    favorable_carry_bps: Decimal | None
    gamma_crowd: Decimal
    base_score: Decimal | None
    composite_score: Decimal | None
    rank: int | None
    rank_status: str
    result_sha256: str
    schema_version: str = OPPORTUNITY_SCORE_V2_SCHEMA
    rs_metric_name: str = RS_METRIC_NAME
    carry_disjoint_semantic: str = CARRY_DISJOINT_SEMANTIC
    crowding_penalty_semantic: str = CROWDING_PENALTY_SEMANTIC
    scoring_role: str = SCORING_AUTHORITY_ROLE
    adverse_funding_double_penalized: Literal[False] = False
    fixed_r_authority_preserved: Literal[True] = True
    sizing_override_allowed: Literal[False] = False
    eligibility_override_allowed: Literal[False] = False

    def __post_init__(self) -> None:
        require_contract(self.schema_version == OPPORTUNITY_SCORE_V2_SCHEMA, "INVALID_SCORE_SCHEMA")
        require_contract(self.adverse_funding_double_penalized is False, "DOUBLE_PENALIZED_FUNDING_FORBIDDEN")
        require_contract(self.fixed_r_authority_preserved is True, "FIXED_R_AUTHORITY_VIOLATION")
        require_contract(self.sizing_override_allowed is False, "SIZING_OVERRIDE_FORBIDDEN")
        require_contract(self.eligibility_override_allowed is False, "ELIGIBILITY_OVERRIDE_FORBIDDEN")
        _require_bool(self.admitted, "admitted")
        if self.admitted:
            require_contract(
                self.hard_gate_reasons == (REASON_ADMITTED,),
                "ADMITTED_RESULT_MUST_HAVE_ADMITTED_REASON",
            )
        else:
            require_contract(
                len(self.hard_gate_reasons) >= 1 and REASON_ADMITTED not in self.hard_gate_reasons,
                "REJECTED_RESULT_MUST_HAVE_FAILURE_REASONS",
            )
            require_contract(
                self.composite_score is None and self.rank is None,
                "REJECTED_CANDIDATE_MUST_NOT_BE_SCORED_OR_RANKED",
            )
        if self.rank is not None:
            require_exact_int(self.rank, "rank", minimum=1)
            require_contract(
                self.admitted and self.composite_score is not None,
                "RANKED_RESULT_MUST_BE_ADMITTED_AND_SCORED",
            )
        if self.composite_score is not None:
            _require_decimal(self.composite_score, "composite_score")
            require_contract(ZERO <= self.composite_score <= ONE, "COMPOSITE_SCORE_OUT_OF_RANGE")
        if self.base_score is not None:
            _require_decimal(self.base_score, "base_score")
            require_contract(ZERO <= self.base_score <= ONE, "BASE_SCORE_OUT_OF_RANGE")
        _require_decimal(self.gamma_crowd, "gamma_crowd")
        require_contract(ZERO <= self.gamma_crowd <= ONE, "GAMMA_CROWD_OUT_OF_RANGE")
        frozen_weights: dict[str, Decimal] = {}
        for key, weight in self.effective_weights.items():
            w = _require_decimal(weight, f"effective_weights[{key}]")
            require_contract(ZERO <= w <= ONE, "EFFECTIVE_WEIGHT_OUT_OF_RANGE", key)
            frozen_weights[key] = w
        object.__setattr__(self, "effective_weights", MappingProxyType(frozen_weights))
        frozen_subs: dict[str, Decimal | None] = {}
        for key, val in self.sub_scores.items():
            if val is not None:
                v = _require_decimal(val, f"sub_scores[{key}]")
                require_contract(ZERO <= v <= ONE, "SUBSCORE_OUT_OF_RANGE", key)
                frozen_subs[key] = v
            else:
                frozen_subs[key] = None
        object.__setattr__(self, "sub_scores", MappingProxyType(frozen_subs))

    def to_canonical_dict(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "candidate_id": self.candidate_id,
                "symbol": self.symbol,
                "strategy_id": self.strategy_id,
                "direction": self.direction,
                "horizon_lane": self.horizon_lane.value,
                "tick_ms": self.tick_ms,
                "regime_state": self.regime_state,
                "regime_state_code": self.regime_state_code,
                "admitted": self.admitted,
                "hard_gate_reasons": list(self.hard_gate_reasons),
                "telemetry_reasons": list(self.telemetry_reasons),
                "missing_features": list(self.missing_features),
                "a_common": list(self.a_common),
                "excluded_from_a_common": list(self.excluded_from_a_common),
                "effective_weights": dict(self.effective_weights),
                "sub_scores": dict(self.sub_scores),
                "vol_adjusted_rs_raw": self.vol_adjusted_rs_raw,
                "rs_normalization_mode": self.rs_normalization_mode,
                "rr_net_fee_slip_only": self.rr_net_fee_slip_only,
                "rr_net_conservative": self.rr_net_conservative,
                "funding_settlement_count": self.funding_settlement_count,
                "funding_settlement_method": self.funding_settlement_method,
                "adverse_funding_reserve_per_unit": self.adverse_funding_reserve_per_unit,
                "favorable_carry_bps": self.favorable_carry_bps,
                "gamma_crowd": self.gamma_crowd,
                "base_score": self.base_score,
                "composite_score": self.composite_score,
                "rank": self.rank,
                "rank_status": self.rank_status,
                "rs_metric_name": self.rs_metric_name,
                "carry_disjoint_semantic": self.carry_disjoint_semantic,
                "crowding_penalty_semantic": self.crowding_penalty_semantic,
                "scoring_role": self.scoring_role,
                "adverse_funding_double_penalized": self.adverse_funding_double_penalized,
                "fixed_r_authority_preserved": self.fixed_r_authority_preserved,
                "sizing_override_allowed": self.sizing_override_allowed,
                "eligibility_override_allowed": self.eligibility_override_allowed,
                "result_sha256": self.result_sha256,
            }
        )


@dataclass(frozen=True, slots=True)
class OpportunityScoringBatchV2:
    """Immutable same-tick peer ranking batch produced by ``score_opportunities_v2``."""

    tick_ms: int
    a_common: tuple[str, ...]
    excluded_from_a_common: tuple[str, ...]
    effective_weights: Mapping[str, Decimal]
    results: tuple[OpportunityScoreResultV2, ...]
    batch_sha256: str
    schema_version: str = OPPORTUNITY_SCORE_BATCH_V2_SCHEMA
    scoring_role: str = SCORING_AUTHORITY_ROLE
    fixed_r_authority_preserved: Literal[True] = True

    def to_canonical_dict(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "tick_ms": self.tick_ms,
                "a_common": list(self.a_common),
                "excluded_from_a_common": list(self.excluded_from_a_common),
                "effective_weights": dict(self.effective_weights),
                "results": [item.to_canonical_dict() for item in self.results],
                "scoring_role": self.scoring_role,
                "fixed_r_authority_preserved": self.fixed_r_authority_preserved,
                "batch_sha256": self.batch_sha256,
            }
        )


# ---------------------------------------------------------------------------
# Pure Deterministic Sub-Score & Crowding Computations
# ---------------------------------------------------------------------------


def _trapezoid_score(
    value: Decimal,
    low_zero: Decimal,
    ideal_low: Decimal,
    ideal_high: Decimal,
    high_zero: Decimal,
) -> Decimal:
    if value <= low_zero or value >= high_zero:
        return ZERO
    if ideal_low <= value <= ideal_high:
        return ONE
    if value < ideal_low:
        return (value - low_zero) / (ideal_low - low_zero)
    return (high_zero - value) / (high_zero - ideal_high)


@exact
def compute_u_geom(
    *,
    entry_price: Decimal,
    stop_price: Decimal,
    target_price: Decimal,
    direction: Literal["LONG", "SHORT"],
    atr_4h: Decimal,
    policy: OpportunityScoringPolicyV2,
) -> Decimal:
    """Reproducible ATR-normalized setup geometry score in ``[0, 1]``.

    Evaluates scale realism of both stop distance (``stop_atr``) and target
    distance (``target_atr``) relative to 4H ATR, strictly distinct from the
    cost-adjusted reward-to-risk ratio ``u_rr``.
    """
    sign = Decimal(1) if direction == "LONG" else Decimal(-1)
    gross_risk = sign * (entry_price - stop_price)
    gross_reward = sign * (target_price - entry_price)
    require_contract(gross_risk > ZERO and gross_reward > ZERO, "INVALID_GEOMETRY_LEVELS")
    require_contract(atr_4h > ZERO, "NON_POSITIVE_ATR_4H")

    stop_atr = gross_risk / atr_4h
    target_atr = gross_reward / atr_4h
    g_stop = _trapezoid_score(
        stop_atr,
        policy.stop_atr_min,
        policy.stop_atr_ideal_low,
        policy.stop_atr_ideal_high,
        policy.stop_atr_max,
    )
    g_target = _trapezoid_score(
        target_atr,
        policy.target_atr_min,
        policy.target_atr_ideal_low,
        policy.target_atr_ideal_high,
        policy.target_atr_max,
    )
    return _clip(_HALF * (g_stop + g_target), ZERO, ONE)


@exact
def compute_rr_and_carry(
    *,
    entry_price: Decimal,
    stop_price: Decimal,
    target_price: Decimal,
    direction: Literal["LONG", "SHORT"],
    settlement_count: int,
    funding_rate_8h: Decimal | None,
    policy: OpportunityScoringPolicyV2,
) -> tuple[Decimal, Decimal | None, Decimal | None, Decimal | None, Decimal | None, Decimal | None]:
    """Compute fee/slippage R:R, conservative funding-adjusted ``u_rr``, and disjoint ``u_carry``.

    Returns:
        ``(rr_fee_slip_only, rr_net_conservative, u_rr, adverse_reserve_per_unit,
           favorable_carry_bps, u_carry)``

    Disjointness invariant:
        - Adverse funding (``sign * funding_rate_8h > 0``) enters
          ``adverse_reserve_per_unit`` -> ``rr_net_conservative`` -> ``u_rr`` ONLY.
        - ``u_carry`` depends ONLY on ``max(0, -sign * funding_rate_8h)`` and is
          identically ``0`` for every neutral or adverse funding rate.
        - When ``settlement_count > 0`` and ``funding_rate_8h is None``, returns
          ``None`` for funding-dependent metrics (zero silent zero-imputation).
    """
    sign = Decimal(1) if direction == "LONG" else Decimal(-1)
    fee_rate = policy.fee_bps / _BPS_DIVISOR
    slip_rate = policy.slippage_bps / _BPS_DIVISOR

    entry_eff = entry_price * (ONE + sign * slip_rate)
    stop_eff = stop_price * (ONE - sign * slip_rate)
    target_eff = target_price * (ONE - sign * slip_rate)

    fee_on_target = (entry_eff + target_eff) * fee_rate
    fee_on_stop = (entry_eff + stop_eff) * fee_rate

    reward_fee_slip = sign * (target_eff - entry_eff) - fee_on_target
    risk_fee_slip = sign * (entry_eff - stop_eff) + fee_on_stop
    require_contract(risk_fee_slip > ZERO, "INVALID_NET_RISK")
    rr_fee_slip_only = reward_fee_slip / risk_fee_slip

    if settlement_count == 0:
        u_rr = _clip(
            (rr_fee_slip_only - policy.rr_norm_floor) / (policy.rr_norm_cap - policy.rr_norm_floor),
            ZERO,
            ONE,
        )
        return (rr_fee_slip_only, rr_fee_slip_only, u_rr, ZERO, ZERO, ZERO)

    if funding_rate_8h is None:
        return (rr_fee_slip_only, None, None, None, None, None)

    signed_rate = sign * funding_rate_8h
    adverse_rate = max(ZERO, signed_rate, policy.adverse_funding_floor_rate)
    adverse_reserve_per_unit = entry_price * adverse_rate * Decimal(settlement_count)

    net_reward = reward_fee_slip - adverse_reserve_per_unit
    net_risk = risk_fee_slip + adverse_reserve_per_unit
    rr_net_conservative = net_reward / net_risk
    u_rr = _clip(
        (rr_net_conservative - policy.rr_norm_floor) / (policy.rr_norm_cap - policy.rr_norm_floor),
        ZERO,
        ONE,
    )

    # Disjoint favorable carry bonus: strictly 0 when funding is neutral or adverse.
    favorable_rate = max(ZERO, -signed_rate)
    favorable_carry_bps = favorable_rate * _BPS_DIVISOR * Decimal(settlement_count)
    u_carry = _clip(favorable_carry_bps / policy.carry_bonus_cap_bps, ZERO, ONE)
    return (
        rr_fee_slip_only,
        rr_net_conservative,
        u_rr,
        adverse_reserve_per_unit,
        favorable_carry_bps,
        u_carry,
    )


@exact
def compute_vol_adjusted_rs_raw(candidate: OpportunityCandidateV2) -> tuple[Decimal | None, tuple[str, ...]]:
    """Compute directional volatility-adjusted relative strength without zero-imputation."""
    sign = Decimal(1) if candidate.direction == "LONG" else Decimal(-1)
    if candidate.vol_adjusted_rs is not None:
        return (candidate.vol_adjusted_rs, ())
    missing: list[str] = []
    if candidate.return_168h is None:
        missing.append("return_168h")
    if candidate.realized_vol_168h is None:
        missing.append("realized_vol_168h")
    if missing:
        return (None, tuple(missing))
    assert candidate.return_168h is not None and candidate.realized_vol_168h is not None
    return (sign * (candidate.return_168h / candidate.realized_vol_168h), ())


@exact
def compute_gamma_crowd(
    *,
    symbol: str,
    direction: Literal["LONG", "SHORT"],
    candidate_cluster: str | None,
    active_exposures: Sequence[ActiveExposureV2],
    cluster_map: Mapping[str, str] | None,
    policy: OpportunityScoringPolicyV2,
) -> Decimal:
    """Same-direction / cluster crowding penalty in ``[0, max_crowding_penalty]``.

    Explicitly NOT a measured correlation estimate.
    """
    if not active_exposures:
        return ZERO
    clusters = cluster_map or {}
    target_cluster = candidate_cluster or clusters.get(symbol, DEFAULT_CLUSTER)
    same_symbol_same_dir = 0
    other_cluster_same_dir = 0
    for exp in active_exposures:
        if exp.direction != direction:
            continue
        if exp.symbol == symbol:
            same_symbol_same_dir += 1
        else:
            exp_cluster = exp.cluster or clusters.get(exp.symbol, DEFAULT_CLUSTER)
            if exp_cluster == target_cluster:
                other_cluster_same_dir += 1
    raw_penalty = (
        Decimal(same_symbol_same_dir) * policy.crowding_same_symbol_penalty
        + Decimal(other_cluster_same_dir) * policy.crowding_same_cluster_penalty
    )
    return _clip(raw_penalty, ZERO, policy.max_crowding_penalty)


def _direction_matches_regime(trade_direction: str, regime_direction: str) -> bool:
    return (trade_direction == "LONG" and regime_direction == "UP") or (
        trade_direction == "SHORT" and regime_direction == "DOWN"
    )


def _normalize_cross_sectional_rs(
    raw_by_id: Mapping[str, Decimal],
    *,
    single_peer_scale: Decimal,
) -> tuple[dict[str, Decimal], str]:
    """Cross-sectionally normalize ``vol_adjusted_rs`` across same-tick admitted peers."""
    if not raw_by_id:
        return ({}, "NONE")
    if len(raw_by_id) == 1:
        cid, value = next(iter(raw_by_id.items()))
        score = _clip((value + single_peer_scale) / (_TWO * single_peer_scale), ZERO, ONE)
        return ({cid: score}, "SINGLE_PEER_BOUNDED_VOL_ADJUSTED_RS")

    values = tuple(raw_by_id.values())
    denom = Decimal(len(values) - 1)
    normalized: dict[str, Decimal] = {}
    for cid, val in raw_by_id.items():
        less = sum(1 for other in values if other < val)
        equal = sum(1 for other in values if other == val)
        midrank = Decimal(less) + Decimal(equal - 1) / _TWO
        normalized[cid] = _clip(midrank / denom, ZERO, ONE)
    return (normalized, "CROSS_SECTIONAL_PERCENTILE_VOL_ADJUSTED_RS")


def _compute_result_digest(payload: dict[str, Any]) -> str:
    return canonical_sha256({k: v for k, v in payload.items() if k != "result_sha256"})


# ---------------------------------------------------------------------------
# Main Entrypoint: Same-Tick OpportunityScoreV2 Peer Ranker
# ---------------------------------------------------------------------------


@exact
def score_opportunities_v2(
    candidates: Sequence[OpportunityCandidateV2],
    *,
    tick_ms: int,
    policy: OpportunityScoringPolicyV2 = OpportunityScoringPolicyV2(),
    active_exposures: Sequence[ActiveExposureV2] = (),
    cluster_map: Mapping[str, str] | None = None,
) -> OpportunityScoringBatchV2:
    """Evaluate hard gates and common-intersection (``A_common``) soft peer ranking.

    Strictly deterministic and permutation-invariant with respect to candidate
    input order. Never silently imputes missing features as ``0``. Never alters
    Fixed-R risk sizing or strategy eligibility.
    """
    require_exact_int(tick_ms, "tick_ms", minimum=1)
    require_contract(isinstance(policy, OpportunityScoringPolicyV2), "INVALID_SCORING_POLICY")
    seen_ids: set[str] = set()
    validated_candidates: list[OpportunityCandidateV2] = []
    for cand in candidates:
        require_contract(isinstance(cand, OpportunityCandidateV2), "INVALID_OPPORTUNITY_CANDIDATE")
        require_contract(cand.candidate_id not in seen_ids, "DUPLICATE_CANDIDATE_ID", cand.candidate_id)
        seen_ids.add(cand.candidate_id)
        validated_candidates.append(cand)
    for exp in active_exposures:
        require_contract(isinstance(exp, ActiveExposureV2), "INVALID_ACTIVE_EXPOSURE")

    enabled_subscores = ALL_SUBSCORE_ORDER if policy.include_flow_var else CORE_SUBSCORE_ORDER

    # Pass 1: Evaluate hard gates, raw sub-scores, exact UTC 8h settlements, and missing features.
    staged: list[dict[str, Any]] = []
    for cand in validated_candidates:
        regime = cand.regime_snapshot
        assert isinstance(regime, RegimeSnapshotV3View)

        hard_failures: list[str] = []
        telemetry_reasons: list[str] = []
        missing_features: list[str] = []

        # 1. Regime V3 warmup, shock, admitting state, eligibility, and direction gates.
        if not regime.warmup_ok:
            hard_failures.append(REASON_REGIME_WARMUP_NOT_OK)
        if regime.shock_active or regime.state == "SHOCK_DISLOCATION":
            hard_failures.append(REASON_REGIME_SHOCK_ACTIVE)
        if regime.state not in REGIME_V3_ADMITTING_STATES:
            hard_failures.append(REASON_REGIME_STATE_NOT_ADMITTING)
        if cand.strategy_id not in regime.eligible_strategy_ids:
            hard_failures.append(REASON_STRATEGY_NOT_ELIGIBLE_FOR_REGIME)
        if regime.state in REGIME_V3_DIRECTIONAL_TREND_STATES and not _direction_matches_regime(
            cand.direction, regime.direction
        ):
            hard_failures.append(REASON_REGIME_DIRECTION_MISMATCH)

        # Track B provisional liquidity heuristic is strictly telemetry-only (never vetoes).
        if regime.liquidity_heuristic_ok is False:
            telemetry_reasons.append(REASON_PROVISIONAL_TOP5_DEPTH_TELEMETRY_ONLY)

        # 2. Source freshness & candidate expiry.
        age_ms = tick_ms - cand.source_published_ms
        if age_ms < 0 or age_ms > policy.max_source_age_ms:
            hard_failures.append(REASON_SOURCE_STALE)
        if cand.expiry_ms is not None and tick_ms >= cand.expiry_ms:
            hard_failures.append(REASON_CANDIDATE_EXPIRED)

        # 3. Spread ceiling (explicit L2 spread cap when quote spread is supplied).
        if cand.spread_bps is not None and cand.spread_bps > policy.max_spread_bps:
            hard_failures.append(REASON_SPREAD_EXCEEDS_LIMIT)

        # 4. Exact UTC 8h funding settlement count over planned holding interval.
        if cand.planned_entry_ms is not None:
            settlement_count = count_utc_8h_funding_settlements(
                cand.planned_entry_ms,
                cand.planned_entry_ms + cand.planned_hold_ms,
            )
            settlement_method = "EXACT_UTC_8H_BOUNDARIES"
        else:
            settlement_count = count_utc_8h_funding_settlements(
                tick_ms,
                tick_ms + cand.planned_hold_ms,
            )
            settlement_method = "EXACT_UTC_8H_BOUNDARIES"

        # 5. Price geometry validity & conservative R:R / disjoint carry computation.
        sign = Decimal(1) if cand.direction == "LONG" else Decimal(-1)
        geometry_valid = (
            cand.entry_price > ZERO
            and cand.stop_price > ZERO
            and cand.target_price > ZERO
            and sign * (cand.entry_price - cand.stop_price) > ZERO
            and sign * (cand.target_price - cand.entry_price) > ZERO
        )
        rr_fee_slip_only: Decimal | None = None
        rr_net_conservative: Decimal | None = None
        u_rr: Decimal | None = None
        adverse_reserve: Decimal | None = None
        favorable_carry_bps: Decimal | None = None
        u_carry: Decimal | None = None
        u_geom: Decimal | None = None

        if not geometry_valid:
            hard_failures.append(REASON_INVALID_GEOMETRY_LEVELS)
        else:
            (
                rr_fee_slip_only,
                rr_net_conservative,
                u_rr,
                adverse_reserve,
                favorable_carry_bps,
                u_carry,
            ) = compute_rr_and_carry(
                entry_price=cand.entry_price,
                stop_price=cand.stop_price,
                target_price=cand.target_price,
                direction=cand.direction,
                settlement_count=settlement_count,
                funding_rate_8h=cand.funding_rate_8h,
                policy=policy,
            )
            if rr_net_conservative is not None:
                if rr_net_conservative < policy.min_net_rr:
                    hard_failures.append(REASON_NET_RR_BELOW_MINIMUM)
            else:
                missing_features.append("funding_rate_8h")
                telemetry_reasons.append(REASON_MISSING_FUNDING_NO_ZERO_IMPUTATION)
                if rr_fee_slip_only < policy.min_net_rr:
                    hard_failures.append(REASON_NET_RR_BELOW_MINIMUM)

            if cand.atr_4h is not None:
                u_geom = compute_u_geom(
                    entry_price=cand.entry_price,
                    stop_price=cand.stop_price,
                    target_price=cand.target_price,
                    direction=cand.direction,
                    atr_4h=cand.atr_4h,
                    policy=policy,
                )
            else:
                missing_features.append("atr_4h")
                telemetry_reasons.append(REASON_MISSING_ATR_4H_NO_ZERO_IMPUTATION)

        # 6. Volatility-adjusted relative strength raw value (cross-sectional norm in Pass 2).
        vol_adj_rs_raw, rs_missing = compute_vol_adjusted_rs_raw(cand)
        if vol_adj_rs_raw is None:
            missing_features.extend(rs_missing)
            telemetry_reasons.append(REASON_MISSING_VOL_ADJ_RS_NO_ZERO_IMPUTATION)

        # 7. flow_var: omitted by default unless >= 336 finalized 5m bars supplied.
        u_flow_var: Decimal | None = None
        if not policy.include_flow_var:
            telemetry_reasons.append(REASON_FLOW_VAR_OMITTED_BY_DEFAULT)
        elif cand.finalized_5m_bar_count < FLOW_VAR_MIN_FINALIZED_5M_BARS:
            missing_features.append("flow_var_5m_336bars")
            telemetry_reasons.append(REASON_FLOW_VAR_OMITTED_LT_336_5M_BARS)
        elif cand.flow_var_z is None:
            missing_features.append("flow_var_z")
            telemetry_reasons.append(REASON_FLOW_VAR_MISSING_VALUE)
        else:
            clamped_z = _clip(cand.flow_var_z, -_FIVE, _FIVE)
            u_flow_var = _clip((_FIVE - clamped_z) / _TEN, ZERO, ONE)

        u_regime: Decimal | None = regime.selected_membership_score if regime.warmup_ok else None
        gamma_crowd = compute_gamma_crowd(
            symbol=cand.symbol,
            direction=cand.direction,
            candidate_cluster=cand.cluster,
            active_exposures=active_exposures,
            cluster_map=cluster_map,
            policy=policy,
        )

        admitted = not hard_failures
        staged.append(
            {
                "candidate": cand,
                "regime": regime,
                "admitted": admitted,
                "hard_gate_reasons": (REASON_ADMITTED,) if admitted else tuple(dict.fromkeys(hard_failures)),
                "telemetry_reasons": tuple(dict.fromkeys(telemetry_reasons)),
                "missing_features": tuple(dict.fromkeys(missing_features)),
                "settlement_count": settlement_count,
                "settlement_method": settlement_method,
                "rr_fee_slip_only": rr_fee_slip_only,
                "rr_net_conservative": rr_net_conservative,
                "adverse_reserve": adverse_reserve,
                "favorable_carry_bps": favorable_carry_bps,
                "vol_adj_rs_raw": vol_adj_rs_raw,
                "gamma_crowd": gamma_crowd,
                "sub_scores": {
                    "u_regime": u_regime,
                    "u_rr": u_rr,
                    "u_geom": u_geom,
                    "u_rs": None,  # Populated in Pass 2 for admitted peers with vol_adj_rs_raw
                    "u_carry": u_carry,
                    "u_flow_var": u_flow_var,
                },
            }
        )

    # Pass 2: Cross-sectional vol_adjusted_rs normalization across admitted peers.
    admitted_rows = [row for row in staged if row["admitted"]]
    rs_inputs = {
        row["candidate"].candidate_id: row["vol_adj_rs_raw"]
        for row in admitted_rows
        if row["vol_adj_rs_raw"] is not None
    }
    rs_scores, rs_mode = _normalize_cross_sectional_rs(
        rs_inputs,
        single_peer_scale=policy.single_peer_rs_scale,
    )
    for row in admitted_rows:
        cid = row["candidate"].candidate_id
        if cid in rs_scores:
            row["sub_scores"]["u_rs"] = rs_scores[cid]
            row["rs_normalization_mode"] = rs_mode
        else:
            row["rs_normalization_mode"] = None
    for row in staged:
        if not row["admitted"]:
            row["rs_normalization_mode"] = None

    # Pass 3: Common-intersection same-tick peer feature set A_common (zero silent zero-imputation).
    if admitted_rows:
        a_common = tuple(
            feature
            for feature in enabled_subscores
            if policy.weights[feature] > ZERO
            and all(row["sub_scores"][feature] is not None for row in admitted_rows)
        )
        excluded_from_a_common = tuple(
            feature
            for feature in enabled_subscores
            if policy.weights[feature] > ZERO and feature not in a_common
        )
    else:
        a_common = ()
        excluded_from_a_common = ()

    total_common_weight = sum((policy.weights[f] for f in a_common), ZERO)
    if a_common and total_common_weight > ZERO:
        effective_weights = MappingProxyType(
            {feature: policy.weights[feature] / total_common_weight for feature in a_common}
        )
    else:
        effective_weights = MappingProxyType({})

    # Pass 4: Compute composite scores over A_common and deterministic ranks.
    rankable_rows: list[dict[str, Any]] = []
    for row in admitted_rows:
        if effective_weights:
            base_score = _clip(
                sum(
                    (effective_weights[f] * row["sub_scores"][f] for f in a_common),
                    ZERO,
                ),
                ZERO,
                ONE,
            )
            composite = _clip(base_score - row["gamma_crowd"], ZERO, ONE)
            row["base_score"] = base_score
            row["composite_score"] = composite
            row["rank_status"] = (
                "RANKED_FULL_FEATURE_SET"
                if not excluded_from_a_common
                else "RANKED_A_COMMON_INTERSECTION"
            )
            rankable_rows.append(row)
        else:
            row["base_score"] = None
            row["composite_score"] = None
            row["rank_status"] = "UNRANKABLE_EMPTY_A_COMMON"
            row["telemetry_reasons"] = tuple(
                dict.fromkeys((*row["telemetry_reasons"], REASON_EMPTY_COMMON_FEATURE_INTERSECTION))
            )

    # Permutation-invariant deterministic rank ordering.
    rankable_rows.sort(
        key=lambda row: (
            -row["composite_score"],
            -(row["rr_net_conservative"] if row["rr_net_conservative"] is not None else Decimal("-999999")),
            row["candidate"].symbol,
            row["candidate"].strategy_id,
            row["candidate"].candidate_id,
        )
    )
    rank_by_id = {row["candidate"].candidate_id: idx for idx, row in enumerate(rankable_rows, start=1)}

    unrankable_admitted = [row for row in admitted_rows if row["candidate"].candidate_id not in rank_by_id]
    unrankable_admitted.sort(
        key=lambda row: (
            row["candidate"].symbol,
            row["candidate"].strategy_id,
            row["candidate"].candidate_id,
        )
    )
    rejected_rows = [row for row in staged if not row["admitted"]]
    rejected_rows.sort(
        key=lambda row: (
            row["candidate"].symbol,
            row["candidate"].strategy_id,
            row["candidate"].candidate_id,
        )
    )

    ordered_rows = [*rankable_rows, *unrankable_admitted, *rejected_rows]
    final_results: list[OpportunityScoreResultV2] = []
    for row in ordered_rows:
        cand = row["candidate"]
        regime = row["regime"]
        admitted = row["admitted"]
        rank = rank_by_id.get(cand.candidate_id) if admitted else None
        base_score = row.get("base_score") if admitted else None
        composite_score = row.get("composite_score") if admitted else None
        rank_status = row.get("rank_status", "REJECTED_HARD_GATE") if admitted else "REJECTED_HARD_GATE"
        sub_scores_proxy = MappingProxyType(dict(row["sub_scores"]))
        row_a_common = a_common if admitted else ()
        row_excluded = excluded_from_a_common if admitted else ()
        row_weights = effective_weights if admitted else MappingProxyType({})

        digest_payload = {
            "schema_version": OPPORTUNITY_SCORE_V2_SCHEMA,
            "candidate_id": cand.candidate_id,
            "symbol": cand.symbol,
            "strategy_id": cand.strategy_id,
            "direction": cand.direction,
            "horizon_lane": cand.horizon_lane.value,
            "tick_ms": tick_ms,
            "regime_state": regime.state,
            "regime_state_code": regime.state_code,
            "admitted": admitted,
            "hard_gate_reasons": list(row["hard_gate_reasons"]),
            "telemetry_reasons": list(row["telemetry_reasons"]),
            "missing_features": list(row["missing_features"]),
            "a_common": list(row_a_common),
            "excluded_from_a_common": list(row_excluded),
            "effective_weights": dict(row_weights),
            "sub_scores": dict(sub_scores_proxy),
            "vol_adjusted_rs_raw": row["vol_adj_rs_raw"],
            "rs_normalization_mode": row["rs_normalization_mode"],
            "rr_net_fee_slip_only": row["rr_fee_slip_only"],
            "rr_net_conservative": row["rr_net_conservative"],
            "funding_settlement_count": row["settlement_count"],
            "funding_settlement_method": row["settlement_method"],
            "adverse_funding_reserve_per_unit": row["adverse_reserve"],
            "favorable_carry_bps": row["favorable_carry_bps"],
            "gamma_crowd": row["gamma_crowd"],
            "base_score": base_score,
            "composite_score": composite_score,
            "rank": rank,
            "rank_status": rank_status,
        }
        final_results.append(
            OpportunityScoreResultV2(
                candidate_id=cand.candidate_id,
                symbol=cand.symbol,
                strategy_id=cand.strategy_id,
                direction=cand.direction,
                horizon_lane=cand.horizon_lane,
                tick_ms=tick_ms,
                regime_state=regime.state,
                regime_state_code=regime.state_code,
                admitted=admitted,
                hard_gate_reasons=row["hard_gate_reasons"],
                telemetry_reasons=row["telemetry_reasons"],
                missing_features=row["missing_features"],
                a_common=row_a_common,
                excluded_from_a_common=row_excluded,
                effective_weights=row_weights,
                sub_scores=sub_scores_proxy,
                vol_adjusted_rs_raw=row["vol_adj_rs_raw"],
                rs_normalization_mode=row["rs_normalization_mode"],
                rr_net_fee_slip_only=row["rr_fee_slip_only"],
                rr_net_conservative=row["rr_net_conservative"],
                funding_settlement_count=row["settlement_count"],
                funding_settlement_method=row["settlement_method"],
                adverse_funding_reserve_per_unit=row["adverse_reserve"],
                favorable_carry_bps=row["favorable_carry_bps"],
                gamma_crowd=row["gamma_crowd"],
                base_score=base_score,
                composite_score=composite_score,
                rank=rank,
                rank_status=rank_status,
                result_sha256=_compute_result_digest(digest_payload),
            )
        )

    results_tuple = tuple(final_results)
    batch_sha256 = canonical_sha256(
        {
            "schema_version": OPPORTUNITY_SCORE_BATCH_V2_SCHEMA,
            "tick_ms": tick_ms,
            "a_common": list(a_common),
            "excluded_from_a_common": list(excluded_from_a_common),
            "effective_weights": dict(effective_weights),
            "result_digests": [item.result_sha256 for item in results_tuple],
        }
    )
    return OpportunityScoringBatchV2(
        tick_ms=tick_ms,
        a_common=a_common,
        excluded_from_a_common=excluded_from_a_common,
        effective_weights=effective_weights,
        results=results_tuple,
        batch_sha256=batch_sha256,
    )


__all__ = [
    "ALL_SUBSCORE_ORDER",
    "CARRY_DISJOINT_SEMANTIC",
    "COMPRESSION_SEMANTICS_V3",
    "CORE_SUBSCORE_ORDER",
    "CROWDING_PENALTY_SEMANTIC",
    "DEFAULT_CLUSTER",
    "DEFAULT_SUBSCORE_WEIGHTS",
    "FLOW_VAR_MIN_FINALIZED_5M_BARS",
    "FUNDING_SETTLEMENT_INTERVAL_HOURS",
    "FUNDING_SETTLEMENT_INTERVAL_MS",
    "MEMBERSHIP_SCORES_SEMANTIC",
    "OPPORTUNITY_SCORE_BATCH_V2_SCHEMA",
    "OPPORTUNITY_SCORE_V2_SCHEMA",
    "REASON_ADMITTED",
    "REASON_CANDIDATE_EXPIRED",
    "REASON_EMPTY_COMMON_FEATURE_INTERSECTION",
    "REASON_FLOW_VAR_MISSING_VALUE",
    "REASON_FLOW_VAR_OMITTED_BY_DEFAULT",
    "REASON_FLOW_VAR_OMITTED_LT_336_5M_BARS",
    "REASON_INVALID_GEOMETRY_LEVELS",
    "REASON_MISSING_ATR_4H_NO_ZERO_IMPUTATION",
    "REASON_MISSING_FUNDING_NO_ZERO_IMPUTATION",
    "REASON_MISSING_VOL_ADJ_RS_NO_ZERO_IMPUTATION",
    "REASON_NET_RR_BELOW_MINIMUM",
    "REASON_PROVISIONAL_TOP5_DEPTH_TELEMETRY_ONLY",
    "REASON_REGIME_DIRECTION_MISMATCH",
    "REASON_REGIME_SHOCK_ACTIVE",
    "REASON_REGIME_STATE_NOT_ADMITTING",
    "REASON_REGIME_WARMUP_NOT_OK",
    "REASON_SOURCE_STALE",
    "REASON_SPREAD_EXCEEDS_LIMIT",
    "REASON_STRATEGY_NOT_ELIGIBLE_FOR_REGIME",
    "REGIME_V3_ADMITTING_STATES",
    "REGIME_V3_DIRECTIONAL_TREND_STATES",
    "REGIME_V3_EXPECTED_SCHEMA",
    "REGIME_V3_FAIL_CLOSED_ZERO_SCORE_STATES",
    "REGIME_V3_NON_ADMITTING_STATES",
    "REGIME_V3_PRIMARY_STATES",
    "REGIME_V3_STATE_CODES",
    "RS_METRIC_NAME",
    "SCORING_AUTHORITY_ROLE",
    "ActiveExposureV2",
    "OpportunityCandidateV2",
    "OpportunityScoreResultV2",
    "OpportunityScoringBatchV2",
    "OpportunityScoringPolicyV2",
    "RegimeSnapshotV3Protocol",
    "RegimeSnapshotV3View",
    "compute_gamma_crowd",
    "compute_rr_and_carry",
    "compute_u_geom",
    "compute_vol_adjusted_rs_raw",
    "conservative_funding_settlement_ceiling",
    "count_utc_8h_funding_settlements",
    "list_utc_8h_funding_settlements",
    "score_opportunities_v2",
    "validate_regime_snapshot_v3",
]
