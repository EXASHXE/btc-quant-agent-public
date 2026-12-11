"""H2-B Price-only Volatility Compression Squeeze offline research strategy (Router V3 < 0.65).

Implements Wave B2 Role 2 (``PRICE_ONLY_SQUEEZE_48H_V1``) under strict offline
research discipline:

- **Price-only causal isolation:** ``requires_oi = False`` and
  ``oi_incremental_study_deferred = True``. Evaluation NEVER reads ``market.oi``
  and is explicitly decoupled from ``SQUEEZE_OI_SHADOW_V1``.
- **Router V3 unified compression threshold:** Admits strictly through
  ``RegimeRouterV3(liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2)``
  State ``D`` (``VOLATILITY_COMPRESSION_SQUEEZE``) with unified 4H compression
  coil ``vol_ratio_4h < Decimal("0.65")``, explicitly distinguished from legacy
  V2 ``Volatility.LOW < Decimal("0.70")`` so the ``[0.65, 0.70)`` gap is
  observable and rejected fail-closed.
- **Sol Amendment A5 separation:** Freezes the causal setup/trigger
  (``PriceSqueezeSetupSpec``, hashed via ``setup_sha256``) independently from
  the exit-cap / horizon schedule (``PriceSqueezeExitCapSpec``, hashed via
  ``exit_cap_sha256``), with exactly two preregistered horizons: primary
  ``48h`` (``H2B_PRICE_SQUEEZE_48H_V1``) and one pre-stated justified secondary
  variant ``24h`` (``H2B_PRICE_SQUEEZE_24H_V1``).

Pure Python stdlib + internal ``quant_core`` / ``quant_research`` imports only;
exact ``Decimal`` arithmetic under ``@exact``; zero binary floats; zero network,
filesystem, or empirical outcome I/O.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from quant_research.strategy_lab.regime_router import SQUEEZE_OI_SHADOW_V1
from quant_research.strategy_lab.regime_router_v2 import Direction
from quant_research.strategy_lab.regime_router_v3 import (
    COMPRESSION_SEMANTICS,
    COMPRESSION_VOL_RATIO_MAX,
    V2_VOLATILITY_LOW_MAX,
    WARMUP_V3,
    LiquidityModeV3,
    RegimeRouterV3,
    RegimeSnapshotV3,
    RegimeStateV3,
    VolStateV3,
)
from quant_research.strategy_lab.strategy_candidates_v2 import (
    PRICE_ONLY_SQUEEZE_48H_V1,
    V2_VOLATILITY_LOW_THRESHOLD as _CANDIDATE_V2_LOW_THRESHOLD,
    V3_COMPRESSION_THRESHOLD as _CANDIDATE_V3_COMPRESSION_THRESHOLD,
    classify_compression_v2_v3_distinction,
)
from quant_core.strategy_contracts import StrategyContractError, StrategyEvaluationInput

from ._common import FRAMES, HOUR, ZERO, D, ResearchError, digest, exact, jsonable, timestamp
from .baseline_b2 import DEFAULT_INSTRUMENT, InstrumentModel
from .causal import atr_series, round_grid
from .costs import BPS, CostModel
from .exp0_admission import domain_digest
from .interfaces import (
    Decision,
    EntrySignal,
    ExitPlan,
    StrategySpec,
    Target,
    TradeIntent,
    TrailingRule,
)
from .records import MarketSlice, validate_symbol
from .simple_baseline import (
    DEFAULT_SIMPLE_BASELINE_COSTS,
    LOCKED_FUNDING_FLOOR_RATE,
    _conservative_unit_risk,
    _validate_contiguous_frame,
    _validate_funding_history,
)

# ---------------------------------------------------------------------------
# Identity & Preregistered Constants
# ---------------------------------------------------------------------------

H2B_SCHEMA_VERSION = "QUANT_RESEARCH_H2B_PRICE_ONLY_SQUEEZE_V1"
H2B_STRATEGY_ID = PRICE_ONLY_SQUEEZE_48H_V1
H2B_VERSION = "1"
H2B_PRIMARY_VARIANT_48H_ID = "H2B_PRICE_SQUEEZE_48H_V1"
H2B_SECONDARY_VARIANT_24H_ID = "H2B_PRICE_SQUEEZE_24H_V1"

V3_COMPRESSION_THRESHOLD = COMPRESSION_VOL_RATIO_MAX
V2_LEGACY_LOW_THRESHOLD = V2_VOLATILITY_LOW_MAX

assert H2B_STRATEGY_ID == "PRICE_ONLY_SQUEEZE_48H_V1"
assert V3_COMPRESSION_THRESHOLD == Decimal("0.65")
assert V3_COMPRESSION_THRESHOLD == _CANDIDATE_V3_COMPRESSION_THRESHOLD
assert V2_LEGACY_LOW_THRESHOLD == Decimal("0.70")
assert V2_LEGACY_LOW_THRESHOLD == _CANDIDATE_V2_LOW_THRESHOLD
assert V3_COMPRESSION_THRESHOLD < V2_LEGACY_LOW_THRESHOLD

H2B_DISTINCT_FROM_STRATEGY_IDS: tuple[str, ...] = (SQUEEZE_OI_SHADOW_V1,)
assert H2B_DISTINCT_FROM_STRATEGY_IDS == ("SQUEEZE_OI_SHADOW_V1",)

H2B_WARMUP_BARS: Mapping[str, int] = MappingProxyType(
    {
        "1d": WARMUP_V3,
        "4h": WARMUP_V3,
        "funding": 3,
    }
)
assert H2B_WARMUP_BARS["1d"] == 64 and H2B_WARMUP_BARS["4h"] == 64

H2B_SETUP_DIGEST_DOMAIN = "QUANT/WAVEB/H2B/SETUP/V1"
H2B_EXIT_CAP_DIGEST_DOMAIN = "QUANT/WAVEB/H2B/EXIT_CAP/V1"
H2B_PREREG_DIGEST_DOMAIN = "QUANT/WAVEB/H2B/PREREG/V1"

REASON_V2_LOW_ONLY_GAP_REJECTED = "V2_LOW_ONLY_GAP_0_65_TO_0_70_REJECTED"
REASON_COIL_NO_RELEASE = "COMPRESSION_COIL_NO_RELEASE_BREAK"
REASON_RELEASE_NO_DIRECTIONAL_BREAK = "RELEASE_WITHOUT_DIRECTIONAL_BOX_BREAK"
REASON_OPPOSING_MACRO_1D = "OPPOSING_MACRO_1D_DIRECTION"
REASON_STOP_DISTANCE_OUT_OF_BOUNDS = "STOP_DISTANCE_OUT_OF_BOUNDS"
REASON_EXECUTABLE = "V3_PRICE_SQUEEZE_RELEASE_EXECUTABLE"

_VALID_ARM_ROLES: frozenset[str] = frozenset({"PRIMARY", "SECONDARY_PREREG"})
_ATR_LOOKBACK_4H = 24


def _require_exact_decimal(value: object, field_name: str) -> Decimal:
    if isinstance(value, (bool, float)) or not isinstance(value, Decimal) or not value.is_finite():
        raise ResearchError(f"Expected a finite exact Decimal for {field_name}")
    return value


def _require_exact_int(value: object, field_name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ResearchError(f"Expected an exact int >= {minimum} for {field_name}")
    return value


def _require_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise ResearchError(f"Expected a bool for {field_name}")
    return value


def _require_non_empty_str(value: object, field_name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ResearchError(f"Expected a non-empty string for {field_name}")
    return value


# ---------------------------------------------------------------------------
# Explicit Setup vs Exit Cap Separation (Sol Amendment A5)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PriceSqueezeSetupSpec:
    """Frozen causal setup and breakout trigger specification (Sol Amendment A5).

    Strictly decoupled from exit horizon / time-cap schedules so that the 48h
    primary and 24h secondary arms share an identical ``setup_sha256``.
    """

    setup_id: str = "H2B_V3_COMPRESSION_LT_065_BOX_BREAK_SETUP_V1"
    admitted_v3_state: str = "VOLATILITY_COMPRESSION_SQUEEZE"
    required_vol_state_4h: str = "RELEASE"
    compression_threshold_v3: Decimal = V3_COMPRESSION_THRESHOLD
    v2_low_reference_threshold: Decimal = V2_LEGACY_LOW_THRESHOLD
    compression_coil_bars: int = 2
    compression_box_bars: int = 4
    signal_frame: str = "4h"
    atr_period: int = 14
    stop_box_buffer_atr_mult: Decimal = D("0.25")
    min_stop_atr_mult: Decimal = D("0.75")
    max_stop_atr_mult: Decimal = D("3.00")
    entry_band_bps: Decimal = D(50)
    entry_expiry_hours: int = 4
    requires_oi: bool = False
    oi_incremental_study_deferred: bool = True

    def __post_init__(self) -> None:
        _require_non_empty_str(self.setup_id, "setup_id")
        if self.admitted_v3_state != RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE.value:
            raise ResearchError("H2-B setup must admit only V3 VOLATILITY_COMPRESSION_SQUEEZE")
        if self.required_vol_state_4h != VolStateV3.RELEASE.value:
            raise ResearchError("H2-B setup must require 4H VolStateV3.RELEASE")
        v3_th = _require_exact_decimal(self.compression_threshold_v3, "compression_threshold_v3")
        v2_th = _require_exact_decimal(
            self.v2_low_reference_threshold, "v2_low_reference_threshold"
        )
        if v3_th != V3_COMPRESSION_THRESHOLD or v2_th != V2_LEGACY_LOW_THRESHOLD:
            raise ResearchError("H2-B compression thresholds must preserve V3 <0.65 vs V2 <0.70")
        if _require_exact_int(self.compression_coil_bars, "compression_coil_bars", minimum=1) != 2:
            raise ResearchError("H2-B compression_coil_bars must match Router V3 2-bar coil")
        if _require_exact_int(self.compression_box_bars, "compression_box_bars", minimum=1) != 4:
            raise ResearchError("H2-B compression_box_bars must match Router V3 4-bar box")
        if self.signal_frame != "4h":
            raise ResearchError("H2-B signal_frame must be 4h")
        _require_exact_int(self.atr_period, "atr_period", minimum=1)
        buf = _require_exact_decimal(self.stop_box_buffer_atr_mult, "stop_box_buffer_atr_mult")
        min_mult = _require_exact_decimal(self.min_stop_atr_mult, "min_stop_atr_mult")
        max_mult = _require_exact_decimal(self.max_stop_atr_mult, "max_stop_atr_mult")
        band = _require_exact_decimal(self.entry_band_bps, "entry_band_bps")
        if buf < ZERO or not (ZERO < min_mult < max_mult) or band <= ZERO:
            raise ResearchError("Invalid H2-B stop or entry-band bounds")
        _require_exact_int(self.entry_expiry_hours, "entry_expiry_hours", minimum=1)
        if _require_bool(self.requires_oi, "requires_oi") is not False:
            raise ResearchError("H2-B is strictly price-only (requires_oi must be False)")
        if (
            _require_bool(self.oi_incremental_study_deferred, "oi_incremental_study_deferred")
            is not True
        ):
            raise ResearchError("H2-B must keep oi_incremental_study_deferred=True")

    @property
    def setup_sha256(self) -> str:
        return domain_digest(H2B_SETUP_DIGEST_DOMAIN, self)

    def to_canonical_dict(self) -> dict[str, Any]:
        payload = jsonable(self)
        payload["setup_sha256"] = self.setup_sha256
        return payload


H2B_SETUP_SPEC = PriceSqueezeSetupSpec()


@dataclass(frozen=True, slots=True, kw_only=True)
class PriceSqueezeExitCapSpec:
    """Frozen exit schedule and holding-horizon cap (Sol Amendment A5)."""

    variant_id: str
    arm_role: str
    exit_policy_id: str
    max_hold_hours: int
    horizon_bucket: str = "SWING_SHORT"
    min_purge_hours: int
    min_embargo_hours: int
    tp1_r_multiple: Decimal
    tp1_fraction: Decimal = D("0.50")
    tp2_r_multiple: Decimal
    tp2_fraction: Decimal = D("0.30")
    runner_fraction: Decimal = D("0.20")
    trail_frame: str = "1h"
    trail_atr_period: int = 14
    trail_atr_multiplier: Decimal
    breakeven_after_tp1: bool = True
    funding_floor_rate: Decimal = D("0.00010")
    rationale: str

    @exact
    def __post_init__(self) -> None:
        _require_non_empty_str(self.variant_id, "variant_id")
        if type(self.arm_role) is not str or self.arm_role not in _VALID_ARM_ROLES:
            raise ResearchError(f"Unsupported H2-B arm_role: {self.arm_role!r}")
        _require_non_empty_str(self.exit_policy_id, "exit_policy_id")
        max_hold = _require_exact_int(self.max_hold_hours, "max_hold_hours", minimum=1)
        if max_hold not in (24, 48):
            raise ResearchError("H2-B preregistered max_hold_hours must be 48 or 24")
        if self.horizon_bucket != "SWING_SHORT":
            raise ResearchError("H2-B horizon_bucket must be SWING_SHORT")
        min_purge = _require_exact_int(self.min_purge_hours, "min_purge_hours", minimum=1)
        min_embargo = _require_exact_int(self.min_embargo_hours, "min_embargo_hours", minimum=1)
        if min_purge < max_hold or min_embargo < max_hold:
            raise ResearchError("Purge and embargo hours must be >= max_hold_hours")
        tp1_r = _require_exact_decimal(self.tp1_r_multiple, "tp1_r_multiple")
        tp2_r = _require_exact_decimal(self.tp2_r_multiple, "tp2_r_multiple")
        if not (ZERO < tp1_r < tp2_r):
            raise ResearchError("Expected 0 < tp1_r_multiple < tp2_r_multiple")
        tp1_f = _require_exact_decimal(self.tp1_fraction, "tp1_fraction")
        tp2_f = _require_exact_decimal(self.tp2_fraction, "tp2_fraction")
        run_f = _require_exact_decimal(self.runner_fraction, "runner_fraction")
        if tp1_f <= ZERO or tp2_f <= ZERO or run_f < ZERO or tp1_f + tp2_f + run_f != D(1):
            raise ResearchError("Target and runner fractions must be positive and sum to 1")
        if self.trail_frame not in FRAMES:
            raise ResearchError(f"Unsupported trail_frame: {self.trail_frame!r}")
        _require_exact_int(self.trail_atr_period, "trail_atr_period", minimum=1)
        trail_mult = _require_exact_decimal(self.trail_atr_multiplier, "trail_atr_multiplier")
        if trail_mult <= ZERO:
            raise ResearchError("trail_atr_multiplier must be positive")
        _require_bool(self.breakeven_after_tp1, "breakeven_after_tp1")
        floor_rate = _require_exact_decimal(self.funding_floor_rate, "funding_floor_rate")
        if floor_rate < ZERO:
            raise ResearchError("funding_floor_rate must be non-negative")
        _require_non_empty_str(self.rationale, "rationale")

    @property
    def exit_cap_sha256(self) -> str:
        return domain_digest(H2B_EXIT_CAP_DIGEST_DOMAIN, self)

    def to_canonical_dict(self) -> dict[str, Any]:
        payload = jsonable(self)
        payload["exit_cap_sha256"] = self.exit_cap_sha256
        return payload


H2B_EXIT_CAP_48H = PriceSqueezeExitCapSpec(
    variant_id=H2B_PRIMARY_VARIANT_48H_ID,
    arm_role="PRIMARY",
    exit_policy_id="H2B_SQUEEZE_STAGED_TRAIL_48H_V1",
    max_hold_hours=48,
    horizon_bucket="SWING_SHORT",
    min_purge_hours=48,
    min_embargo_hours=48,
    tp1_r_multiple=D("1.5"),
    tp1_fraction=D("0.50"),
    tp2_r_multiple=D("2.8"),
    tp2_fraction=D("0.30"),
    runner_fraction=D("0.20"),
    trail_frame="1h",
    trail_atr_period=14,
    trail_atr_multiplier=D("2.0"),
    breakeven_after_tp1=True,
    funding_floor_rate=D("0.00010"),
    rationale=(
        "Primary 48h SWING_SHORT exit cap for Router V3 <0.65 compression release: "
        "allows multi-bar post-coil expansion across up to 12 closed 4h bars with staged "
        "1.5R/2.8R profit realization and a 1h ATR(14) x 2.0 breakeven-protected runner "
        "while capping funding exposure at 6 UTC 8h settlements."
    ),
)

H2B_EXIT_CAP_24H = PriceSqueezeExitCapSpec(
    variant_id=H2B_SECONDARY_VARIANT_24H_ID,
    arm_role="SECONDARY_PREREG",
    exit_policy_id="H2B_SQUEEZE_STAGED_TRAIL_24H_V1",
    max_hold_hours=24,
    horizon_bucket="SWING_SHORT",
    min_purge_hours=24,
    min_embargo_hours=24,
    tp1_r_multiple=D("1.3"),
    tp1_fraction=D("0.50"),
    tp2_r_multiple=D("2.2"),
    tp2_fraction=D("0.30"),
    runner_fraction=D("0.20"),
    trail_frame="1h",
    trail_atr_period=14,
    trail_atr_multiplier=D("1.8"),
    breakeven_after_tp1=True,
    funding_floor_rate=D("0.00010"),
    rationale=(
        "Sole pre-stated secondary 24h SWING_SHORT variant holding the causal V3 <0.65 "
        "compression setup strictly invariant (Sol Amendment A5): tests whether post-coil "
        "volatility expansion concentrates in the first 24h impulse burst (6 closed 4h bars, "
        "<= 3 UTC 8h funding settlements) before mean-reversion or funding carry erodes "
        "48h continuation."
    ),
)

H2B_PREREGISTERED_VARIANTS: Mapping[int, PriceSqueezeExitCapSpec] = MappingProxyType(
    {
        48: H2B_EXIT_CAP_48H,
        24: H2B_EXIT_CAP_24H,
    }
)


def get_h2b_exit_cap(horizon_hours: int) -> PriceSqueezeExitCapSpec:
    """Return the preregistered exit-cap spec for ``horizon_hours`` (only 48 or 24)."""
    if type(horizon_hours) is not int or horizon_hours not in H2B_PREREGISTERED_VARIANTS:
        raise ResearchError(
            f"Unsupported H2-B horizon_hours={horizon_hours!r}; only preregistered (48, 24) allowed"
        )
    return H2B_PREREGISTERED_VARIANTS[horizon_hours]


def classify_vol_ratio_gap(vol_ratio_4h: Decimal) -> str:
    """Classify 4H vol_ratio against V3 (<0.65) vs legacy V2 (<0.70) thresholds."""
    ratio = _require_exact_decimal(vol_ratio_4h, "vol_ratio_4h")
    try:
        return classify_compression_v2_v3_distinction(ratio)
    except StrategyContractError as exc:
        raise ResearchError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Causal Diagnostic & Strategy Implementation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class H2BEvaluationDiagnostic:
    """Immutable per-decision causal diagnostic witness for H2-B evaluation."""

    symbol: str
    decision_ms: int
    on_schedule: bool
    decisions: tuple[Decision, ...]
    router_snapshot: RegimeSnapshotV3 | None
    vol_ratio_4h: Decimal | None
    vol_ratio_gap_classification: str | None
    v2_only_gap_rejected: bool
    compression_box_high: Decimal | None
    compression_box_low: Decimal | None
    trigger_close: Decimal | None
    atr_4h: Decimal | None
    setup_sha256: str
    exit_cap_sha256: str
    oi_read: bool = False

    def to_canonical_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "symbol": self.symbol,
                "decision_ms": self.decision_ms,
                "on_schedule": self.on_schedule,
                "decision_codes": [d.code for d in self.decisions],
                "decision_reasons": [list(d.reasons) for d in self.decisions],
                "router_snapshot": (
                    None
                    if self.router_snapshot is None
                    else self.router_snapshot.to_canonical_dict()
                ),
                "vol_ratio_4h": self.vol_ratio_4h,
                "vol_ratio_gap_classification": self.vol_ratio_gap_classification,
                "v2_only_gap_rejected": self.v2_only_gap_rejected,
                "compression_box_high": self.compression_box_high,
                "compression_box_low": self.compression_box_low,
                "trigger_close": self.trigger_close,
                "atr_4h": self.atr_4h,
                "setup_sha256": self.setup_sha256,
                "exit_cap_sha256": self.exit_cap_sha256,
                "oi_read": self.oi_read,
            }
        )


class H2BPriceSqueezeStrategy:
    """Price-only Router V3 (<0.65) volatility compression breakout strategy.

    Strictly stateless, deterministic, exact-Decimal, and 100% invariant to
    ``market.oi`` (never reads ``market.oi``).
    """

    def __init__(
        self,
        *,
        horizon_hours: int = 48,
        instrument: InstrumentModel = DEFAULT_INSTRUMENT,
        cost_model: CostModel = DEFAULT_SIMPLE_BASELINE_COSTS,
    ) -> None:
        exit_cap = get_h2b_exit_cap(horizon_hours)
        if not isinstance(instrument, InstrumentModel):
            raise ResearchError("Expected an InstrumentModel")
        if not isinstance(cost_model, CostModel):
            raise ResearchError("Expected a CostModel")
        if exit_cap.funding_floor_rate != LOCKED_FUNDING_FLOOR_RATE:
            raise ResearchError("H2-B exit cap funding_floor_rate must align with conservative risk")

        self.horizon_hours = horizon_hours
        self.setup_spec = H2B_SETUP_SPEC
        self.exit_cap = exit_cap
        self.instrument = instrument
        self.cost_model = cost_model
        self.router_v3 = RegimeRouterV3(liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2)
        self.spec = StrategySpec(
            strategy_id=self.exit_cap.variant_id,
            version=H2B_VERSION,
            regime="ROUTER_V3_VOLATILITY_COMPRESSION_SQUEEZE_D_V1",
            factors=(
                "ROUTER_V3_1D_4H_COMPRESSION_LT_065_V1",
                "H2B_4H_COMPRESSION_BOX_4BAR_V1",
                "WILDER_ATR_14_4H_V1",
            ),
            entry=self.setup_spec.setup_id,
            exit=self.exit_cap.exit_policy_id,
            parameters={
                "schema_version": H2B_SCHEMA_VERSION,
                "study_id": "H2-B",
                "canonical_strategy_id": H2B_STRATEGY_ID,
                "variant_id": self.exit_cap.variant_id,
                "arm_role": self.exit_cap.arm_role,
                "governance_ceiling": "SHADOW_ONLY",
                "economic_status": "UNVALIDATED",
                "requires_oi": False,
                "oi_incremental_study_deferred": True,
                "distinct_from_strategy_ids": list(H2B_DISTINCT_FROM_STRATEGY_IDS),
                "v3_compression_threshold": V3_COMPRESSION_THRESHOLD,
                "v2_legacy_low_threshold": V2_LEGACY_LOW_THRESHOLD,
                "compression_semantics": COMPRESSION_SEMANTICS,
                "setup_spec": self.setup_spec,
                "setup_sha256": self.setup_spec.setup_sha256,
                "exit_cap_spec": self.exit_cap,
                "exit_cap_sha256": self.exit_cap.exit_cap_sha256,
                "cost_model": self.cost_model,
                "instrument": self.instrument,
                "warmup_bars": dict(H2B_WARMUP_BARS),
                "parameter_locked": True,
                "optimization_allowed": False,
            },
            warmup_bars=dict(H2B_WARMUP_BARS),
        )

    def reset(self, symbol: str) -> None:
        """Stateless strategy; validates symbol and performs an explicit no-op."""
        validate_symbol(symbol)

    def accepts_decision_time(self, decision_ms: int) -> bool:
        return timestamp(decision_ms) % FRAMES[self.setup_spec.signal_frame] == 0

    @exact
    def evaluate_with_diagnostics(self, market: MarketSlice) -> H2BEvaluationDiagnostic:
        """Evaluate one causal ``MarketSlice`` without ever reading ``market.oi``."""
        if not isinstance(market, MarketSlice):
            raise ResearchError("Expected a MarketSlice")

        now = market.decision_ms
        setup = self.setup_spec
        exit_cap = self.exit_cap

        def make_diag(
            *,
            on_schedule: bool,
            decisions: tuple[Decision, ...],
            router_snapshot: RegimeSnapshotV3 | None = None,
            vol_ratio_4h: Decimal | None = None,
            vol_ratio_gap_classification: str | None = None,
            v2_only_gap_rejected: bool = False,
            compression_box_high: Decimal | None = None,
            compression_box_low: Decimal | None = None,
            trigger_close: Decimal | None = None,
            atr_4h: Decimal | None = None,
        ) -> H2BEvaluationDiagnostic:
            return H2BEvaluationDiagnostic(
                symbol=market.symbol,
                decision_ms=now,
                on_schedule=on_schedule,
                decisions=decisions,
                router_snapshot=router_snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=vol_ratio_gap_classification,
                v2_only_gap_rejected=v2_only_gap_rejected,
                compression_box_high=compression_box_high,
                compression_box_low=compression_box_low,
                trigger_close=trigger_close,
                atr_4h=atr_4h,
                setup_sha256=setup.setup_sha256,
                exit_cap_sha256=exit_cap.exit_cap_sha256,
                oi_read=False,
            )

        if not self.accepts_decision_time(now):
            return make_diag(on_schedule=False, decisions=())

        for frame in ("1d", "4h"):
            if issue := _validate_contiguous_frame(market, frame, H2B_WARMUP_BARS[frame]):
                return make_diag(
                    on_schedule=True,
                    decisions=(Decision(market.symbol, now, "FILTER_REJECTED", (issue,)),),
                )
        if issue := _validate_funding_history(market, H2B_WARMUP_BARS["funding"]):
            return make_diag(
                on_schedule=True,
                decisions=(Decision(market.symbol, now, "FILTER_REJECTED", (issue,)),),
            )

        d1_window = market.bars["1d"][-H2B_WARMUP_BARS["1d"] :]
        h4_window = market.bars["4h"][-H2B_WARMUP_BARS["4h"] :]

        # Explicitly pass oi=() and never touch market.oi.
        eval_digest = digest(
            [
                H2B_STRATEGY_ID,
                exit_cap.variant_id,
                market.symbol,
                now,
                d1_window[-1].close_ms,
                h4_window[-1].close_ms,
            ]
        )
        router_inputs = StrategyEvaluationInput(
            generation_id=eval_digest,
            cycle_ms=now,
            bar_cutoff_ms=now,
            symbol=market.symbol,
            evidence_lane="OFFLINE_RESEARCH_H2B_PRICE_ONLY",
            source_origin="QUANT_RESEARCH_MARKET_SLICE",
            source_publication_sha256=eval_digest,
            bars={"1d": d1_window, "4h": h4_window},
            funding=(),
            oi=(),
            context={},
        )
        snapshot = self.router_v3.route(router_inputs)
        vol_ratio_4h = snapshot.vol_ratio_4h
        gap_classification = (
            classify_vol_ratio_gap(vol_ratio_4h) if vol_ratio_4h is not None else None
        )

        # Gate 1: Must be in Router V3 State D (VOLATILITY_COMPRESSION_SQUEEZE).
        if snapshot.state != RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE:
            v2_only_gap = (
                vol_ratio_4h is not None
                and V3_COMPRESSION_THRESHOLD <= vol_ratio_4h < V2_LEGACY_LOW_THRESHOLD
            )
            if v2_only_gap:
                reasons = (
                    REASON_V2_LOW_ONLY_GAP_REJECTED,
                    f"REGIME_NOT_SQUEEZE:{snapshot.state.value}",
                    *snapshot.reason_codes,
                )
            else:
                reasons = (
                    f"REGIME_NOT_SQUEEZE:{snapshot.state.value}",
                    *snapshot.reason_codes,
                )
            return make_diag(
                on_schedule=True,
                decisions=(Decision(market.symbol, now, "FILTER_REJECTED", reasons),),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                v2_only_gap_rejected=v2_only_gap,
            )

        box_bars = h4_window[-(setup.compression_box_bars + 1) : -1]
        box_high = max(bar.high for bar in box_bars)
        box_low = min(bar.low for bar in box_bars)
        trigger = h4_window[-1]

        # Gate 2: Inside State D, wait for explicit release bar (not still coiling in LOW_COMP).
        if not snapshot.comp_release_bar or snapshot.vol_state_4h != VolStateV3.RELEASE:
            return make_diag(
                on_schedule=True,
                decisions=(
                    Decision(market.symbol, now, "NO_BREAKOUT", (REASON_COIL_NO_RELEASE,)),
                ),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
            )

        # Gate 3: Directional 4-bar box breakout confirmation.
        if trigger.close > box_high and trigger.close > trigger.open:
            direction, sign = "LONG", 1
        elif trigger.close < box_low and trigger.close < trigger.open:
            direction, sign = "SHORT", -1
        else:
            return make_diag(
                on_schedule=True,
                decisions=(
                    Decision(
                        market.symbol, now, "NO_BREAKOUT", (REASON_RELEASE_NO_DIRECTIONAL_BREAK,)
                    ),
                ),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
            )

        # Gate 4: Do not oppose confirmed directional 1D macro bias (neutral macro permits both).
        if (direction == "LONG" and snapshot.direction_1d == Direction.DOWN) or (
            direction == "SHORT" and snapshot.direction_1d == Direction.UP
        ):
            return make_diag(
                on_schedule=True,
                decisions=(
                    Decision(market.symbol, now, "FILTER_REJECTED", (REASON_OPPOSING_MACRO_1D,)),
                ),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
            )

        # Gate 5: Realistic structural invalidation outside opposite compression-box extreme.
        atr_4h = atr_series(h4_window[-_ATR_LOOKBACK_4H:], setup.atr_period)[-1]
        if atr_4h <= ZERO:
            return make_diag(
                on_schedule=True,
                decisions=(Decision(market.symbol, now, "FILTER_REJECTED", ("NON_POSITIVE_ATR",)),),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
                atr_4h=atr_4h,
            )

        tick = self.instrument.tick
        ref_entry = trigger.close
        if direction == "LONG":
            raw_stop = box_low - setup.stop_box_buffer_atr_mult * atr_4h
            hard_stop = round_grid(raw_stop, tick, up=False)
        else:
            raw_stop = box_high + setup.stop_box_buffer_atr_mult * atr_4h
            hard_stop = round_grid(raw_stop, tick, up=True)

        nominal_risk = sign * (ref_entry - hard_stop)
        if hard_stop <= ZERO or nominal_risk <= ZERO:
            return make_diag(
                on_schedule=True,
                decisions=(
                    Decision(market.symbol, now, "FILTER_REJECTED", ("INVALID_STOP_GEOMETRY",)),
                ),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
                atr_4h=atr_4h,
            )

        if not (setup.min_stop_atr_mult * atr_4h <= nominal_risk <= setup.max_stop_atr_mult * atr_4h):
            return make_diag(
                on_schedule=True,
                decisions=(
                    Decision(
                        market.symbol, now, "FILTER_REJECTED", (REASON_STOP_DISTANCE_OUT_OF_BOUNDS,)
                    ),
                ),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
                atr_4h=atr_4h,
            )

        # Conservative per-unit risk including slippage, fees, and multi-8h adverse funding.
        recent_funding = tuple(row.rate for row in market.funding[-H2B_WARMUP_BARS["funding"] :])
        risk_per_base = _conservative_unit_risk(
            ref_entry=ref_entry,
            hard_stop=hard_stop,
            sign=sign,
            costs=self.cost_model,
            funding_rates=recent_funding,
            max_hold_hours=exit_cap.max_hold_hours,
        )
        if risk_per_base <= ZERO:
            return make_diag(
                on_schedule=True,
                decisions=(
                    Decision(
                        market.symbol, now, "FILTER_REJECTED", ("NON_POSITIVE_RISK_PER_BASE",)
                    ),
                ),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
                atr_4h=atr_4h,
            )

        tp1_price = round_grid(
            ref_entry + sign * exit_cap.tp1_r_multiple * nominal_risk, tick, up=(sign < 0)
        )
        tp2_price = round_grid(
            ref_entry + sign * exit_cap.tp2_r_multiple * nominal_risk, tick, up=(sign < 0)
        )
        if (
            tp1_price <= ZERO
            or tp2_price <= ZERO
            or sign * (tp1_price - ref_entry) <= ZERO
            or sign * (tp2_price - tp1_price) <= ZERO
        ):
            return make_diag(
                on_schedule=True,
                decisions=(
                    Decision(market.symbol, now, "FILTER_REJECTED", ("INVALID_TARGET_GEOMETRY",)),
                ),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
                atr_4h=atr_4h,
            )

        entry_low = round_grid(ref_entry * (D(1) - setup.entry_band_bps / BPS), tick, up=False)
        entry_high = round_grid(ref_entry * (D(1) + setup.entry_band_bps / BPS), tick, up=True)
        if entry_low <= ZERO or entry_low > entry_high:
            return make_diag(
                on_schedule=True,
                decisions=(
                    Decision(market.symbol, now, "FILTER_REJECTED", ("INVALID_ENTRY_BAND",)),
                ),
                router_snapshot=snapshot,
                vol_ratio_4h=vol_ratio_4h,
                vol_ratio_gap_classification=gap_classification,
                compression_box_high=box_high,
                compression_box_low=box_low,
                trigger_close=trigger.close,
                atr_4h=atr_4h,
            )

        signal_id = digest(
            [
                self.spec.strategy_id,
                market.symbol,
                direction,
                now,
                format(box_high, "f"),
                format(box_low, "f"),
                setup.setup_sha256,
                exit_cap.exit_cap_sha256,
            ]
        )
        entry = EntrySignal(
            signal_id=signal_id,
            symbol=market.symbol,
            decision_ms=now,
            direction=direction,
            family="PRICE_ONLY_VOLATILITY_COMPRESSION_BREAKOUT",
            regime=snapshot.state.value,
            entry_low=entry_low,
            entry_high=entry_high,
            expires_ms=now + setup.entry_expiry_hours * HOUR,
        )
        trailing = TrailingRule(
            activate_after_target="TP1",
            breakeven_on_activate=exit_cap.breakeven_after_tp1,
            trail_frame=exit_cap.trail_frame,
            atr_period=exit_cap.trail_atr_period,
            atr_multiplier=exit_cap.trail_atr_multiplier,
            include_confirmed_pivot=False,
            pivot_buffer_atr=ZERO,
            tick=tick,
        )
        exit_plan = ExitPlan(
            hard_stop=hard_stop,
            targets=(
                Target("TP1", tp1_price, exit_cap.tp1_fraction),
                Target("TP2", tp2_price, exit_cap.tp2_fraction),
            ),
            risk_per_base=risk_per_base,
            max_hold_ms=exit_cap.max_hold_hours * HOUR,
            trailing=trailing,
        )
        intent = TradeIntent(entry, exit_plan, entry_invalidation_price=hard_stop)
        decision = Decision(
            symbol=market.symbol,
            decision_ms=now,
            code="EXECUTABLE",
            reasons=(REASON_EXECUTABLE,),
            episode_id=signal_id,
            intent=intent,
        )
        return make_diag(
            on_schedule=True,
            decisions=(decision,),
            router_snapshot=snapshot,
            vol_ratio_4h=vol_ratio_4h,
            vol_ratio_gap_classification=gap_classification,
            compression_box_high=box_high,
            compression_box_low=box_low,
            trigger_close=trigger.close,
            atr_4h=atr_4h,
        )

    @exact
    def evaluate(self, market: MarketSlice) -> tuple[Decision, ...]:
        """Evaluate one causal ``MarketSlice`` into deterministic strategy decisions."""
        return self.evaluate_with_diagnostics(market).decisions


def build_h2b_price_squeeze_strategy(
    *,
    horizon_hours: int = 48,
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
    cost_model: CostModel = DEFAULT_SIMPLE_BASELINE_COSTS,
) -> Callable[[], H2BPriceSqueezeStrategy]:
    """Return a validated zero-arg strategy factory for offline replay harnesses."""
    # Validate eagerly so unsupported horizons or bad configs fail before replay starts.
    H2BPriceSqueezeStrategy(
        horizon_hours=horizon_hours,
        instrument=instrument,
        cost_model=cost_model,
    )

    def _factory() -> H2BPriceSqueezeStrategy:
        return H2BPriceSqueezeStrategy(
            horizon_hours=horizon_hours,
            instrument=instrument,
            cost_model=cost_model,
        )

    return _factory


# ---------------------------------------------------------------------------
# Preregistration Manifest
# ---------------------------------------------------------------------------


def build_h2b_preregistration_spec() -> dict[str, Any]:
    """Return canonical, float-free SHA-256 sealed preregistration manifest for H2-B."""
    variants: list[dict[str, Any]] = []
    for horizon in (48, 24):
        cap = H2B_PREREGISTERED_VARIANTS[horizon]
        strategy = H2BPriceSqueezeStrategy(horizon_hours=horizon)
        entry = cap.to_canonical_dict()
        entry["strategy_spec_hash"] = strategy.spec.spec_hash
        variants.append(entry)

    payload: dict[str, Any] = jsonable(
        {
            "schema_version": H2B_SCHEMA_VERSION,
            "study_id": "H2-B",
            "strategy_id": H2B_STRATEGY_ID,
            "version": H2B_VERSION,
            "governance_ceiling": "SHADOW_ONLY",
            "economic_status": "UNVALIDATED",
            "requires_oi": False,
            "oi_incremental_study_deferred": True,
            "distinct_from_strategy_ids": list(H2B_DISTINCT_FROM_STRATEGY_IDS),
            "v3_compression_threshold": format(V3_COMPRESSION_THRESHOLD, "f"),
            "v2_legacy_low_threshold": format(V2_LEGACY_LOW_THRESHOLD, "f"),
            "compression_semantics": COMPRESSION_SEMANTICS,
            "warmup_bars": dict(H2B_WARMUP_BARS),
            "setup_spec": H2B_SETUP_SPEC.to_canonical_dict(),
            "exit_cap_variants": variants,
            "reserved_trial_upper_bound": len(H2B_PREREGISTERED_VARIANTS),
        }
    )
    payload["prereg_sha256"] = domain_digest(H2B_PREREG_DIGEST_DOMAIN, payload)
    return payload


__all__ = [
    "H2B_DISTINCT_FROM_STRATEGY_IDS",
    "H2B_EXIT_CAP_24H",
    "H2B_EXIT_CAP_48H",
    "H2B_EXIT_CAP_DIGEST_DOMAIN",
    "H2B_PREREGISTERED_VARIANTS",
    "H2B_PREREG_DIGEST_DOMAIN",
    "H2B_PRIMARY_VARIANT_48H_ID",
    "H2B_SCHEMA_VERSION",
    "H2B_SECONDARY_VARIANT_24H_ID",
    "H2B_SETUP_DIGEST_DOMAIN",
    "H2B_SETUP_SPEC",
    "H2B_STRATEGY_ID",
    "H2B_VERSION",
    "H2B_WARMUP_BARS",
    "REASON_COIL_NO_RELEASE",
    "REASON_EXECUTABLE",
    "REASON_OPPOSING_MACRO_1D",
    "REASON_RELEASE_NO_DIRECTIONAL_BREAK",
    "REASON_STOP_DISTANCE_OUT_OF_BOUNDS",
    "REASON_V2_LOW_ONLY_GAP_REJECTED",
    "V2_LEGACY_LOW_THRESHOLD",
    "V3_COMPRESSION_THRESHOLD",
    "H2BEvaluationDiagnostic",
    "H2BPriceSqueezeStrategy",
    "PriceSqueezeExitCapSpec",
    "PriceSqueezeSetupSpec",
    "build_h2b_preregistration_spec",
    "build_h2b_price_squeeze_strategy",
    "classify_vol_ratio_gap",
    "get_h2b_exit_cap",
]
