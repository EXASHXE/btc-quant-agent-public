"""Pure-stdlib Adaptive Router V3-Core passive shadow engine.

Implements the frozen ``RegimeSnapshotV3`` typed contract (M-03), single-pass
``WARMUP_V3 = 64`` causal indicators, fail-closed ``M-02`` live-cache warmup
guard (``INSUFFICIENT_1D_WARMUP_LT_64``), 6 mutually exclusive regime states
A-F plus ``INSUFFICIENT_WARMUP`` / ``UNKNOWN``, and a pure side-by-side
``compare_v2_v3`` shadow comparison helper.

Scientific invariants enforced (V3-Core):
- Strictly stateless/deterministic per bar: zero dual-threshold retention
  hysteresis (``V3-Full`` hysteretic retention is deferred to v1.5).
- Mutually exclusive State B vs State E (``DRIFTING_RANGE``): State B requires
  confirmed 1D macro trend with strictly neutral 4H range (``dir_4h == NEUTRAL``),
  so under non-shocked, non-compressed conditions (when Rule 1 ``F`` and Rule 2
  Compression ``D`` do not apply) any directional drifting range deterministically
  maps to State E (precedence: ``F`` > ``D`` > ``A/B/C`` > ``E``).
- Explicit 1D and 4H shock entry and bounded 3-bar finite-window cooldown
  semantics (``b=61..63``, zero unbounded/undefined hysteresis);
  ``allow_high_vol_swing`` is permanently absent.
- Unified 4H compression threshold ``vol_ratio_4h < Decimal("0.65")``, clearly
  distinguished from V2 ``Volatility.LOW < Decimal("0.70")``.
- Top-5 book depth check ``max($1,000, 2 * ref_notional)`` is strictly
  ``PROVISIONAL_UNVERIFIED_HEURISTIC`` telemetry only and never acts as a hard
  production veto.
- ``membership_scores`` are deterministic algebraic scores in ``[0, 1]`` and
  are explicitly non-probabilistic (NOT calibrated posterior probabilities).

Strictly pure Python stdlib + internal ``quant_core`` dependencies: zero
third-party imports, zero network/filesystem/clock I/O, exact ``Decimal``
arithmetic under ``@exact`` (prec=40, ROUND_HALF_EVEN).
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from quant_core.market_context.contracts import ONE, ZERO, exact
from quant_core.market_context.primitives import atr14_series, ema
from quant_core.normalize import FRESH_MS
from quant_core.strategy_contracts import (
    FRAME_WIDTH_MS,
    StrategyContractError,
    StrategyEvaluationInput,
    _normalize_for_json,
)

from .factor_registry import _FactorBar, _finalized_window
from .regime_router import (
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
)
from .regime_router_v2 import (
    MAX_BOOK_IMBALANCE,
    MAX_SPREAD_BPS,
    MIN_DEPTH_SIDE_NOTIONAL,
    SWING_MEDIUM_TREND_V1,
    SWING_SHORT_TREND_V1,
    Direction,
    Liquidity,
    RegimeRouterV2,
    RegimeRouteV2,
    Structure,
    Volatility,
)

SCHEMA_VERSION = "QUANT_REGIME_ROUTER_V3_CORE"
COMPARISON_SCHEMA_VERSION = "QUANT_ROUTER_COMPARISON_V2_V3"

WARMUP_V3 = 64
HIST_LEN = 9
_STEP_START = WARMUP_V3 - HIST_LEN  # 55 (steps b = 55..63 inclusive)
CONFIRM_IN = 2
SHOCK_FINITE_WINDOW_BARS = 3  # Bounded stateless shock evaluation window (b=61, b=62, b=63)
SHOCK_COOLDOWN_CALM_BARS_1D = 2  # Post-shock slots (b=62, b=63) within the finite 3-bar 1D window
SHOCK_COOLDOWN_CALM_BARS_4H = 2  # Post-shock slots (b=62, b=63) within the finite 3-bar 4H window

# V3-Core single-threshold parameters (zero retention hysteresis knobs).
THETA_ER_IN = Decimal("0.55")
THETA_S_IN = Decimal("0.10")
THETA_D_IN = Decimal("0.50")

# Unified V3-Core compression semantics (distinct from V2 Volatility.LOW < 0.70).
COMPRESSION_VOL_RATIO_MAX = Decimal("0.65")
V2_VOLATILITY_LOW_MAX = Decimal("0.70")
COMPRESSION_SEMANTICS = "V3_CORE_UNIFIED_COMPRESSION_LT_0_65_DISTINCT_FROM_V2_LOW_0_70"

HIGH_VOL_RATIO_CONFIRM = Decimal("1.50")
HIGH_VOL_RATIO_IMMEDIATE = Decimal("2.00")

SHOCK_RANGE_MULT = Decimal("3.0")
SHOCK_GAP_MULT = Decimal("2.5")
COOLDOWN_RANGE_MULT = Decimal("2.2")
COOLDOWN_GAP_MULT = Decimal("1.8")

# Provisional top-5 depth heuristic (telemetry only; NEVER a hard production veto).
PROVISIONAL_TOP5_DEPTH_FLOOR_USDT = Decimal("1000")
PROVISIONAL_TOP5_DEPTH_REF_MULT = Decimal("2")
DEFAULT_REF_NOTIONAL_USDT = Decimal("500")
PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL = "PROVISIONAL_UNVERIFIED_HEURISTIC"

MEMBERSHIP_SCORES_SEMANTIC = (
    "NON_PROBABILISTIC_DETERMINISTIC_MEMBERSHIP_NOT_CALIBRATED_POSTERIOR"
)

# Canonical machine-readable reason codes.
REASON_INSUFFICIENT_1D_WARMUP_LT_64 = "INSUFFICIENT_1D_WARMUP_LT_64"
REASON_INSUFFICIENT_4H_WARMUP_LT_64 = "INSUFFICIENT_4H_WARMUP_LT_64"
REASON_PROVISIONAL_DEPTH_HEURISTIC = "PROVISIONAL_UNVERIFIED_HEURISTIC"
REASON_PROVISIONAL_TOP5_DEPTH_BELOW_THRESHOLD = "PROVISIONAL_TOP5_DEPTH_BELOW_THRESHOLD"
REASON_BYPASSED_NO_HISTORICAL_L2 = "BYPASSED_NO_HISTORICAL_L2"
REASON_V3_COMPRESSION_COIL = "V3_CORE_COMPRESSION_LT_0_65"
REASON_V3_COMPRESSION_RELEASE = "V3_CORE_COMPRESSION_RELEASE_BAR_LT_0_65"
REASON_SHOCK_1D_ACTIVE = "SHOCK_1D_ACTIVE"
REASON_SHOCK_1D_COOLDOWN = "SHOCK_1D_COOLDOWN"
REASON_SHOCK_1D_COOLDOWN_AFTERSHOCK = "SHOCK_1D_COOLDOWN_AFTERSHOCK"
REASON_SHOCK_4H_ACTIVE = "SHOCK_4H_ACTIVE"
REASON_SHOCK_4H_COOLDOWN = "SHOCK_4H_COOLDOWN"
REASON_SHOCK_4H_COOLDOWN_AFTERSHOCK = "SHOCK_4H_COOLDOWN_AFTERSHOCK"
REASON_HIGH_VOL_EXCLUSION = "HIGH_VOL_EXCLUSION"
REASON_DRIFTING_RANGE = "DRIFTING_RANGE"
REASON_OPPOSING_TREND = "OPPOSING_TREND"
REASON_LOCAL_BREAKOUT_IN_MACRO_RANGE = "LOCAL_BREAKOUT_IN_MACRO_RANGE"
REASON_UNCONFIRMED_TRANSITION = "UNCONFIRMED_TRANSITION"

_DIRECTIONAL = frozenset({Direction.UP, Direction.DOWN})
_HALF = Decimal("0.5")
_QUARTER = Decimal("0.25")
_FIFTH = Decimal("0.20")
_D_032 = Decimal("0.32")
_D_040 = Decimal("0.40")
_D_045 = Decimal("0.45")
_D_050 = Decimal("0.50")
_D_055 = Decimal("0.55")
_D_072 = Decimal("0.72")


class RegimeStateV3(StrEnum):
    """Mutually exclusive V3-Core regime states A-F plus fail-closed sentinels."""

    ALIGNED_TREND = "ALIGNED_TREND"
    TREND_PULLBACK_CONTINUATION = "TREND_PULLBACK_CONTINUATION"
    PURE_RANGE = "PURE_RANGE"
    VOLATILITY_COMPRESSION_SQUEEZE = "VOLATILITY_COMPRESSION_SQUEEZE"
    TRANSITION_OR_DRIFTING_RANGE = "TRANSITION_OR_DRIFTING_RANGE"
    SHOCK_DISLOCATION = "SHOCK_DISLOCATION"
    INSUFFICIENT_WARMUP = "INSUFFICIENT_WARMUP"
    UNKNOWN = "UNKNOWN"


PRIMARY_STATES_V3: tuple[RegimeStateV3, ...] = (
    RegimeStateV3.ALIGNED_TREND,
    RegimeStateV3.TREND_PULLBACK_CONTINUATION,
    RegimeStateV3.PURE_RANGE,
    RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE,
    RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE,
    RegimeStateV3.SHOCK_DISLOCATION,
)

STATE_CODES_V3: Mapping[RegimeStateV3, str] = MappingProxyType(
    {
        RegimeStateV3.ALIGNED_TREND: "A",
        RegimeStateV3.TREND_PULLBACK_CONTINUATION: "B",
        RegimeStateV3.PURE_RANGE: "C",
        RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE: "D",
        RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE: "E",
        RegimeStateV3.SHOCK_DISLOCATION: "F",
        RegimeStateV3.INSUFFICIENT_WARMUP: "INSUFFICIENT_WARMUP",
        RegimeStateV3.UNKNOWN: "UNKNOWN",
    }
)


class VolStateV3(StrEnum):
    """V3-Core 4H volatility classification (unified <0.65 compression)."""

    LOW_COMP = "LOW_COMP"
    RELEASE = "RELEASE"
    NORMAL = "NORMAL"
    HIGH = "HIGH"
    UNKNOWN = "UNKNOWN"


class LiquidityModeV3(StrEnum):
    """Explicit L2 evaluation mode for live vs Stage 2A historical replay."""

    LIVE_L2_STRICT = "LIVE_L2_STRICT"
    STAGE2A_HISTORICAL_NO_L2 = "STAGE2A_HISTORICAL_NO_L2"


# Passive shadow compatibility matrix (B2_TREND_SETUP_V1 is strictly EXEMPT_FROZEN_CONTROL).
SHADOW_ADMISSION_MATRIX_V3: Mapping[RegimeStateV3, tuple[str, ...]] = MappingProxyType(
    {
        RegimeStateV3.ALIGNED_TREND: (
            TREND_PULLBACK_SHADOW_V1,
            SWING_SHORT_TREND_V1,
            SWING_MEDIUM_TREND_V1,
        ),
        RegimeStateV3.TREND_PULLBACK_CONTINUATION: (
            TREND_PULLBACK_SHADOW_V1,
            SWING_SHORT_TREND_V1,
            SWING_MEDIUM_TREND_V1,
        ),
        RegimeStateV3.PURE_RANGE: (SWEEP_RECLAIM_SHADOW_V1,),
        RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE: (SQUEEZE_OI_SHADOW_V1,),
        RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE: (),
        RegimeStateV3.SHOCK_DISLOCATION: (),
        RegimeStateV3.INSUFFICIENT_WARMUP: (),
        RegimeStateV3.UNKNOWN: (),
    }
)

_ZERO_MEMBERSHIP_SCORES: Mapping[str, Decimal] = MappingProxyType(
    {state.value: ZERO for state in PRIMARY_STATES_V3}
)


_VALID_LIQUIDITY_STATUSES: frozenset[str] = frozenset(
    {
        Liquidity.NORMAL.value,
        Liquidity.STRESS.value,
        Liquidity.UNKNOWN.value,
        REASON_BYPASSED_NO_HISTORICAL_L2,
    }
)
_ADMITTED_NORMAL_VOL_STATES: frozenset[RegimeStateV3] = frozenset(
    {
        RegimeStateV3.ALIGNED_TREND,
        RegimeStateV3.TREND_PULLBACK_CONTINUATION,
        RegimeStateV3.PURE_RANGE,
    }
)
_FAIL_CLOSED_ZERO_SCORE_STATES: frozenset[RegimeStateV3] = frozenset(
    {
        RegimeStateV3.SHOCK_DISLOCATION,
        RegimeStateV3.INSUFFICIENT_WARMUP,
        RegimeStateV3.UNKNOWN,
    }
)


def _require_finite_decimal(value: object, field_name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise StrategyContractError("INVALID_DECIMAL", field_name)
    return value


def _clip(value: Decimal, lower: Decimal, upper: Decimal) -> Decimal:
    if value < lower:
        return lower
    if value > upper:
        return upper
    return value


@dataclass(frozen=True, slots=True)
class RegimeSnapshotV3:
    """Frozen shared typed contract for Adaptive Router V3-Core (M-03).

    ``membership_scores`` are deterministic algebraic scores in ``[0, 1]`` for
    diagnostic and peer-ranking telemetry ONLY. They are explicitly
    non-probabilistic and MUST NOT be treated as calibrated posterior
    probabilities.
    """

    state: RegimeStateV3
    reason_codes: tuple[str, ...]
    warmup_ok: bool
    er_1d: Decimal | None
    er_4h: Decimal | None
    vol_ratio_4h: Decimal | None
    shock_active: bool
    liquidity_heuristic_ok: bool | None
    membership_scores: Mapping[str, Decimal]
    cycle_ms: int = 0
    symbol: str = ""
    schema_version: str = SCHEMA_VERSION
    state_code: str = ""
    direction: Direction = Direction.UNKNOWN
    direction_1d: Direction = Direction.UNKNOWN
    direction_4h: Direction = Direction.UNKNOWN
    structure_1d: Structure = Structure.UNKNOWN
    structure_4h: Structure = Structure.UNKNOWN
    vol_state_4h: VolStateV3 = VolStateV3.UNKNOWN
    compression_active: bool = False
    comp_release_bar: bool = False
    shock_1d_active: bool = False
    shock_4h_active: bool = False
    liquidity_mode: LiquidityModeV3 = LiquidityModeV3.LIVE_L2_STRICT
    liquidity_status: str = "UNKNOWN"
    liquidity_heuristic_label: str = PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL
    observed_cost_scientific_qualification: bool = False
    eligible_strategy_ids: tuple[str, ...] = ()
    selected_membership_score: Decimal = ZERO
    membership_scores_semantic: str = MEMBERSHIP_SCORES_SEMANTIC
    compression_semantics: str = COMPRESSION_SEMANTICS

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise StrategyContractError("INVALID_SCHEMA_VERSION", repr(self.schema_version))
        if not isinstance(self.state, RegimeStateV3):
            raise StrategyContractError("INVALID_REGIME_STATE_V3", repr(self.state))
        expected_code = STATE_CODES_V3[self.state]
        if not self.state_code:
            object.__setattr__(self, "state_code", expected_code)
        elif self.state_code != expected_code:
            raise StrategyContractError("INVALID_STATE_CODE_V3", repr(self.state_code))
        if type(self.reason_codes) is not tuple or not all(
            type(code) is str and bool(code) for code in self.reason_codes
        ):
            raise StrategyContractError("INVALID_REASON_CODES")
        for flag_name in (
            "warmup_ok",
            "shock_active",
            "compression_active",
            "comp_release_bar",
            "shock_1d_active",
            "shock_4h_active",
            "observed_cost_scientific_qualification",
        ):
            if type(getattr(self, flag_name)) is not bool:
                raise StrategyContractError("INVALID_BOOLEAN", flag_name)
        if self.liquidity_heuristic_ok is not None and type(self.liquidity_heuristic_ok) is not bool:
            raise StrategyContractError("INVALID_BOOLEAN", "liquidity_heuristic_ok")
        for metric_name in ("er_1d", "er_4h", "vol_ratio_4h"):
            val = getattr(self, metric_name)
            if val is not None:
                _require_finite_decimal(val, metric_name)
        if type(self.cycle_ms) is not int or self.cycle_ms < 0:
            raise StrategyContractError("INVALID_CYCLE_MS", repr(self.cycle_ms))
        if type(self.symbol) is not str:
            raise StrategyContractError("INVALID_SYMBOL", repr(self.symbol))
        if not isinstance(self.direction, Direction):
            raise StrategyContractError("INVALID_DIRECTION", repr(self.direction))
        if not isinstance(self.direction_1d, Direction):
            raise StrategyContractError("INVALID_DIRECTION_1D", repr(self.direction_1d))
        if not isinstance(self.direction_4h, Direction):
            raise StrategyContractError("INVALID_DIRECTION_4H", repr(self.direction_4h))
        if not isinstance(self.structure_1d, Structure):
            raise StrategyContractError("INVALID_STRUCTURE_1D", repr(self.structure_1d))
        if not isinstance(self.structure_4h, Structure):
            raise StrategyContractError("INVALID_STRUCTURE_4H", repr(self.structure_4h))
        if not isinstance(self.vol_state_4h, VolStateV3):
            raise StrategyContractError("INVALID_VOL_STATE_4H", repr(self.vol_state_4h))
        if not isinstance(self.liquidity_mode, LiquidityModeV3):
            raise StrategyContractError("INVALID_LIQUIDITY_MODE", repr(self.liquidity_mode))
        if type(self.liquidity_status) is not str or self.liquidity_status not in _VALID_LIQUIDITY_STATUSES:
            raise StrategyContractError("INVALID_LIQUIDITY_STATUS", repr(self.liquidity_status))
        if self.liquidity_heuristic_label != PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL:
            raise StrategyContractError(
                "INVALID_LIQUIDITY_HEURISTIC_LABEL", repr(self.liquidity_heuristic_label)
            )
        if self.membership_scores_semantic != MEMBERSHIP_SCORES_SEMANTIC:
            raise StrategyContractError(
                "INVALID_MEMBERSHIP_SCORES_SEMANTIC", repr(self.membership_scores_semantic)
            )
        if self.compression_semantics != COMPRESSION_SEMANTICS:
            raise StrategyContractError(
                "INVALID_COMPRESSION_SEMANTICS", repr(self.compression_semantics)
            )
        if type(self.eligible_strategy_ids) is not tuple or not all(
            type(sid) is str and bool(sid) for sid in self.eligible_strategy_ids
        ):
            raise StrategyContractError("INVALID_ELIGIBLE_STRATEGY_IDS")
        if not isinstance(self.membership_scores, Mapping):
            raise StrategyContractError("INVALID_MEMBERSHIP_SCORES")
        expected_keys = tuple(state.value for state in PRIMARY_STATES_V3)
        frozen_scores: dict[str, Decimal] = {}
        for key in expected_keys:
            if key not in self.membership_scores:
                raise StrategyContractError("MISSING_MEMBERSHIP_SCORE", key)
            score = _require_finite_decimal(self.membership_scores[key], f"membership_scores[{key}]")
            if not (ZERO <= score <= ONE):
                raise StrategyContractError("MEMBERSHIP_SCORE_OUT_OF_RANGE", key)
            frozen_scores[key] = score
        if len(self.membership_scores) != len(expected_keys):
            raise StrategyContractError("UNEXPECTED_MEMBERSHIP_SCORE_KEYS")
        object.__setattr__(self, "membership_scores", MappingProxyType(frozen_scores))
        selected = _require_finite_decimal(self.selected_membership_score, "selected_membership_score")
        if not (ZERO <= selected <= ONE):
            raise StrategyContractError("SELECTED_MEMBERSHIP_SCORE_OUT_OF_RANGE")

        # Cross-field M-03 contract invariants (B-BLOCK-01).
        # 1) State <-> admission matrix consistency.
        expected_eligible = SHADOW_ADMISSION_MATRIX_V3[self.state]
        if self.eligible_strategy_ids != expected_eligible:
            raise StrategyContractError(
                "INCONSISTENT_ELIGIBLE_STRATEGIES_FOR_STATE",
                f"state={self.state.value} expected={expected_eligible!r} got={self.eligible_strategy_ids!r}",
            )

        # 2) Warmup <-> state & metric availability invariants.
        metrics = (self.er_1d, self.er_4h, self.vol_ratio_4h)
        all_metrics_none = all(val is None for val in metrics)
        all_metrics_present = all(val is not None for val in metrics)
        if not (all_metrics_none or all_metrics_present):
            raise StrategyContractError("INCONSISTENT_PARTIAL_INDICATOR_METRICS")
        if all_metrics_present:
            assert self.er_1d is not None and self.er_4h is not None and self.vol_ratio_4h is not None
            if not (ZERO <= self.er_1d <= ONE):
                raise StrategyContractError("ER_1D_OUT_OF_RANGE", repr(self.er_1d))
            if not (ZERO <= self.er_4h <= ONE):
                raise StrategyContractError("ER_4H_OUT_OF_RANGE", repr(self.er_4h))
            if self.vol_ratio_4h <= ZERO:
                raise StrategyContractError("NON_POSITIVE_VOL_RATIO_4H", repr(self.vol_ratio_4h))

        if self.state == RegimeStateV3.INSUFFICIENT_WARMUP and self.warmup_ok:
            raise StrategyContractError("INCONSISTENT_WARMUP_OK_FOR_INSUFFICIENT_WARMUP")
        if not self.warmup_ok:
            if self.state not in (RegimeStateV3.INSUFFICIENT_WARMUP, RegimeStateV3.UNKNOWN):
                raise StrategyContractError(
                    "WARMUP_FALSE_WITH_PRIMARY_STATE", repr(self.state.value)
                )
            if not all_metrics_none:
                raise StrategyContractError("WARMUP_FALSE_WITH_POPULATED_METRICS")
            if self.vol_state_4h != VolStateV3.UNKNOWN:
                raise StrategyContractError("WARMUP_FALSE_WITH_KNOWN_VOL_STATE", repr(self.vol_state_4h))
            if self.shock_active or self.shock_1d_active or self.shock_4h_active:
                raise StrategyContractError("WARMUP_FALSE_WITH_ACTIVE_SHOCK")
            if self.compression_active or self.comp_release_bar:
                raise StrategyContractError("WARMUP_FALSE_WITH_ACTIVE_COMPRESSION")
            if self.observed_cost_scientific_qualification:
                raise StrategyContractError("WARMUP_FALSE_WITH_OBSERVED_COST_QUALIFICATION")
        elif self.state in PRIMARY_STATES_V3 and not all_metrics_present:
            raise StrategyContractError("PRIMARY_STATE_MISSING_INDICATOR_METRICS", repr(self.state.value))

        # 3) Membership scores & selected_membership_score consistency.
        if frozen_scores[RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE.value] != ZERO:
            raise StrategyContractError("NONZERO_STATE_E_MEMBERSHIP_SCORE")
        if frozen_scores[RegimeStateV3.SHOCK_DISLOCATION.value] != ZERO:
            raise StrategyContractError("NONZERO_STATE_F_MEMBERSHIP_SCORE")
        if self.state in _FAIL_CLOSED_ZERO_SCORE_STATES:
            if any(score != ZERO for score in frozen_scores.values()):
                raise StrategyContractError(
                    "NONZERO_MEMBERSHIP_SCORE_FOR_FAIL_CLOSED_STATE", repr(self.state.value)
                )
            if selected != ZERO:
                raise StrategyContractError(
                    "INCONSISTENT_SELECTED_MEMBERSHIP_SCORE",
                    f"state={self.state.value} expected=0 got={selected}",
                )
        else:
            expected_selected = frozen_scores[self.state.value]
            if selected != expected_selected:
                raise StrategyContractError(
                    "INCONSISTENT_SELECTED_MEMBERSHIP_SCORE",
                    f"state={self.state.value} expected={expected_selected} got={selected}",
                )

        # 4) Shock & volatility flag invariants.
        if self.shock_active != (self.shock_1d_active or self.shock_4h_active):
            raise StrategyContractError(
                "INCONSISTENT_SHOCK_FLAGS",
                f"shock_active={self.shock_active} 1d={self.shock_1d_active} 4h={self.shock_4h_active}",
            )
        if self.shock_active and self.state != RegimeStateV3.SHOCK_DISLOCATION:
            raise StrategyContractError(
                "ACTIVE_SHOCK_REQUIRES_STATE_F", repr(self.state.value)
            )
        if self.state == RegimeStateV3.SHOCK_DISLOCATION and not self.shock_active and not (
            self.liquidity_mode == LiquidityModeV3.LIVE_L2_STRICT
            and self.liquidity_status == Liquidity.STRESS.value
        ):
            raise StrategyContractError(
                "STATE_F_REQUIRES_SHOCK_OR_LIVE_L2_STRESS",
                f"mode={self.liquidity_mode.value} status={self.liquidity_status}",
            )

        if self.compression_active != (self.vol_state_4h == VolStateV3.LOW_COMP):
            raise StrategyContractError(
                "INCONSISTENT_COMPRESSION_ACTIVE_FLAG",
                f"compression_active={self.compression_active} vol_state_4h={self.vol_state_4h.value}",
            )
        if self.comp_release_bar != (self.vol_state_4h == VolStateV3.RELEASE):
            raise StrategyContractError(
                "INCONSISTENT_COMP_RELEASE_BAR_FLAG",
                f"comp_release_bar={self.comp_release_bar} vol_state_4h={self.vol_state_4h.value}",
            )
        if self.state in _ADMITTED_NORMAL_VOL_STATES and self.vol_state_4h != VolStateV3.NORMAL:
            raise StrategyContractError(
                "NORMAL_VOL_REQUIRED_FOR_STATE",
                f"state={self.state.value} vol_state_4h={self.vol_state_4h.value}",
            )
        if self.state == RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE and self.vol_state_4h not in (
            VolStateV3.LOW_COMP,
            VolStateV3.RELEASE,
        ):
            raise StrategyContractError(
                "COMPRESSION_VOL_REQUIRED_FOR_STATE_D",
                f"vol_state_4h={self.vol_state_4h.value}",
            )
        if self.vol_state_4h == VolStateV3.HIGH and self.state in (
            *_ADMITTED_NORMAL_VOL_STATES,
            RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE,
        ):
            raise StrategyContractError(
                "HIGH_VOL_FORBIDDEN_IN_ADMITTED_STATE", repr(self.state.value)
            )

        # 5) State-specific constituent 1D/4H frame & aggregate direction invariants (B-R2-F01).
        if self.state == RegimeStateV3.ALIGNED_TREND:
            if self.structure_1d != Structure.TREND or self.structure_4h != Structure.TREND:
                raise StrategyContractError(
                    "STATE_A_REQUIRES_TREND_STRUCTURES",
                    f"1d={self.structure_1d.value} 4h={self.structure_4h.value}",
                )
            if self.direction_1d not in _DIRECTIONAL or self.direction_4h != self.direction_1d:
                raise StrategyContractError(
                    "STATE_A_REQUIRES_ALIGNED_FRAME_DIRECTIONS",
                    f"1d={self.direction_1d.value} 4h={self.direction_4h.value}",
                )
            if self.direction != self.direction_1d:
                raise StrategyContractError(
                    "STATE_A_DIRECTION_MISMATCH",
                    f"direction={self.direction.value} expected={self.direction_1d.value}",
                )
        elif self.state == RegimeStateV3.TREND_PULLBACK_CONTINUATION:
            if self.structure_1d != Structure.TREND or self.direction_1d not in _DIRECTIONAL:
                raise StrategyContractError(
                    "STATE_B_REQUIRES_DIRECTIONAL_1D_TREND",
                    f"structure_1d={self.structure_1d.value} direction_1d={self.direction_1d.value}",
                )
            if self.structure_4h != Structure.RANGE or self.direction_4h != Direction.NEUTRAL:
                raise StrategyContractError(
                    "STATE_B_REQUIRES_NEUTRAL_4H_RANGE",
                    f"structure_4h={self.structure_4h.value} direction_4h={self.direction_4h.value}",
                )
            if self.direction != self.direction_1d:
                raise StrategyContractError(
                    "STATE_B_DIRECTION_MISMATCH",
                    f"direction={self.direction.value} expected={self.direction_1d.value}",
                )
        elif self.state == RegimeStateV3.PURE_RANGE:
            if (
                self.structure_1d != Structure.RANGE
                or self.direction_1d != Direction.NEUTRAL
                or self.structure_4h != Structure.RANGE
                or self.direction_4h != Direction.NEUTRAL
            ):
                raise StrategyContractError(
                    "STATE_C_REQUIRES_NEUTRAL_RANGES_BOTH_FRAMES",
                    f"1d=({self.structure_1d.value},{self.direction_1d.value}) "
                    f"4h=({self.structure_4h.value},{self.direction_4h.value})",
                )
            if self.direction != Direction.NEUTRAL:
                raise StrategyContractError("PURE_RANGE_REQUIRES_NEUTRAL_DIRECTION", repr(self.direction.value))
        elif self.state == RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE:
            if {self.direction_1d, self.direction_4h} == _DIRECTIONAL:
                raise StrategyContractError(
                    "STATE_D_FORBIDS_OPPOSING_DIRECTIONS",
                    f"1d={self.direction_1d.value} 4h={self.direction_4h.value}",
                )
            expected_d_dir = (
                self.direction_1d
                if self.direction_1d in _DIRECTIONAL
                else (self.direction_4h if self.direction_4h in _DIRECTIONAL else Direction.NEUTRAL)
            )
            if self.direction != expected_d_dir:
                raise StrategyContractError(
                    "STATE_D_DIRECTION_MISMATCH",
                    f"direction={self.direction.value} expected={expected_d_dir.value}",
                )
        elif self.state in (
            RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE,
            *_FAIL_CLOSED_ZERO_SCORE_STATES,
        ) and self.direction != Direction.UNKNOWN:
            raise StrategyContractError(
                "NON_ADMITTED_STATE_REQUIRES_UNKNOWN_DIRECTION",
                f"state={self.state.value} direction={self.direction.value}",
            )

        if self.liquidity_mode == LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2:
            if self.liquidity_status != REASON_BYPASSED_NO_HISTORICAL_L2:
                raise StrategyContractError(
                    "STAGE2A_REQUIRES_BYPASSED_LIQUIDITY_STATUS", repr(self.liquidity_status)
                )
            if self.liquidity_heuristic_ok is not None:
                raise StrategyContractError("STAGE2A_REQUIRES_NONE_LIQUIDITY_HEURISTIC")
            if self.observed_cost_scientific_qualification:
                raise StrategyContractError("STAGE2A_FORBIDS_OBSERVED_COST_QUALIFICATION")
        else:
            if self.liquidity_status == REASON_BYPASSED_NO_HISTORICAL_L2:
                raise StrategyContractError("LIVE_L2_STRICT_FORBIDS_BYPASSED_STATUS")
            if self.liquidity_status != Liquidity.NORMAL.value and self.observed_cost_scientific_qualification:
                raise StrategyContractError("NON_NORMAL_L2_FORBIDS_OBSERVED_COST_QUALIFICATION")
            if (
                self.state
                in (
                    RegimeStateV3.ALIGNED_TREND,
                    RegimeStateV3.TREND_PULLBACK_CONTINUATION,
                    RegimeStateV3.PURE_RANGE,
                    RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE,
                    RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE,
                )
                and self.liquidity_status != Liquidity.NORMAL.value
            ):
                raise StrategyContractError(
                    "LIVE_L2_STRICT_NON_SHOCK_STATE_REQUIRES_NORMAL_LIQUIDITY",
                    f"state={self.state.value} status={self.liquidity_status}",
                )

    def to_canonical_dict(self) -> dict[str, Any]:
        """Float-free canonical dictionary representation for shadow telemetry."""
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "cycle_ms": self.cycle_ms,
                "symbol": self.symbol,
                "state": self.state.value,
                "state_code": self.state_code,
                "reason_codes": list(self.reason_codes),
                "warmup_ok": self.warmup_ok,
                "er_1d": self.er_1d,
                "er_4h": self.er_4h,
                "vol_ratio_4h": self.vol_ratio_4h,
                "shock_active": self.shock_active,
                "shock_1d_active": self.shock_1d_active,
                "shock_4h_active": self.shock_4h_active,
                "direction": self.direction.value,
                "direction_1d": self.direction_1d.value,
                "direction_4h": self.direction_4h.value,
                "structure_1d": self.structure_1d.value,
                "structure_4h": self.structure_4h.value,
                "vol_state_4h": self.vol_state_4h.value,
                "compression_active": self.compression_active,
                "comp_release_bar": self.comp_release_bar,
                "compression_semantics": self.compression_semantics,
                "liquidity_mode": self.liquidity_mode.value,
                "liquidity_status": self.liquidity_status,
                "liquidity_heuristic_ok": self.liquidity_heuristic_ok,
                "liquidity_heuristic_label": self.liquidity_heuristic_label,
                "observed_cost_scientific_qualification": self.observed_cost_scientific_qualification,
                "eligible_strategy_ids": list(self.eligible_strategy_ids),
                "membership_scores": dict(self.membership_scores),
                "selected_membership_score": self.selected_membership_score,
                "membership_scores_semantic": self.membership_scores_semantic,
            }
        )


@dataclass(frozen=True, slots=True)
class _StepFeatures:
    """Single-bar causal indicators at index ``b`` in ``55..63``."""

    bar_index: int
    a_prev: Decimal
    a_typ: Decimal
    vol_ratio: Decimal
    range_mult: Decimal  # K_b
    gap_mult: Decimal  # G_b
    is_shock: bool
    is_aftershock: bool
    ema_spread: Decimal  # S_b
    slow_slope: Decimal  # M_b
    displacement: Decimal  # D_b
    er: Decimal  # ER_b in [0, 1]
    is_box_break: bool
    raw_direction: Direction
    raw_structure: Structure


@dataclass(frozen=True, slots=True)
class _FrameEvaluation:
    """Confirmed stateless per-frame evaluation over the 9-bar suffix."""

    steps: tuple[_StepFeatures, ...]
    confirmed: bool
    direction: Direction
    structure: Structure
    shock_active: bool
    shock_reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _LiquidityEvaluation:
    """Separation of hard live L2 validity vs provisional top-5 depth heuristic."""

    status: str  # "NORMAL" | "STRESS" | "UNKNOWN" | "BYPASSED_NO_HISTORICAL_L2"
    heuristic_ok: bool | None
    observed_cost_scientific_qualification: bool
    hard_reasons: tuple[str, ...]
    telemetry_reasons: tuple[str, ...]


def _positive_book_decimal(value: object) -> Decimal:
    numeric = isinstance(value, (str, Decimal, int)) and not isinstance(value, bool)
    if not numeric:
        raise ValueError("Invalid book value")
    result = Decimal(value)
    if not result.is_finite() or result <= ZERO:
        raise ValueError("Invalid book value")
    return result


def _evaluate_liquidity(
    inputs: StrategyEvaluationInput,
    *,
    mode: LiquidityModeV3,
    ref_notional_usdt: Decimal,
) -> _LiquidityEvaluation:
    if mode == LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2:
        return _LiquidityEvaluation(
            status=REASON_BYPASSED_NO_HISTORICAL_L2,
            heuristic_ok=None,
            observed_cost_scientific_qualification=False,
            hard_reasons=(),
            telemetry_reasons=(REASON_BYPASSED_NO_HISTORICAL_L2,),
        )

    provisional_threshold = max(
        PROVISIONAL_TOP5_DEPTH_FLOOR_USDT,
        PROVISIONAL_TOP5_DEPTH_REF_MULT * ref_notional_usdt,
    )
    try:
        quote, depth = (inputs.context[name] for name in ("quote", "depth"))
        for name, row in (("quote", quote), ("depth", depth)):
            event, received = row["source_event_ms"], row["received_venue_upper_ms"]
            if not (
                type(event) is type(received) is int
                and 0 < event <= received <= inputs.cycle_ms
                and inputs.cycle_ms - event <= FRESH_MS[name]
            ):
                return _LiquidityEvaluation(
                    status=Liquidity.UNKNOWN.value,
                    heuristic_ok=None,
                    observed_cost_scientific_qualification=False,
                    hard_reasons=(f"LIQUIDITY_{Liquidity.UNKNOWN.value}",),
                    telemetry_reasons=(),
                )
        if abs(quote["source_event_ms"] - depth["source_event_ms"]) > FRESH_MS["quote"]:
            return _LiquidityEvaluation(
                status=Liquidity.UNKNOWN.value,
                heuristic_ok=None,
                observed_cost_scientific_qualification=False,
                hard_reasons=(f"LIQUIDITY_{Liquidity.UNKNOWN.value}",),
                telemetry_reasons=(),
            )

        q, book = quote["values"], depth["values"]
        depth_output = book["event_ms"]
        if not (
            type(depth_output) is int
            and depth["source_event_ms"] <= depth_output <= depth["received_venue_upper_ms"]
        ):
            return _LiquidityEvaluation(
                status=Liquidity.UNKNOWN.value,
                heuristic_ok=None,
                observed_cost_scientific_qualification=False,
                hard_reasons=(f"LIQUIDITY_{Liquidity.UNKNOWN.value}",),
                telemetry_reasons=(),
            )

        bid, ask, bid_qty, ask_qty = (
            _positive_book_decimal(q[key]) for key in ("bidPrice", "askPrice", "bidQty", "askQty")
        )
        bids, asks = (
            tuple((_positive_book_decimal(price), _positive_book_decimal(qty)) for price, qty in book[side])
            for side in ("bids", "asks")
        )
        if not bids or not asks or bid > ask or bids[0][0] >= asks[0][0]:
            return _LiquidityEvaluation(
                status=Liquidity.UNKNOWN.value,
                heuristic_ok=None,
                observed_cost_scientific_qualification=False,
                hard_reasons=(f"LIQUIDITY_{Liquidity.UNKNOWN.value}",),
                telemetry_reasons=(),
            )
        if any(left[0] <= right[0] for left, right in itertools.pairwise(bids)) or any(
            left[0] >= right[0] for left, right in itertools.pairwise(asks)
        ):
            return _LiquidityEvaluation(
                status=Liquidity.UNKNOWN.value,
                heuristic_ok=None,
                observed_cost_scientific_qualification=False,
                hard_reasons=(f"LIQUIDITY_{Liquidity.UNKNOWN.value}",),
                telemetry_reasons=(),
            )
        if abs(bids[0][0] - bid) > bid / 1000 or abs(asks[0][0] - ask) > ask / 1000:
            return _LiquidityEvaluation(
                status=Liquidity.UNKNOWN.value,
                heuristic_ok=None,
                observed_cost_scientific_qualification=False,
                hard_reasons=(f"LIQUIDITY_{Liquidity.UNKNOWN.value}",),
                telemetry_reasons=(),
            )

        spread_bps = (ask - bid) * Decimal(20_000) / (ask + bid)
        book_spread_bps = (asks[0][0] - bids[0][0]) * Decimal(20_000) / (asks[0][0] + bids[0][0])
        # Plan A top-5 levels depth sum (truncated to top 5 if caller supplies deeper book).
        bid_depth = sum((price * qty for price, qty in bids[:5]), ZERO)
        ask_depth = sum((price * qty for price, qty in asks[:5]), ZERO)
        min_side_depth = min(bid_depth, ask_depth)
        max_side_depth = max(bid_depth, ask_depth)
        top_bid_notional = bid * bid_qty
        top_ask_notional = ask * ask_qty

        # Provisional unverified heuristic: telemetry only, NEVER a hard veto.
        heuristic_ok = min_side_depth >= provisional_threshold
        telemetry_reasons: tuple[str, ...] = (
            ()
            if heuristic_ok
            else (
                REASON_PROVISIONAL_DEPTH_HEURISTIC,
                REASON_PROVISIONAL_TOP5_DEPTH_BELOW_THRESHOLD,
            )
        )

        # Hard live L2 stress checks preserve V2 safety thresholds without enforcing
        # the unverified top-5 provisional depth floor as a hard veto.
        if (
            max(spread_bps, book_spread_bps) > MAX_SPREAD_BPS
            or min_side_depth < MIN_DEPTH_SIDE_NOTIONAL
            or max_side_depth > MAX_BOOK_IMBALANCE * min_side_depth
            or max(top_bid_notional, top_ask_notional)
            > MAX_BOOK_IMBALANCE * min(top_bid_notional, top_ask_notional)
        ):
            return _LiquidityEvaluation(
                status=Liquidity.STRESS.value,
                heuristic_ok=heuristic_ok,
                observed_cost_scientific_qualification=False,
                hard_reasons=(f"LIQUIDITY_{Liquidity.STRESS.value}",),
                telemetry_reasons=telemetry_reasons,
            )

        return _LiquidityEvaluation(
            status=Liquidity.NORMAL.value,
            heuristic_ok=heuristic_ok,
            observed_cost_scientific_qualification=True,
            hard_reasons=(),
            telemetry_reasons=telemetry_reasons,
        )
    except (KeyError, TypeError, ValueError, DecimalException):
        return _LiquidityEvaluation(
            status=Liquidity.UNKNOWN.value,
            heuristic_ok=None,
            observed_cost_scientific_qualification=False,
            hard_reasons=(f"LIQUIDITY_{Liquidity.UNKNOWN.value}",),
            telemetry_reasons=(),
        )


def _compute_single_pass_steps(bars: tuple[_FactorBar, ...], frame: str) -> tuple[_StepFeatures, ...]:
    """Single-pass causal indicator evaluation over ``bars[0..63]`` for ``b = 55..63``."""
    assert len(bars) == WARMUP_V3
    closes = tuple(bar.close for bar in bars)
    atr = atr14_series(bars)  # len = 50; atr[b - 14] aligns to bars[b]
    fast = ema(closes, 10)  # len = 55; fast[b - 9] aligns to bars[b]
    slow = ema(closes, 20)  # len = 45; slow[b - 19] aligns to bars[b]

    steps: list[_StepFeatures] = []
    for b in range(_STEP_START, WARMUP_V3):
        a_prev = atr[b - 15]
        baseline_slice = atr[b - 55 : b - 23]  # exact 32-bar strictly prior baseline
        a_typ = sum(baseline_slice, ZERO) / Decimal(len(baseline_slice))
        if a_prev <= ZERO or a_typ <= ZERO:
            raise StrategyContractError(f"NON_POSITIVE_ATR_{frame.upper()}", frame)

        recent_atr_sum = sum(atr[b - 17 : b - 13], ZERO)
        vol_ratio = recent_atr_sum / (Decimal(4) * a_typ)

        bar = bars[b]
        prev_close = closes[b - 1]
        range_mult = (max(bar.high, prev_close) - min(bar.low, prev_close)) / a_prev
        gap_mult = abs(bar.close - prev_close) / a_prev
        is_shock = range_mult > SHOCK_RANGE_MULT or gap_mult > SHOCK_GAP_MULT
        is_aftershock = range_mult > COOLDOWN_RANGE_MULT or gap_mult > COOLDOWN_GAP_MULT

        ema_spread = (fast[b - 9] - slow[b - 19]) / a_prev
        slow_slope = (slow[b - 19] - slow[b - 22]) / a_prev
        displacement = (closes[b] - closes[b - 6]) / a_prev
        path = sum((abs(closes[j] - closes[j - 1]) for j in range(b - 5, b + 1)), ZERO)
        er = abs(closes[b] - closes[b - 6]) / path if path > ZERO else ZERO

        box_high = max(bars[j].high for j in range(b - 4, b))
        box_low = min(bars[j].low for j in range(b - 4, b))
        is_box_break = (bar.close > box_high and bar.close > bar.open) or (
            bar.close < box_low and bar.close < bar.open
        )

        if is_shock:
            raw_direction = Direction.UNKNOWN
            raw_structure = Structure.TRANSITION
        else:
            if ema_spread > THETA_S_IN and displacement > THETA_D_IN:
                raw_direction = Direction.UP
            elif ema_spread < -THETA_S_IN and displacement < -THETA_D_IN:
                raw_direction = Direction.DOWN
            else:
                raw_direction = Direction.NEUTRAL
            raw_structure = (
                Structure.TREND
                if raw_direction in _DIRECTIONAL and er >= THETA_ER_IN
                else Structure.RANGE
            )

        steps.append(
            _StepFeatures(
                bar_index=b,
                a_prev=a_prev,
                a_typ=a_typ,
                vol_ratio=vol_ratio,
                range_mult=range_mult,
                gap_mult=gap_mult,
                is_shock=is_shock,
                is_aftershock=is_aftershock,
                ema_spread=ema_spread,
                slow_slope=slow_slope,
                displacement=displacement,
                er=er,
                is_box_break=is_box_break,
                raw_direction=raw_direction,
                raw_structure=raw_structure,
            )
        )
    return tuple(steps)


def _evaluate_shock_window(steps: tuple[_StepFeatures, ...], frame: str) -> tuple[bool, tuple[str, ...]]:
    """Bounded stateless 3-bar finite-window shock and aftershock semantics (1D & 4H).

    Evaluates strictly the last 3 finalized bars ``(b=61, b=62, b=63)`` for
    ``frame in {"1d", "4h"}`` (zero unbounded/undefined hysteresis):
    - ``b=63`` is shock (``K_b > 3.0`` or ``G_b > 2.5``):
      ``SHOCK_<F>_ACTIVE`` (0-bar entry lag -> State F).
    - ``b=62`` is shock (bar ``+1`` after shock):
      ``SHOCK_<F>_COOLDOWN`` (State F).
    - ``b=61`` is shock AND (``b=62`` or ``b=63`` is a sub-shock aftershock
      breaching ``K_b > 2.2`` or ``G_b > 1.8``):
      ``SHOCK_<F>_COOLDOWN_AFTERSHOCK`` (State F at bar ``+2`` after shock).
    - Otherwise (including bar ``+3`` of ``shock -> calm -> aftershock -> calm``
      once the triggering shock has aged past ``b=61``): clears deterministically
      (``shock_active = False``). A sub-shock aftershock (``K <= 3.0`` and
      ``G <= 2.5``) does NOT reset an unbounded cooldown cycle; full reset occurs
      only if a new bar itself satisfies ``is_shock``.
    """
    active_code = REASON_SHOCK_1D_ACTIVE if frame == "1d" else REASON_SHOCK_4H_ACTIVE
    cooldown_code = REASON_SHOCK_1D_COOLDOWN if frame == "1d" else REASON_SHOCK_4H_COOLDOWN
    aftershock_code = (
        REASON_SHOCK_1D_COOLDOWN_AFTERSHOCK if frame == "1d" else REASON_SHOCK_4H_COOLDOWN_AFTERSHOCK
    )

    s61, s62, s63 = steps[-3], steps[-2], steps[-1]
    reasons: list[str] = []
    if s63.is_shock:
        reasons.append(active_code)
    elif s62.is_shock:
        reasons.append(cooldown_code)
    elif s61.is_shock and (s62.is_aftershock or s63.is_aftershock):
        reasons.append(aftershock_code)
    return bool(reasons), tuple(reasons)


def _evaluate_frame(bars: tuple[_FactorBar, ...], frame: str) -> _FrameEvaluation:
    steps = _compute_single_pass_steps(bars, frame)
    shock_active, shock_reasons = _evaluate_shock_window(steps, frame)

    # Strictly stateless 2-bar confirmation (zero retention hysteresis in V3-Core).
    prev_step, last_step = steps[-2], steps[-1]
    if (
        not prev_step.is_shock
        and not last_step.is_shock
        and (prev_step.raw_direction, prev_step.raw_structure)
        == (last_step.raw_direction, last_step.raw_structure)
    ):
        confirmed = True
        direction = last_step.raw_direction
        structure = last_step.raw_structure
    else:
        confirmed = False
        direction = Direction.UNKNOWN
        structure = Structure.TRANSITION

    return _FrameEvaluation(
        steps=steps,
        confirmed=confirmed,
        direction=direction,
        structure=structure,
        shock_active=shock_active,
        shock_reasons=shock_reasons,
    )


def _is_high_vol_stateless(prev_step: _StepFeatures, curr_step: _StepFeatures) -> bool:
    """Stateless 4H high-volatility detector (immediate >2.00 or 2-bar >1.50)."""
    if curr_step.vol_ratio > HIGH_VOL_RATIO_IMMEDIATE:
        return True
    return (
        not prev_step.is_shock
        and prev_step.vol_ratio > HIGH_VOL_RATIO_CONFIRM
        and curr_step.vol_ratio > HIGH_VOL_RATIO_CONFIRM
    )


def _is_low_comp_stateless(prev_step: _StepFeatures, curr_step: _StepFeatures) -> bool:
    """Stateless 4H unified compression coil (<0.65 for 2 closes, no box break)."""
    return (
        not prev_step.is_shock
        and not curr_step.is_shock
        and prev_step.vol_ratio < COMPRESSION_VOL_RATIO_MAX
        and curr_step.vol_ratio < COMPRESSION_VOL_RATIO_MAX
        and not curr_step.is_box_break
    )


def _evaluate_4h_volatility(steps_4h: tuple[_StepFeatures, ...]) -> tuple[VolStateV3, bool, Decimal]:
    """Return ``(vol_state_4h, comp_release_bar, vol_coil_ratio)`` statelessly."""
    s61, s62, s63 = steps_4h[-3], steps_4h[-2], steps_4h[-1]
    if s63.is_shock:
        return VolStateV3.UNKNOWN, False, s63.vol_ratio

    high_63 = _is_high_vol_stateless(s62, s63)
    low_comp_62 = _is_low_comp_stateless(s61, s62)
    comp_release_bar = low_comp_62 and s63.is_box_break and not high_63

    if high_63:
        return VolStateV3.HIGH, False, s63.vol_ratio
    if comp_release_bar:
        return VolStateV3.RELEASE, True, s62.vol_ratio
    if _is_low_comp_stateless(s62, s63):
        return VolStateV3.LOW_COMP, False, s63.vol_ratio
    return VolStateV3.NORMAL, False, s63.vol_ratio


def _compute_membership_scores(
    *,
    state: RegimeStateV3,
    d1: _FrameEvaluation,
    h4: _FrameEvaluation,
    vol_coil_ratio: Decimal,
) -> tuple[Mapping[str, Decimal], Decimal]:
    """Compute deterministic, non-probabilistic membership scores in ``[0, 1]``.

    These scores are algebraic diagnostic / peer-ranking inputs and are NEVER
    normalized to sum to 1 and NEVER represent calibrated posterior
    probabilities.
    """
    if state in (
        RegimeStateV3.SHOCK_DISLOCATION,
        RegimeStateV3.INSUFFICIENT_WARMUP,
        RegimeStateV3.UNKNOWN,
    ):
        return _ZERO_MEMBERSHIP_SCORES, ZERO

    s1d = d1.steps[-1]
    s4h = h4.steps[-1]

    # State A: ALIGNED_TREND
    er_1d_term = _clip((s1d.er - _D_040) / _D_040, ZERO, ONE)
    er_4h_term = _clip((s4h.er - _D_032) / _D_045, ZERO, ONE)
    spread_term = _clip(abs(s1d.ema_spread) / _D_040, _QUARTER, ONE)
    score_a = _HALF * (er_1d_term + er_4h_term) * spread_term

    # State B: TREND_PULLBACK_CONTINUATION
    if d1.direction == Direction.UP:
        sign_1d = ONE
    elif d1.direction == Direction.DOWN:
        sign_1d = -ONE
    elif s1d.ema_spread > ZERO:
        sign_1d = ONE
    elif s1d.ema_spread < ZERO:
        sign_1d = -ONE
    else:
        sign_1d = ZERO
    b_floor = _FIFTH if state == RegimeStateV3.TREND_PULLBACK_CONTINUATION else ZERO
    b_macro = _clip((s1d.er - _D_040) / _D_040, b_floor, ONE)
    adverse_4h = max(ZERO, -sign_1d * s4h.displacement)
    score_b = b_macro * (ONE - _HALF * _clip(adverse_4h / _D_050, ZERO, ONE))

    # State C: PURE_RANGE
    disp_max = max(abs(s1d.displacement), abs(s4h.displacement))
    er_max = max(s1d.er, s4h.er)
    score_c = (ONE - _clip(disp_max / _D_055, ZERO, ONE)) * (
        ONE - _HALF * _clip(er_max / _D_055, ZERO, ONE)
    )

    # State D: VOLATILITY_COMPRESSION_SQUEEZE
    d_floor = _FIFTH if state == RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE else ZERO
    score_d = _clip((_D_072 - vol_coil_ratio) / _D_032, d_floor, ONE)

    scores = MappingProxyType(
        {
            RegimeStateV3.ALIGNED_TREND.value: score_a,
            RegimeStateV3.TREND_PULLBACK_CONTINUATION.value: score_b,
            RegimeStateV3.PURE_RANGE.value: score_c,
            RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE.value: score_d,
            RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE.value: ZERO,
            RegimeStateV3.SHOCK_DISLOCATION.value: ZERO,
        }
    )
    return scores, scores[state.value]


def _classify_v3_core(
    *,
    d1: _FrameEvaluation,
    h4: _FrameEvaluation,
    vol_state_4h: VolStateV3,
    comp_release_bar: bool,
    liq: _LiquidityEvaluation,
    liquidity_mode: LiquidityModeV3,
) -> tuple[RegimeStateV3, Direction, tuple[str, ...]]:
    """Deterministic top-to-bottom precedence ladder over mutually exclusive A-F.

    Precedence order (per SCI-03 Section 3.2.4):
    Rule 1 (``F`` shock / live L2 failure) > Rule 2 (``D`` unified 4H compression
    coil/release unless opposing 1D/4H directions) > Rules 3-5 (``A/B/C`` under
    ``NORMAL`` 4H vol) > Rule 6 (``E`` catch-all).

    Overlap resolution (Sol Amendment #2):
    - State B requires ``struct_1d == TREND`` and ``dir_1d in {UP, DOWN}`` AND
      ``struct_4h == RANGE`` and ``dir_4h == NEUTRAL`` (strictly non-drifting 4H)
      with ``vol_state_4h == NORMAL``.
    - Under non-shocked, non-compressed conditions (when Rules 1-2 do not match),
      any directional drifting range (``struct == RANGE`` with
      ``dir in {UP, DOWN}`` on 1D or 4H) deterministically maps to State E
      (``DRIFTING_RANGE`` or ``OPPOSING_TREND``). When 4H is in unified
      compression (``LOW_COMP`` / ``RELEASE``) without opposing directions,
      Rule 2 (``D``) precedes Rule 6 (``E``).
    - ``allow_high_vol_swing`` is permanently absent: ``vol_state_4h == HIGH``
      always maps to State E (``HIGH_VOL_EXCLUSION``) when non-shocked.
    """
    reasons: list[str] = []
    shock_any = d1.shock_active or h4.shock_active
    if d1.shock_active:
        reasons.extend(d1.shock_reasons)
    if h4.shock_active:
        reasons.extend(h4.shock_reasons)

    live_strict = liquidity_mode == LiquidityModeV3.LIVE_L2_STRICT

    # Rule 1: Top-precedence fail-closed shock / dislocation / live L2 failure.
    if shock_any or (live_strict and liq.status == Liquidity.STRESS.value):
        reasons.extend(liq.hard_reasons)
        reasons.extend(liq.telemetry_reasons)
        return RegimeStateV3.SHOCK_DISLOCATION, Direction.UNKNOWN, tuple(reasons)

    if live_strict and liq.status != Liquidity.NORMAL.value:
        reasons.extend(liq.hard_reasons)
        reasons.extend(liq.telemetry_reasons)
        return RegimeStateV3.UNKNOWN, Direction.UNKNOWN, tuple(reasons)

    # Check opposing direction across frames (blocks D, A, B, C).
    opposing_dir = {d1.direction, h4.direction} == _DIRECTIONAL

    # Rule 2: State D — VOLATILITY_COMPRESSION_SQUEEZE (unified <0.65 coil or release).
    if vol_state_4h in (VolStateV3.LOW_COMP, VolStateV3.RELEASE) and not opposing_dir:
        reasons.append(
            REASON_V3_COMPRESSION_RELEASE if comp_release_bar else REASON_V3_COMPRESSION_COIL
        )
        reasons.extend(liq.telemetry_reasons)
        direction = (
            d1.direction
            if d1.direction in _DIRECTIONAL
            else (h4.direction if h4.direction in _DIRECTIONAL else Direction.NEUTRAL)
        )
        return RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE, direction, tuple(reasons)

    # Rule 3: State A — ALIGNED_TREND (1D TREND + 4H TREND in identical direction, NORMAL vol).
    if (
        d1.confirmed
        and h4.confirmed
        and d1.structure == Structure.TREND
        and h4.structure == Structure.TREND
        and d1.direction in _DIRECTIONAL
        and d1.direction == h4.direction
        and vol_state_4h == VolStateV3.NORMAL
    ):
        reasons.append("ALIGNED_1D_4H_TREND")
        reasons.extend(liq.telemetry_reasons)
        return RegimeStateV3.ALIGNED_TREND, d1.direction, tuple(reasons)

    # Rule 4: State B — TREND_PULLBACK_CONTINUATION (1D TREND + non-drifting 4H NEUTRAL RANGE).
    if (
        d1.confirmed
        and h4.confirmed
        and d1.structure == Structure.TREND
        and d1.direction in _DIRECTIONAL
        and h4.structure == Structure.RANGE
        and h4.direction == Direction.NEUTRAL
        and vol_state_4h == VolStateV3.NORMAL
    ):
        reasons.append("MACRO_TREND_LOCAL_NEUTRAL_RANGE_PULLBACK")
        reasons.extend(liq.telemetry_reasons)
        return RegimeStateV3.TREND_PULLBACK_CONTINUATION, d1.direction, tuple(reasons)

    # Rule 5: State C — PURE_RANGE (strict A3 lock: both 1D and 4H NEUTRAL & RANGE).
    if (
        d1.confirmed
        and h4.confirmed
        and d1.structure == Structure.RANGE
        and d1.direction == Direction.NEUTRAL
        and h4.structure == Structure.RANGE
        and h4.direction == Direction.NEUTRAL
        and vol_state_4h == VolStateV3.NORMAL
    ):
        reasons.append("STRICT_A3_PURE_RANGE")
        reasons.extend(liq.telemetry_reasons)
        return RegimeStateV3.PURE_RANGE, Direction.NEUTRAL, tuple(reasons)

    # Rule 6: State E — TRANSITION_OR_DRIFTING_RANGE (exhaustive non-shocked catch-all).
    if vol_state_4h == VolStateV3.HIGH:
        reasons.append(REASON_HIGH_VOL_EXCLUSION)
    if opposing_dir:
        reasons.append(REASON_OPPOSING_TREND)
    if not (d1.confirmed and h4.confirmed):
        reasons.append(REASON_UNCONFIRMED_TRANSITION)
    if (d1.structure == Structure.RANGE and d1.direction in _DIRECTIONAL) or (
        h4.structure == Structure.RANGE and h4.direction in _DIRECTIONAL
    ):
        reasons.append(REASON_DRIFTING_RANGE)
    if (
        d1.confirmed
        and h4.confirmed
        and d1.structure == Structure.RANGE
        and d1.direction == Direction.NEUTRAL
        and h4.structure == Structure.TREND
        and h4.direction in _DIRECTIONAL
    ):
        reasons.append(REASON_LOCAL_BREAKOUT_IN_MACRO_RANGE)
    if not reasons:
        reasons.append(REASON_UNCONFIRMED_TRANSITION)
    reasons.extend(liq.telemetry_reasons)
    return RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE, Direction.UNKNOWN, tuple(reasons)


def _dedupe_reasons(reasons: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for code in reasons:
        if code not in seen:
            seen.add(code)
            out.append(code)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class RegimeRouterV3:
    """Stateless, deterministic Adaptive Router V3-Core passive shadow engine.

    ``allow_high_vol_swing`` is permanently absent; high 4H volatility is never
    admitted to A/B/C/D. Dual-threshold retention hysteresis (``V3-Full``) is
    deferred to v1.5 and intentionally omitted here.
    """

    liquidity_mode: LiquidityModeV3 = LiquidityModeV3.LIVE_L2_STRICT
    ref_notional_usdt: Decimal = DEFAULT_REF_NOTIONAL_USDT

    def __post_init__(self) -> None:
        if not isinstance(self.liquidity_mode, LiquidityModeV3):
            raise StrategyContractError("INVALID_LIQUIDITY_MODE", repr(self.liquidity_mode))
        notional = _require_finite_decimal(self.ref_notional_usdt, "ref_notional_usdt")
        if notional < ZERO:
            raise StrategyContractError("NEGATIVE_REF_NOTIONAL", repr(self.ref_notional_usdt))

    @exact
    def route(self, inputs: StrategyEvaluationInput) -> RegimeSnapshotV3:
        """Evaluate one causal cycle snapshot into a frozen ``RegimeSnapshotV3``."""
        if not isinstance(inputs, StrategyEvaluationInput):
            raise StrategyContractError("INVALID_EVALUATION_INPUT", type(inputs).__name__)

        liq = _evaluate_liquidity(
            inputs,
            mode=self.liquidity_mode,
            ref_notional_usdt=self.ref_notional_usdt,
        )

        # M-02 fail-closed live cache guard: rolling_cache.py retains 45 1D bars (< 64).
        # Never mutate rolling_cache or extrapolate missing bars.
        bars_1d_raw = inputs.bars.get("1d", ())
        bars_4h_raw = inputs.bars.get("4h", ())
        warmup_reasons: list[str] = []
        if len(bars_1d_raw) < WARMUP_V3:
            warmup_reasons.append(REASON_INSUFFICIENT_1D_WARMUP_LT_64)
        if len(bars_4h_raw) < WARMUP_V3:
            warmup_reasons.append(REASON_INSUFFICIENT_4H_WARMUP_LT_64)
        if warmup_reasons:
            warmup_reasons.extend(liq.hard_reasons)
            warmup_reasons.extend(liq.telemetry_reasons)
            return RegimeSnapshotV3(
                state=RegimeStateV3.INSUFFICIENT_WARMUP,
                reason_codes=_dedupe_reasons(warmup_reasons),
                warmup_ok=False,
                er_1d=None,
                er_4h=None,
                vol_ratio_4h=None,
                shock_active=False,
                liquidity_heuristic_ok=liq.heuristic_ok,
                membership_scores=_ZERO_MEMBERSHIP_SCORES,
                cycle_ms=inputs.cycle_ms,
                symbol=inputs.symbol,
                direction=Direction.UNKNOWN,
                direction_1d=Direction.UNKNOWN,
                direction_4h=Direction.UNKNOWN,
                structure_1d=Structure.UNKNOWN,
                structure_4h=Structure.UNKNOWN,
                vol_state_4h=VolStateV3.UNKNOWN,
                compression_active=False,
                comp_release_bar=False,
                shock_1d_active=False,
                shock_4h_active=False,
                liquidity_mode=self.liquidity_mode,
                liquidity_status=liq.status,
                observed_cost_scientific_qualification=False,
                eligible_strategy_ids=(),
                selected_membership_score=ZERO,
            )

        try:
            if inputs.cycle_ms - inputs.bar_cutoff_ms >= FRAME_WIDTH_MS["15m"]:
                raise StrategyContractError("FACTOR_STALE_CUTOFF")
            bars_1d = _finalized_window(inputs, "1d", WARMUP_V3)
            bars_4h = _finalized_window(inputs, "4h", WARMUP_V3)
        except StrategyContractError as exc:
            err_reasons = [exc.code]
            if exc.detail:
                err_reasons.append(f"{exc.code}_{exc.detail.upper()}")
            err_reasons.extend(liq.hard_reasons)
            err_reasons.extend(liq.telemetry_reasons)
            return RegimeSnapshotV3(
                state=RegimeStateV3.UNKNOWN,
                reason_codes=_dedupe_reasons(err_reasons),
                warmup_ok=False,
                er_1d=None,
                er_4h=None,
                vol_ratio_4h=None,
                shock_active=False,
                liquidity_heuristic_ok=liq.heuristic_ok,
                membership_scores=_ZERO_MEMBERSHIP_SCORES,
                cycle_ms=inputs.cycle_ms,
                symbol=inputs.symbol,
                direction=Direction.UNKNOWN,
                direction_1d=Direction.UNKNOWN,
                direction_4h=Direction.UNKNOWN,
                structure_1d=Structure.UNKNOWN,
                structure_4h=Structure.UNKNOWN,
                vol_state_4h=VolStateV3.UNKNOWN,
                compression_active=False,
                comp_release_bar=False,
                shock_1d_active=False,
                shock_4h_active=False,
                liquidity_mode=self.liquidity_mode,
                liquidity_status=liq.status,
                observed_cost_scientific_qualification=False,
                eligible_strategy_ids=(),
                selected_membership_score=ZERO,
            )

        try:
            d1 = _evaluate_frame(bars_1d, "1d")
            h4 = _evaluate_frame(bars_4h, "4h")
        except StrategyContractError as exc:
            err_reasons = [exc.code, *liq.hard_reasons, *liq.telemetry_reasons]
            return RegimeSnapshotV3(
                state=RegimeStateV3.UNKNOWN,
                reason_codes=_dedupe_reasons(err_reasons),
                warmup_ok=True,
                er_1d=None,
                er_4h=None,
                vol_ratio_4h=None,
                shock_active=False,
                liquidity_heuristic_ok=liq.heuristic_ok,
                membership_scores=_ZERO_MEMBERSHIP_SCORES,
                cycle_ms=inputs.cycle_ms,
                symbol=inputs.symbol,
                direction=Direction.UNKNOWN,
                direction_1d=Direction.UNKNOWN,
                direction_4h=Direction.UNKNOWN,
                structure_1d=Structure.UNKNOWN,
                structure_4h=Structure.UNKNOWN,
                vol_state_4h=VolStateV3.UNKNOWN,
                compression_active=False,
                comp_release_bar=False,
                shock_1d_active=False,
                shock_4h_active=False,
                liquidity_mode=self.liquidity_mode,
                liquidity_status=liq.status,
                observed_cost_scientific_qualification=False,
                eligible_strategy_ids=(),
                selected_membership_score=ZERO,
            )

        vol_state_4h, comp_release_bar, vol_coil_ratio = _evaluate_4h_volatility(h4.steps)
        state, direction, raw_reasons = _classify_v3_core(
            d1=d1,
            h4=h4,
            vol_state_4h=vol_state_4h,
            comp_release_bar=comp_release_bar,
            liq=liq,
            liquidity_mode=self.liquidity_mode,
        )
        membership_scores, selected_score = _compute_membership_scores(
            state=state,
            d1=d1,
            h4=h4,
            vol_coil_ratio=vol_coil_ratio,
        )
        eligible = SHADOW_ADMISSION_MATRIX_V3[state]
        return RegimeSnapshotV3(
            state=state,
            reason_codes=_dedupe_reasons(raw_reasons),
            warmup_ok=True,
            er_1d=d1.steps[-1].er,
            er_4h=h4.steps[-1].er,
            vol_ratio_4h=h4.steps[-1].vol_ratio,
            shock_active=d1.shock_active or h4.shock_active,
            liquidity_heuristic_ok=liq.heuristic_ok,
            membership_scores=membership_scores,
            cycle_ms=inputs.cycle_ms,
            symbol=inputs.symbol,
            direction=direction,
            direction_1d=d1.direction,
            direction_4h=h4.direction,
            structure_1d=d1.structure,
            structure_4h=h4.structure,
            vol_state_4h=vol_state_4h,
            compression_active=vol_state_4h == VolStateV3.LOW_COMP,
            comp_release_bar=comp_release_bar,
            shock_1d_active=d1.shock_active,
            shock_4h_active=h4.shock_active,
            liquidity_mode=self.liquidity_mode,
            liquidity_status=liq.status,
            observed_cost_scientific_qualification=liq.observed_cost_scientific_qualification,
            eligible_strategy_ids=eligible,
            selected_membership_score=selected_score,
        )


@dataclass(frozen=True, slots=True)
class RouterComparisonV2V3:
    """Immutable side-by-side shadow comparison telemetry between V2 and V3-Core."""

    cycle_ms: int
    symbol: str
    v2_route: RegimeRouteV2
    v3_snapshot: RegimeSnapshotV3
    v2_eligible_strategy_ids: tuple[str, ...]
    v3_eligible_strategy_ids: tuple[str, ...]
    v3_only_strategy_ids: tuple[str, ...]
    v2_only_strategy_ids: tuple[str, ...]
    admission_parity: bool
    divergence_codes: tuple[str, ...]
    schema_version: str = COMPARISON_SCHEMA_VERSION

    def to_canonical_dict(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "cycle_ms": self.cycle_ms,
                "symbol": self.symbol,
                "v2": {
                    "direction": self.v2_route.state.direction.value,
                    "structure": self.v2_route.state.structure.value,
                    "volatility": self.v2_route.state.volatility.value,
                    "liquidity": self.v2_route.state.liquidity.value,
                    "reason": self.v2_route.reason,
                    "eligible_strategy_ids": list(self.v2_eligible_strategy_ids),
                },
                "v3": self.v3_snapshot.to_canonical_dict(),
                "v3_only_strategy_ids": list(self.v3_only_strategy_ids),
                "v2_only_strategy_ids": list(self.v2_only_strategy_ids),
                "admission_parity": self.admission_parity,
                "divergence_codes": list(self.divergence_codes),
            }
        )


def compare_v2_v3(
    inputs: StrategyEvaluationInput,
    *,
    router_v2: RegimeRouterV2 | None = None,
    router_v3: RegimeRouterV3 | None = None,
    liquidity_mode: LiquidityModeV3 = LiquidityModeV3.LIVE_L2_STRICT,
    ref_notional_usdt: Decimal = DEFAULT_REF_NOTIONAL_USDT,
) -> RouterComparisonV2V3:
    """Pure side-by-side shadow comparison of unmodified V2 vs V3-Core."""
    v2 = (router_v2 or RegimeRouterV2()).route(inputs)
    v3 = (
        router_v3
        or RegimeRouterV3(liquidity_mode=liquidity_mode, ref_notional_usdt=ref_notional_usdt)
    ).route(inputs)

    v2_ids = v2.eligible_strategy_ids
    v3_ids = v3.eligible_strategy_ids
    v2_set = frozenset(v2_ids)
    v3_set = frozenset(v3_ids)
    v3_only = tuple(sid for sid in v3_ids if sid not in v2_set)
    v2_only = tuple(sid for sid in v2_ids if sid not in v3_set)
    parity = v2_set == v3_set

    divergences: list[str] = []
    if v3.state == RegimeStateV3.INSUFFICIENT_WARMUP:
        divergences.append("V3_INSUFFICIENT_WARMUP")
    if (
        SWEEP_RECLAIM_SHADOW_V1 in v2_set
        and SWEEP_RECLAIM_SHADOW_V1 not in v3_set
        and REASON_DRIFTING_RANGE in v3.reason_codes
    ):
        divergences.append("V2_DRIFTING_RANGE_SWEEP_LEAK")
    if (
        v3.state == RegimeStateV3.TREND_PULLBACK_CONTINUATION
        and SWING_SHORT_TREND_V1 in v3_set
        and SWING_SHORT_TREND_V1 not in v2_set
    ):
        divergences.append("V3_RH1_PULLBACK_CONTINUATION")
    if (
        v2.state.volatility == Volatility.LOW
        and v3.vol_ratio_4h is not None
        and COMPRESSION_VOL_RATIO_MAX <= v3.vol_ratio_4h < V2_VOLATILITY_LOW_MAX
    ):
        divergences.append("COMPRESSION_THRESHOLD_GAP_0_65_VS_0_70")
    if v3.comp_release_bar:
        divergences.append("V3_COMPRESSION_RELEASE_BAR")
    if v3.shock_active and v2.state.structure != Structure.TRANSITION:
        divergences.append("V3_SHOCK_COOLDOWN_ACTIVE")
    if REASON_HIGH_VOL_EXCLUSION in v3.reason_codes:
        divergences.append("V3_HIGH_VOL_EXCLUSION")
    if v3.liquidity_mode == LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2:
        divergences.append("V3_STAGE2A_L2_BYPASS")
    if v3.liquidity_heuristic_ok is False:
        divergences.append("PROVISIONAL_DEPTH_HEURISTIC_FLAGGED")
    if not parity and not divergences:
        divergences.append("ADMISSION_DIVERGENCE")
    if parity and not divergences:
        divergences.append("AGREEMENT")

    return RouterComparisonV2V3(
        cycle_ms=inputs.cycle_ms,
        symbol=inputs.symbol,
        v2_route=v2,
        v3_snapshot=v3,
        v2_eligible_strategy_ids=v2_ids,
        v3_eligible_strategy_ids=v3_ids,
        v3_only_strategy_ids=v3_only,
        v2_only_strategy_ids=v2_only,
        admission_parity=parity,
        divergence_codes=_dedupe_reasons(divergences),
    )
