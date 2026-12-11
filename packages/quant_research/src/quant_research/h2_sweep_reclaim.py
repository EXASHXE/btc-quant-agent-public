"""H2-A PURE_RANGE Sweep Reclaim (12h/24h) offline research candidate.

Implements the preregistered, strictly causal H2-A strategy mechanism for
QUANT v1.5 Wave B2:

- Strictly gated to Adaptive Router V3-Core State C (``RegimeStateV3.PURE_RANGE``)
  under ``LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2``.
- Explicitly excludes State E (``RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE``)
  and all other non-``PURE_RANGE`` V3 states (A/B/D/F/INSUFFICIENT_WARMUP/UNKNOWN).
- Enforces Sol Amendment A5 by separating the immutable causal setup/trigger
  contract (``SweepReclaimSetupSpec``, hashed via ``setup_sha256``) from the
  pre-stated exit-stage / holding-horizon cap contract
  (``SweepReclaimExitCapSpec``, hashed via ``exit_cap_sha256``), with exactly
  two preregistered variants: ``12h`` (``INTRADAY``) and ``24h`` (``SWING_SHORT``).
- Places hard invalidation strictly beyond the failed sweep extreme plus an ATR
  buffer, bounded within ``[0.40 * ATR_1h, 2.50 * ATR_1h]``.
- Strictly price-only / OI-free (``requires_oi = False``; ``market.oi`` is never read).

Pure Python stdlib + internal ``quant_core`` / ``quant_research`` imports only;
exact ``Decimal`` arithmetic under ``@exact``; zero binary floats; zero network,
filesystem, or wall-clock I/O; zero empirical outcome reads.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from quant_core.market_context.structure import evaluate_pool_map, raw_sfp
from quant_research.strategy_lab.regime_router_v3 import (
    WARMUP_V3,
    LiquidityModeV3,
    RegimeRouterV3,
    RegimeSnapshotV3,
    RegimeStateV3,
)
from quant_research.strategy_lab.strategy_candidates_v2 import PURE_RANGE_SWEEP_12H_24H_V1
from quant_core.strategy_contracts import StrategyEvaluationInput

from ._common import (
    FRAMES,
    HOUR,
    ZERO,
    D,
    ResearchError,
    digest,
    exact,
    timestamp,
)
from .baseline_b2 import DEFAULT_INSTRUMENT, InstrumentModel
from .causal import round_grid
from .costs import BPS, CostModel
from .exp0_admission import canonical_value, domain_digest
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
    _validate_contiguous_frame,
    _validate_funding_history,
)

# ---------------------------------------------------------------------------
# Identity, Regime Gate, and Domain Constants
# ---------------------------------------------------------------------------

H2A_SCHEMA_VERSION = "QUANT_RESEARCH_H2A_PURE_RANGE_SWEEP_V1"
H2A_STRATEGY_ID = PURE_RANGE_SWEEP_12H_24H_V1
H2A_VERSION = "1"
H2A_VARIANT_12H_ID = "H2A_PURE_RANGE_SWEEP_12H_V1"
H2A_VARIANT_24H_ID = "H2A_PURE_RANGE_SWEEP_24H_V1"

H2A_SETUP_DOMAIN = "QUANT/WAVEB/H2A/SETUP/V1"
H2A_EXIT_CAP_DOMAIN = "QUANT/WAVEB/H2A/EXIT_CAP/V1"
H2A_PREREG_DOMAIN = "QUANT/WAVEB/H2A/PREREG/V1"

H2A_ADMITTED_REGIME = RegimeStateV3.PURE_RANGE
H2A_EXPLICITLY_EXCLUDED_REGIMES: tuple[RegimeStateV3, ...] = (
    RegimeStateV3.ALIGNED_TREND,
    RegimeStateV3.TREND_PULLBACK_CONTINUATION,
    RegimeStateV3.VOLATILITY_COMPRESSION_SQUEEZE,
    RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE,
    RegimeStateV3.SHOCK_DISLOCATION,
    RegimeStateV3.INSUFFICIENT_WARMUP,
    RegimeStateV3.UNKNOWN,
)

H2A_WARMUP_BARS: Mapping[str, int] = MappingProxyType(
    {
        "1d": WARMUP_V3,
        "4h": WARMUP_V3,
        "1h": 48,
        "funding": 3,
    }
)
H2A_SUPPORTED_HORIZONS: tuple[int, ...] = (12, 24)

_SOURCE_ORIGIN = "OFFLINE_RESEARCH_SLICE"
_EVIDENCE_LANE = "STAGE2A_HISTORICAL_NO_L2"
_ROUTER_GEN_DOMAIN = "QUANT/WAVEB/H2A/ROUTER_GEN/V1"
_ROUTER_PUB_DOMAIN = "QUANT/WAVEB/H2A/ROUTER_PUB/V1"


def _require_decimal(value: object, field_name: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise ResearchError(f"{field_name} must be an exact Decimal (float/bool forbidden)")
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ResearchError(f"{field_name} must be a finite Decimal")
    return value


def _require_exact_int(value: object, field_name: str, *, minimum: int = 1) -> int:
    if type(value) is not int or value < minimum:
        raise ResearchError(f"{field_name} must be an int >= {minimum}")
    return value


def _require_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise ResearchError(f"{field_name} must be a bool")
    return value


def _require_nonempty_str(value: object, field_name: str) -> str:
    if type(value) is not str or not value.strip():
        raise ResearchError(f"{field_name} must be a non-empty string")
    return value


# ---------------------------------------------------------------------------
# Sol Amendment A5 Contracts: Causal Setup/Trigger vs Exit Cap
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SweepReclaimSetupSpec:
    """Immutable causal setup, trigger, and stop-invalidation contract (Sol Amendment A5).

    Strictly decoupled from exit targets, trailing rules, and holding horizon caps.
    """

    setup_id: str = "H2A_PURE_RANGE_SFP_RECLAIM_SETUP_V1"
    admitted_v3_state: str = RegimeStateV3.PURE_RANGE.value
    excluded_drifting_state: str = RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE.value
    trigger_frame: str = "1h"
    pool_frames: tuple[str, ...] = ("4h", "1h")
    min_wick_ratio: Decimal = D("0.35")
    min_close_position: Decimal = D("0.55")
    min_volume_ratio: Decimal = D("1.20")
    stop_buffer_atr_mult: Decimal = D("0.25")
    min_stop_atr_mult: Decimal = D("0.40")
    max_stop_atr_mult: Decimal = D("2.50")
    entry_band_bps: Decimal = D(50)
    entry_expiry_hours: int = 2
    requires_oi: bool = False

    def __post_init__(self) -> None:
        _require_nonempty_str(self.setup_id, "setup_id")
        if self.admitted_v3_state != RegimeStateV3.PURE_RANGE.value:
            raise ResearchError("H2-A setup must admit only Router V3 State C (PURE_RANGE)")
        if self.excluded_drifting_state != RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE.value:
            raise ResearchError("H2-A setup must explicitly exclude TRANSITION_OR_DRIFTING_RANGE")
        if self.trigger_frame != "1h":
            raise ResearchError("H2-A setup trigger_frame must be '1h'")
        if type(self.pool_frames) is not tuple or self.pool_frames != ("4h", "1h"):
            raise ResearchError("H2-A setup pool_frames must be ('4h', '1h')")

        wick = _require_decimal(self.min_wick_ratio, "min_wick_ratio")
        close_pos = _require_decimal(self.min_close_position, "min_close_position")
        vol_ratio = _require_decimal(self.min_volume_ratio, "min_volume_ratio")
        stop_buf = _require_decimal(self.stop_buffer_atr_mult, "stop_buffer_atr_mult")
        min_stop = _require_decimal(self.min_stop_atr_mult, "min_stop_atr_mult")
        max_stop = _require_decimal(self.max_stop_atr_mult, "max_stop_atr_mult")
        band_bps = _require_decimal(self.entry_band_bps, "entry_band_bps")

        if not (ZERO < wick < D(1)):
            raise ResearchError("min_wick_ratio must lie strictly in (0, 1)")
        if not (ZERO < close_pos < D(1)):
            raise ResearchError("min_close_position must lie strictly in (0, 1)")
        if vol_ratio <= ZERO:
            raise ResearchError("min_volume_ratio must be positive")
        if stop_buf <= ZERO:
            raise ResearchError("stop_buffer_atr_mult must be strictly positive beyond sweep extreme")
        if not (ZERO < min_stop < max_stop):
            raise ResearchError("Require 0 < min_stop_atr_mult < max_stop_atr_mult")
        if not (ZERO < band_bps < BPS):
            raise ResearchError("entry_band_bps must lie strictly in (0, 10000)")
        _require_exact_int(self.entry_expiry_hours, "entry_expiry_hours", minimum=1)
        if _require_bool(self.requires_oi, "requires_oi") is not False:
            raise ResearchError("H2-A setup must remain OI-free (requires_oi=False)")

    @property
    def setup_sha256(self) -> str:
        return domain_digest(H2A_SETUP_DOMAIN, self)

    def to_canonical_dict(self) -> dict[str, Any]:
        payload = canonical_value(self)
        payload["setup_sha256"] = self.setup_sha256
        return payload


@dataclass(frozen=True, slots=True)
class SweepReclaimExitCapSpec:
    """Immutable exit-stage, trailing, and holding-horizon cap contract (Sol Amendment A5).

    Strictly decoupled from causal regime/setup/trigger rules.
    """

    variant_id: str
    exit_policy_id: str
    max_hold_hours: int
    horizon_bucket: str
    min_purge_hours: int
    min_embargo_hours: int
    tp1_r_multiple: Decimal
    tp1_fraction: Decimal
    tp2_r_multiple: Decimal
    tp2_fraction: Decimal
    runner_fraction: Decimal
    trail_frame: str
    trail_atr_period: int = 14
    trail_atr_multiplier: Decimal = D("1.8")
    breakeven_after_tp1: bool = True
    funding_floor_rate: Decimal = D("0.00010")

    def __post_init__(self) -> None:
        _require_nonempty_str(self.variant_id, "variant_id")
        _require_nonempty_str(self.exit_policy_id, "exit_policy_id")
        max_hold = _require_exact_int(self.max_hold_hours, "max_hold_hours", minimum=1)
        if max_hold not in H2A_SUPPORTED_HORIZONS:
            raise ResearchError(
                f"Unsupported max_hold_hours={max_hold}; only {H2A_SUPPORTED_HORIZONS} allowed"
            )
        expected_bucket = "INTRADAY" if max_hold == 12 else "SWING_SHORT"
        if self.horizon_bucket != expected_bucket:
            raise ResearchError(
                f"horizon_bucket={self.horizon_bucket!r} mismatches max_hold_hours={max_hold} "
                f"(expected {expected_bucket!r})"
            )
        purge = _require_exact_int(self.min_purge_hours, "min_purge_hours", minimum=max_hold)
        embargo = _require_exact_int(self.min_embargo_hours, "min_embargo_hours", minimum=max_hold)
        if purge < max_hold or embargo < max_hold:
            raise ResearchError("min_purge_hours and min_embargo_hours must be >= max_hold_hours")

        tp1_r = _require_decimal(self.tp1_r_multiple, "tp1_r_multiple")
        tp1_f = _require_decimal(self.tp1_fraction, "tp1_fraction")
        tp2_r = _require_decimal(self.tp2_r_multiple, "tp2_r_multiple")
        tp2_f = _require_decimal(self.tp2_fraction, "tp2_fraction")
        runner_f = _require_decimal(self.runner_fraction, "runner_fraction")
        trail_mult = _require_decimal(self.trail_atr_multiplier, "trail_atr_multiplier")
        funding_floor = _require_decimal(self.funding_floor_rate, "funding_floor_rate")

        if not (ZERO < tp1_r < tp2_r):
            raise ResearchError("Require 0 < tp1_r_multiple < tp2_r_multiple")
        if tp1_f <= ZERO or tp2_f <= ZERO or runner_f <= ZERO:
            raise ResearchError("Target and runner fractions must all be positive")
        if tp1_f + tp2_f + runner_f != D(1):
            raise ResearchError("tp1_fraction + tp2_fraction + runner_fraction must equal 1")
        if type(self.trail_frame) is not str or self.trail_frame not in FRAMES:
            raise ResearchError(f"Unsupported trail_frame={self.trail_frame!r}")
        _require_exact_int(self.trail_atr_period, "trail_atr_period", minimum=1)
        if trail_mult <= ZERO:
            raise ResearchError("trail_atr_multiplier must be positive")
        _require_bool(self.breakeven_after_tp1, "breakeven_after_tp1")
        if not (ZERO <= funding_floor <= D("0.05")):
            raise ResearchError("funding_floor_rate must lie in [0, 0.05]")

    @property
    def exit_cap_sha256(self) -> str:
        return domain_digest(H2A_EXIT_CAP_DOMAIN, self)

    def to_canonical_dict(self) -> dict[str, Any]:
        payload = canonical_value(self)
        payload["exit_cap_sha256"] = self.exit_cap_sha256
        return payload


H2A_SETUP_SPEC = SweepReclaimSetupSpec()

H2A_EXIT_CAP_12H = SweepReclaimExitCapSpec(
    variant_id=H2A_VARIANT_12H_ID,
    exit_policy_id="H2A_STAGED_TRAIL_12H_V1",
    max_hold_hours=12,
    horizon_bucket="INTRADAY",
    min_purge_hours=12,
    min_embargo_hours=12,
    tp1_r_multiple=D("1.2"),
    tp1_fraction=D("0.50"),
    tp2_r_multiple=D("2.2"),
    tp2_fraction=D("0.30"),
    runner_fraction=D("0.20"),
    trail_frame="15m",
    trail_atr_period=14,
    trail_atr_multiplier=D("1.8"),
    breakeven_after_tp1=True,
    funding_floor_rate=D("0.00010"),
)

H2A_EXIT_CAP_24H = SweepReclaimExitCapSpec(
    variant_id=H2A_VARIANT_24H_ID,
    exit_policy_id="H2A_STAGED_TRAIL_24H_V1",
    max_hold_hours=24,
    horizon_bucket="SWING_SHORT",
    min_purge_hours=24,
    min_embargo_hours=24,
    tp1_r_multiple=D("1.5"),
    tp1_fraction=D("0.50"),
    tp2_r_multiple=D("2.6"),
    tp2_fraction=D("0.30"),
    runner_fraction=D("0.20"),
    trail_frame="1h",
    trail_atr_period=14,
    trail_atr_multiplier=D("2.0"),
    breakeven_after_tp1=True,
    funding_floor_rate=D("0.00010"),
)

H2A_PREREGISTERED_VARIANTS: Mapping[int, SweepReclaimExitCapSpec] = MappingProxyType(
    {
        12: H2A_EXIT_CAP_12H,
        24: H2A_EXIT_CAP_24H,
    }
)


def get_h2a_exit_cap(horizon_hours: int) -> SweepReclaimExitCapSpec:
    """Return the preregistered exit-cap spec for ``horizon_hours`` (strictly 12 or 24)."""
    if type(horizon_hours) is not int or horizon_hours not in H2A_PREREGISTERED_VARIANTS:
        raise ResearchError(
            f"Unsupported H2-A horizon_hours={horizon_hours!r}; "
            f"only preregistered horizons {H2A_SUPPORTED_HORIZONS} are admitted"
        )
    return H2A_PREREGISTERED_VARIANTS[horizon_hours]


# ---------------------------------------------------------------------------
# Causal Router V3 Adapter & Conservative Unit-Risk Model
# ---------------------------------------------------------------------------


def build_router_v3_input(market: MarketSlice) -> StrategyEvaluationInput:
    """Build a causal ``StrategyEvaluationInput`` for Stage-2A Router V3 routing.

    Strictly omits L2 context and never reads or forwards ``market.oi``
    (``requires_oi = False``).
    """
    if not isinstance(market, MarketSlice):
        raise ResearchError("Expected a MarketSlice")
    if market.decision_ms < 1:
        raise ResearchError("Router V3 evaluation requires decision_ms >= 1")

    d1_bars = market.bars.get("1d", ())[-WARMUP_V3:]
    h4_bars = market.bars.get("4h", ())[-WARMUP_V3:]
    d1_last_close_ms = d1_bars[-1].close_ms if d1_bars else 0
    h4_last_close_ms = h4_bars[-1].close_ms if h4_bars else 0

    generation_id = domain_digest(
        _ROUTER_GEN_DOMAIN,
        {
            "symbol": market.symbol,
            "decision_ms": market.decision_ms,
        },
    )
    publication_sha = domain_digest(
        _ROUTER_PUB_DOMAIN,
        {
            "symbol": market.symbol,
            "decision_ms": market.decision_ms,
            "d1_count": len(d1_bars),
            "d1_last_close_ms": d1_last_close_ms,
            "h4_count": len(h4_bars),
            "h4_last_close_ms": h4_last_close_ms,
        },
    )
    return StrategyEvaluationInput(
        generation_id=generation_id,
        cycle_ms=market.decision_ms,
        bar_cutoff_ms=market.decision_ms,
        symbol=market.symbol,
        evidence_lane=_EVIDENCE_LANE,
        source_origin=_SOURCE_ORIGIN,
        source_publication_sha256=publication_sha,
        bars={
            "1d": d1_bars,
            "4h": h4_bars,
        },
        funding=(),
        oi=(),
        context={},
    )


@exact
def _conservative_unit_risk(
    *,
    ref_entry: Decimal,
    hard_stop: Decimal,
    sign: int,
    costs: CostModel,
    funding_rates: tuple[Decimal, ...],
    max_hold_hours: int,
    funding_floor_rate: Decimal,
) -> Decimal:
    """Compute conservative per-unit risk including slippage, fees, and 8h funding ceiling."""
    entry_slip_mult = D(1) + sign * costs.entry_slippage_bps / BPS
    exit_slip_mult = D(1) - sign * costs.exit_slippage_bps / BPS
    entry_est = ref_entry * entry_slip_mult
    stop_est = hard_stop * exit_slip_mult
    fee_est = (
        entry_est * costs.fee_rate(costs.entry_liquidity)
        + stop_est * costs.fee_rate(costs.exit_liquidity)
    )
    # Conservative ceiling ceil(max_hold_hours / 8) rather than floor truncation.
    settlements = (max_hold_hours + 7) // 8
    latest_rate = funding_rates[-1]
    mean_rate = sum(funding_rates, ZERO) / D(len(funding_rates))
    adverse_rate = max(sign * latest_rate, sign * mean_rate, funding_floor_rate)
    funding_stress = ref_entry * adverse_rate * D(settlements)
    return sign * (entry_est - stop_est) + fee_est + funding_stress


# ---------------------------------------------------------------------------
# Evaluation Diagnostics & Causal Strategy Implementation
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class H2AEvaluationDiagnostic:
    """Immutable per-decision causal diagnostic envelope for H2-A evaluation."""

    symbol: str
    decision_ms: int
    code: str
    reasons: tuple[str, ...]
    decisions: tuple[Decision, ...]
    setup_sha256: str
    exit_cap_sha256: str
    regime_snapshot: RegimeSnapshotV3 | None = None
    regime_state: str | None = None
    regime_state_code: str | None = None
    swept_pool_frame: str | None = None
    swept_pool_side: str | None = None
    swept_pool_kind: str | None = None
    swept_pool_level: Decimal | None = None
    atr_1h: Decimal | None = None
    sweep_extreme: Decimal | None = None
    hard_stop: Decimal | None = None
    nominal_risk: Decimal | None = None
    risk_per_base: Decimal | None = None

    def to_canonical_dict(self) -> dict[str, Any]:
        return canonical_value(
            {
                "symbol": self.symbol,
                "decision_ms": self.decision_ms,
                "code": self.code,
                "reasons": list(self.reasons),
                "decision_count": len(self.decisions),
                "setup_sha256": self.setup_sha256,
                "exit_cap_sha256": self.exit_cap_sha256,
                "regime_state": self.regime_state,
                "regime_state_code": self.regime_state_code,
                "swept_pool_frame": self.swept_pool_frame,
                "swept_pool_side": self.swept_pool_side,
                "swept_pool_kind": self.swept_pool_kind,
                "swept_pool_level": self.swept_pool_level,
                "atr_1h": self.atr_1h,
                "sweep_extreme": self.sweep_extreme,
                "hard_stop": self.hard_stop,
                "nominal_risk": self.nominal_risk,
                "risk_per_base": self.risk_per_base,
            }
        )


class H2ASweepReclaimStrategy:
    """Causal PURE_RANGE (State C only) 1H sweep-reclaim strategy for 12h or 24h caps."""

    def __init__(
        self,
        *,
        horizon_hours: int = 12,
        instrument: InstrumentModel = DEFAULT_INSTRUMENT,
        cost_model: CostModel = DEFAULT_SIMPLE_BASELINE_COSTS,
    ) -> None:
        exit_cap = get_h2a_exit_cap(horizon_hours)
        if not isinstance(instrument, InstrumentModel):
            raise ResearchError("Expected an InstrumentModel")
        if not isinstance(cost_model, CostModel):
            raise ResearchError("Expected a CostModel")

        self.horizon_hours = horizon_hours
        self.setup_spec = H2A_SETUP_SPEC
        self.exit_cap = exit_cap
        self.instrument = instrument
        self.cost_model = cost_model
        self.router = RegimeRouterV3(liquidity_mode=LiquidityModeV3.STAGE2A_HISTORICAL_NO_L2)

        self.spec = StrategySpec(
            strategy_id=exit_cap.variant_id,
            version=H2A_VERSION,
            regime="ROUTER_V3_CORE_PURE_RANGE_ONLY_V1",
            factors=(
                "ROUTER_V3_CORE_1D_4H_V1",
                "LIQUIDITY_POOL_MAP_4H_1H_V1",
                "RAW_SFP_1H_V1",
                "WILDER_ATR_14_1H_V1",
            ),
            entry=self.setup_spec.setup_id,
            exit=exit_cap.exit_policy_id,
            parameters={
                "schema_version": H2A_SCHEMA_VERSION,
                "parent_strategy_id": H2A_STRATEGY_ID,
                "variant_id": exit_cap.variant_id,
                "governance_ceiling": "SHADOW_ONLY",
                "economic_status": "UNVALIDATED",
                "requires_oi": False,
                "admitted_v3_state": H2A_ADMITTED_REGIME.value,
                "excluded_v3_states": [state.value for state in H2A_EXPLICITLY_EXCLUDED_REGIMES],
                "sol_amendment_a5_separation": True,
                "setup_spec": self.setup_spec,
                "setup_sha256": self.setup_spec.setup_sha256,
                "exit_cap_spec": exit_cap,
                "exit_cap_sha256": exit_cap.exit_cap_sha256,
                "cost_model": self.cost_model,
                "instrument": self.instrument,
                "warmup_bars": dict(H2A_WARMUP_BARS),
            },
            warmup_bars=dict(H2A_WARMUP_BARS),
        )

    def reset(self, symbol: str) -> None:
        """Stateless strategy; validates symbol and performs no mutable reset."""
        validate_symbol(symbol)

    def accepts_decision_time(self, decision_ms: int) -> bool:
        """Accept only exact UTC 1-hour close boundaries."""
        return timestamp(decision_ms) % FRAMES["1h"] == 0

    @exact
    def evaluate_with_diagnostics(self, market: MarketSlice) -> H2AEvaluationDiagnostic:
        """Evaluate one causal ``MarketSlice`` and return full diagnostics + decisions."""
        if not isinstance(market, MarketSlice):
            raise ResearchError("Expected a MarketSlice")
        now = market.decision_ms
        setup = self.setup_spec
        exit_cap = self.exit_cap

        if not self.accepts_decision_time(now):
            return H2AEvaluationDiagnostic(
                symbol=market.symbol,
                decision_ms=now,
                code="OFF_CADENCE",
                reasons=("OFF_1H_DECISION_CADENCE",),
                decisions=(),
                setup_sha256=setup.setup_sha256,
                exit_cap_sha256=exit_cap.exit_cap_sha256,
            )

        def make_rejection(
            reasons: tuple[str, ...],
            *,
            snapshot: RegimeSnapshotV3 | None = None,
            pool_frame: str | None = None,
            pool_side: str | None = None,
            pool_kind: str | None = None,
            pool_level: Decimal | None = None,
            atr_1h: Decimal | None = None,
            sweep_extreme: Decimal | None = None,
            hard_stop: Decimal | None = None,
            nominal_risk: Decimal | None = None,
            risk_per_base: Decimal | None = None,
        ) -> H2AEvaluationDiagnostic:
            decision = Decision(market.symbol, now, "FILTER_REJECTED", reasons)
            return H2AEvaluationDiagnostic(
                symbol=market.symbol,
                decision_ms=now,
                code="FILTER_REJECTED",
                reasons=reasons,
                decisions=(decision,),
                setup_sha256=setup.setup_sha256,
                exit_cap_sha256=exit_cap.exit_cap_sha256,
                regime_snapshot=snapshot,
                regime_state=snapshot.state.value if snapshot is not None else None,
                regime_state_code=snapshot.state_code if snapshot is not None else None,
                swept_pool_frame=pool_frame,
                swept_pool_side=pool_side,
                swept_pool_kind=pool_kind,
                swept_pool_level=pool_level,
                atr_1h=atr_1h,
                sweep_extreme=sweep_extreme,
                hard_stop=hard_stop,
                nominal_risk=nominal_risk,
                risk_per_base=risk_per_base,
            )

        # 1. Causal warmup & contiguity validation (1d=64, 4h=64, 1h=48, funding=3 <= 8h).
        for frame in ("1d", "4h", "1h"):
            if issue := _validate_contiguous_frame(market, frame, H2A_WARMUP_BARS[frame]):
                return make_rejection((issue,))
        if issue := _validate_funding_history(market, H2A_WARMUP_BARS["funding"]):
            return make_rejection((issue,))

        # 2. Strict Router V3-Core State C (PURE_RANGE) gate; State E explicitly excluded.
        router_input = build_router_v3_input(market)
        snapshot = self.router.route(router_input)
        if snapshot.state == RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE:
            return make_rejection(
                ("EXCLUDED_STATE_E_TRANSITION_OR_DRIFTING_RANGE", *snapshot.reason_codes),
                snapshot=snapshot,
            )
        if snapshot.state != H2A_ADMITTED_REGIME:
            return make_rejection(
                (f"REGIME_NOT_PURE_RANGE:{snapshot.state.value}", *snapshot.reason_codes),
                snapshot=snapshot,
            )

        # 3. Pre-trigger 4H/1H liquidity pool map & 1H raw SFP evaluation.
        h4_bars = market.bars["4h"][-H2A_WARMUP_BARS["4h"] :]
        h1_bars = market.bars["1h"][-H2A_WARMUP_BARS["1h"] :]
        tick = self.instrument.tick
        pool_map = evaluate_pool_map(market.symbol, h4_bars, h1_bars)
        atr_1h_raw = pool_map.get("atr_trig")
        selected, sfp_reason = raw_sfp(pool_map, h1_bars, tick, setup.min_wick_ratio)
        if selected is None:
            no_setup_reason = sfp_reason or "NO_RAW_SFP"
            decision = Decision(market.symbol, now, "NO_SETUP", (no_setup_reason,))
            return H2AEvaluationDiagnostic(
                symbol=market.symbol,
                decision_ms=now,
                code="NO_SETUP",
                reasons=(no_setup_reason,),
                decisions=(decision,),
                setup_sha256=setup.setup_sha256,
                exit_cap_sha256=exit_cap.exit_cap_sha256,
                regime_snapshot=snapshot,
                regime_state=snapshot.state.value,
                regime_state_code=snapshot.state_code,
                atr_1h=atr_1h_raw if isinstance(atr_1h_raw, Decimal) else None,
            )

        sign, pool = selected
        direction = "LONG" if sign == 1 else "SHORT"
        trigger = h1_bars[-1]
        atr_1h = pool_map["atr_trig"]
        if not isinstance(atr_1h, Decimal) or atr_1h <= ZERO:
            return make_rejection(("INVALID_ATR:1h",), snapshot=snapshot)

        # 4. Realistic invalidation strictly outside the failed sweep extreme.
        ref_entry = trigger.close
        if sign == 1:
            sweep_extreme = min(trigger.low, pool.level_price)
            raw_stop = sweep_extreme - setup.stop_buffer_atr_mult * atr_1h
            hard_stop = round_grid(raw_stop, tick, up=False)
            if hard_stop <= ZERO or not (hard_stop < trigger.low):
                return make_rejection(
                    ("INVALID_STOP_GEOMETRY",),
                    snapshot=snapshot,
                    pool_frame=pool.frame,
                    pool_side=pool.side,
                    pool_kind=pool.pool_kind,
                    pool_level=pool.level_price,
                    atr_1h=atr_1h,
                    sweep_extreme=sweep_extreme,
                    hard_stop=hard_stop,
                )
            assert hard_stop < trigger.low and hard_stop > ZERO
        else:
            sweep_extreme = max(trigger.high, pool.level_price)
            raw_stop = sweep_extreme + setup.stop_buffer_atr_mult * atr_1h
            hard_stop = round_grid(raw_stop, tick, up=True)
            if hard_stop <= ZERO or not (hard_stop > trigger.high):
                return make_rejection(
                    ("INVALID_STOP_GEOMETRY",),
                    snapshot=snapshot,
                    pool_frame=pool.frame,
                    pool_side=pool.side,
                    pool_kind=pool.pool_kind,
                    pool_level=pool.level_price,
                    atr_1h=atr_1h,
                    sweep_extreme=sweep_extreme,
                    hard_stop=hard_stop,
                )
            assert hard_stop > trigger.high

        nominal_risk = sign * (ref_entry - hard_stop)
        if nominal_risk <= ZERO:
            return make_rejection(
                ("INVALID_STOP_GEOMETRY",),
                snapshot=snapshot,
                pool_frame=pool.frame,
                pool_side=pool.side,
                pool_kind=pool.pool_kind,
                pool_level=pool.level_price,
                atr_1h=atr_1h,
                sweep_extreme=sweep_extreme,
                hard_stop=hard_stop,
                nominal_risk=nominal_risk,
            )

        min_stop_dist = setup.min_stop_atr_mult * atr_1h
        max_stop_dist = setup.max_stop_atr_mult * atr_1h
        if not (min_stop_dist <= nominal_risk <= max_stop_dist):
            return make_rejection(
                ("STOP_DISTANCE_OUT_OF_BOUNDS",),
                snapshot=snapshot,
                pool_frame=pool.frame,
                pool_side=pool.side,
                pool_kind=pool.pool_kind,
                pool_level=pool.level_price,
                atr_1h=atr_1h,
                sweep_extreme=sweep_extreme,
                hard_stop=hard_stop,
                nominal_risk=nominal_risk,
            )

        # 5. Entry band, conservative unit risk, staged targets, and trailing rule.
        entry_low = round_grid(ref_entry * (D(1) - setup.entry_band_bps / BPS), tick, up=False)
        entry_high = round_grid(ref_entry * (D(1) + setup.entry_band_bps / BPS), tick, up=True)
        if entry_low <= ZERO or entry_low > entry_high:
            return make_rejection(
                ("INVALID_ENTRY_BAND",),
                snapshot=snapshot,
                pool_frame=pool.frame,
                pool_side=pool.side,
                pool_kind=pool.pool_kind,
                pool_level=pool.level_price,
                atr_1h=atr_1h,
                sweep_extreme=sweep_extreme,
                hard_stop=hard_stop,
                nominal_risk=nominal_risk,
            )

        recent_funding = tuple(row.rate for row in market.funding[-H2A_WARMUP_BARS["funding"] :])
        risk_per_base = _conservative_unit_risk(
            ref_entry=ref_entry,
            hard_stop=hard_stop,
            sign=sign,
            costs=self.cost_model,
            funding_rates=recent_funding,
            max_hold_hours=exit_cap.max_hold_hours,
            funding_floor_rate=exit_cap.funding_floor_rate,
        )
        if risk_per_base <= ZERO:
            return make_rejection(
                ("NON_POSITIVE_RISK_PER_BASE",),
                snapshot=snapshot,
                pool_frame=pool.frame,
                pool_side=pool.side,
                pool_kind=pool.pool_kind,
                pool_level=pool.level_price,
                atr_1h=atr_1h,
                sweep_extreme=sweep_extreme,
                hard_stop=hard_stop,
                nominal_risk=nominal_risk,
                risk_per_base=risk_per_base,
            )

        tp1_price = round_grid(
            ref_entry + sign * exit_cap.tp1_r_multiple * nominal_risk,
            tick,
            up=(sign < 0),
        )
        tp2_price = round_grid(
            ref_entry + sign * exit_cap.tp2_r_multiple * nominal_risk,
            tick,
            up=(sign < 0),
        )
        if (
            tp1_price <= ZERO
            or tp2_price <= ZERO
            or sign * (tp1_price - ref_entry) <= ZERO
            or sign * (tp2_price - tp1_price) <= ZERO
        ):
            return make_rejection(
                ("INVALID_TARGET_GEOMETRY",),
                snapshot=snapshot,
                pool_frame=pool.frame,
                pool_side=pool.side,
                pool_kind=pool.pool_kind,
                pool_level=pool.level_price,
                atr_1h=atr_1h,
                sweep_extreme=sweep_extreme,
                hard_stop=hard_stop,
                nominal_risk=nominal_risk,
                risk_per_base=risk_per_base,
            )

        signal_id = digest(
            [
                exit_cap.variant_id,
                market.symbol,
                direction,
                now,
                pool.frame,
                pool.side,
                format(pool.level_price, "f"),
                format(hard_stop, "f"),
                setup.setup_sha256,
                exit_cap.exit_cap_sha256,
            ]
        )
        entry = EntrySignal(
            signal_id=signal_id,
            symbol=market.symbol,
            decision_ms=now,
            direction=direction,
            family="PURE_RANGE_SWEEP_RECLAIM",
            regime=H2A_ADMITTED_REGIME.value,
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
            reasons=("PURE_RANGE_SWEEP_RECLAIM_EXECUTABLE",),
            episode_id=signal_id,
            intent=intent,
        )
        return H2AEvaluationDiagnostic(
            symbol=market.symbol,
            decision_ms=now,
            code="EXECUTABLE",
            reasons=decision.reasons,
            decisions=(decision,),
            setup_sha256=setup.setup_sha256,
            exit_cap_sha256=exit_cap.exit_cap_sha256,
            regime_snapshot=snapshot,
            regime_state=snapshot.state.value,
            regime_state_code=snapshot.state_code,
            swept_pool_frame=pool.frame,
            swept_pool_side=pool.side,
            swept_pool_kind=pool.pool_kind,
            swept_pool_level=pool.level_price,
            atr_1h=atr_1h,
            sweep_extreme=sweep_extreme,
            hard_stop=hard_stop,
            nominal_risk=nominal_risk,
            risk_per_base=risk_per_base,
        )

    @exact
    def evaluate(self, market: MarketSlice) -> tuple[Decision, ...]:
        """Evaluate one causal ``MarketSlice`` and return ``Decision`` tuple."""
        return self.evaluate_with_diagnostics(market).decisions


def build_h2a_sweep_reclaim_strategy(
    *,
    horizon_hours: int = 12,
    instrument: InstrumentModel = DEFAULT_INSTRUMENT,
    cost_model: CostModel = DEFAULT_SIMPLE_BASELINE_COSTS,
) -> Callable[[], H2ASweepReclaimStrategy]:
    """Return a validated zero-arg strategy factory for offline replay."""
    H2ASweepReclaimStrategy(
        horizon_hours=horizon_hours,
        instrument=instrument,
        cost_model=cost_model,
    )

    def _factory() -> H2ASweepReclaimStrategy:
        return H2ASweepReclaimStrategy(
            horizon_hours=horizon_hours,
            instrument=instrument,
            cost_model=cost_model,
        )

    return _factory


# ---------------------------------------------------------------------------
# Preregistration Manifest
# ---------------------------------------------------------------------------


def build_h2a_preregistration_spec() -> dict[str, Any]:
    """Return the canonical, float-free SHA-256 sealed preregistration manifest for H2-A."""
    setup_dict = H2A_SETUP_SPEC.to_canonical_dict()
    setup_sha = H2A_SETUP_SPEC.setup_sha256

    variant_dicts: list[dict[str, Any]] = []
    for horizon in H2A_SUPPORTED_HORIZONS:
        exit_cap = H2A_PREREGISTERED_VARIANTS[horizon]
        entry = exit_cap.to_canonical_dict()
        entry["setup_sha256"] = setup_sha
        variant_dicts.append(entry)

    payload: dict[str, Any] = {
        "schema_version": H2A_SCHEMA_VERSION,
        "study_id": "H2-A",
        "strategy_id": H2A_STRATEGY_ID,
        "version": H2A_VERSION,
        "governance_ceiling": "SHADOW_ONLY",
        "economic_status": "UNVALIDATED",
        "requires_oi": False,
        "admitted_v3_state": H2A_ADMITTED_REGIME.value,
        "excluded_v3_states": [state.value for state in H2A_EXPLICITLY_EXCLUDED_REGIMES],
        "sol_amendment_a5_separation": True,
        "warmup_bars": dict(H2A_WARMUP_BARS),
        "setup_spec": setup_dict,
        "exit_cap_variants": variant_dicts,
        "reserved_trial_upper_bound": len(H2A_SUPPORTED_HORIZONS),
    }
    canonical_payload = canonical_value(payload)
    prereg_sha = domain_digest(H2A_PREREG_DOMAIN, canonical_payload)
    canonical_payload["prereg_sha256"] = prereg_sha
    return canonical_payload


# Compile-time module invariants.
assert H2A_STRATEGY_ID == "PURE_RANGE_SWEEP_12H_24H_V1"
assert H2A_ADMITTED_REGIME not in H2A_EXPLICITLY_EXCLUDED_REGIMES
assert RegimeStateV3.TRANSITION_OR_DRIFTING_RANGE in H2A_EXPLICITLY_EXCLUDED_REGIMES
assert len(H2A_PREREGISTERED_VARIANTS) == 2
assert H2A_EXIT_CAP_12H.exit_cap_sha256 != H2A_EXIT_CAP_24H.exit_cap_sha256

__all__ = [
    "H2A_ADMITTED_REGIME",
    "H2A_EXIT_CAP_12H",
    "H2A_EXIT_CAP_24H",
    "H2A_EXIT_CAP_DOMAIN",
    "H2A_EXPLICITLY_EXCLUDED_REGIMES",
    "H2A_PREREGISTERED_VARIANTS",
    "H2A_PREREG_DOMAIN",
    "H2A_SCHEMA_VERSION",
    "H2A_SETUP_DOMAIN",
    "H2A_SETUP_SPEC",
    "H2A_STRATEGY_ID",
    "H2A_SUPPORTED_HORIZONS",
    "H2A_VARIANT_12H_ID",
    "H2A_VARIANT_24H_ID",
    "H2A_VERSION",
    "H2A_WARMUP_BARS",
    "H2AEvaluationDiagnostic",
    "H2ASweepReclaimStrategy",
    "SweepReclaimExitCapSpec",
    "SweepReclaimSetupSpec",
    "build_h2a_preregistration_spec",
    "build_h2a_sweep_reclaim_strategy",
    "build_router_v3_input",
    "get_h2a_exit_cap",
]
