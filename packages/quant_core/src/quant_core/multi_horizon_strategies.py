"""Multi-horizon research triggers and geometry on shared causal inputs."""

from dataclasses import dataclass
from decimal import Decimal

from .factor_registry import FACTOR_REGISTRY_V1, FactorTriggerV1, _finalized_window
from .market_context.contracts import exact
from .market_context.primitives import axis
from .plan_manifest import RESEARCH_WARM_BARS
from .regime_router_v2 import Direction, RegimeRouterV2, SWING_MEDIUM_TREND_V1, SWING_SHORT_TREND_V1
from .strategy_b2_adapter import compute_core_file_digests
from .strategy_contracts import (
    FRAME_WIDTH_MS,
    HORIZON_HOURS_V1,
    HOUR_MS,
    KNOWN_SYMBOLS,
    DataRequirements,
    HorizonCandidateV1,
    HorizonLane,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategySpec,
    canonical_sha256,
)

HORIZON_CANDIDATE_EVENT = "HORIZON_RESEARCH_CANDIDATE_V1"
_TARGET_R_MULTIPLES = (Decimal("1.5"), Decimal("2.5"))

_SWING_DEPS = compute_core_file_digests((
    "multi_horizon_strategies.py", "regime_router_v2.py", "strategy_contracts.py",
    "factor_registry.py", "market_context/primitives.py", "market_context/contracts.py",
    "plan_manifest.py", "normalize.py",
))


def _swing_spec(strategy_id: str, lane: HorizonLane, setup_frame: str, trigger_frame: str) -> StrategySpec:
    warmup = {"1d": RESEARCH_WARM_BARS, "4h": RESEARCH_WARM_BARS}
    warmup.setdefault(trigger_frame, 2)
    duration = HORIZON_HOURS_V1[lane]
    return StrategySpec(
        strategy_id=strategy_id,
        version="1",
        parameters={
            "horizon_lane": lane.value, "horizon_hours": duration,
            "setup_frame": setup_frame, "trigger_frame": trigger_frame,
            "target_r_multiples": _TARGET_R_MULTIPLES,
        },
        data_requirements=DataRequirements(
            symbols=KNOWN_SYMBOLS, raw_frames=tuple(warmup), warmup_bars=warmup,
            decision_cadence="EVERY_CYCLE",
        ),
        governance_ceiling="SHADOW_ONLY",
        code_sha256=canonical_sha256(_SWING_DEPS),
        dependency_digests=_SWING_DEPS,
        description="Causal higher-timeframe continuation research candidate.",
    )


SWING_SHORT_SPEC = _swing_spec(SWING_SHORT_TREND_V1, HorizonLane.SWING_SHORT, "4h", "1h")
SWING_MEDIUM_SPEC = _swing_spec(SWING_MEDIUM_TREND_V1, HorizonLane.SWING_MEDIUM, "1d", "4h")


def _candidate(
    inputs: StrategyEvaluationInput, spec: StrategySpec, lane: HorizonLane, trigger: FactorTriggerV1,
) -> HorizonCandidateV1 | None:
    expiry = trigger.close_ms + HORIZON_HOURS_V1[lane][1] * HOUR_MS
    if inputs.cycle_ms >= expiry:
        return None

    entry, stop = trigger.reference_price, trigger.invalidation
    sign = 1 if trigger.direction == "LONG" else -1
    risk = sign * (entry - stop)
    if risk <= 0:
        return None
    if trigger.target is None:
        first, second = (entry + sign * multiple * risk for multiple in _TARGET_R_MULTIPLES)
    else:
        first, second = (entry + trigger.target) / 2, trigger.target
    if not (first > 0 and second > 0 and sign * entry < sign * first < sign * second):
        return None
    return HorizonCandidateV1(
        symbol=inputs.symbol, horizon_lane=lane, strategy_id=spec.strategy_id, strategy_version=spec.version,
        direction=trigger.direction, trigger_close_ms=trigger.close_ms, reference_price=entry,
        invalidation_price=stop, staged_targets=(first, second), expiry_ms=expiry,
    )


@exact
def intraday_candidate(
    inputs: StrategyEvaluationInput, spec: StrategySpec, direction: Direction,
) -> HorizonCandidateV1 | None:
    trend_direction = {Direction.UP: "LONG", Direction.DOWN: "SHORT"}.get(direction)
    factor = FACTOR_REGISTRY_V1.evaluate(spec.parameters["factor_id"], inputs, trend_direction=trend_direction)
    if not isinstance(factor, FactorTriggerV1):
        return None
    return _candidate(inputs, spec, HorizonLane.INTRADAY, factor)


@exact
def swing_candidate(
    inputs: StrategyEvaluationInput, spec: StrategySpec, direction: Direction,
) -> HorizonCandidateV1 | None:
    if inputs.drain_only or direction not in (Direction.UP, Direction.DOWN):
        return None
    setup_frame = spec.parameters["setup_frame"]
    trigger_frame = spec.parameters["trigger_frame"]
    prior, trigger = _finalized_window(inputs, trigger_frame, 2)
    if inputs.cycle_ms - trigger.close_ms >= FRAME_WIDTH_MS[trigger_frame]:
        return None

    # A higher-timeframe bar closing during the trigger cannot define its setup or stop.
    setup_bars = _finalized_window(inputs, setup_frame, 4)
    setup = tuple(bar for bar in setup_bars if bar.close_ms <= trigger.open_ms)[-3:]
    if len(setup) != 3:
        return None
    sign = 1 if direction == Direction.UP else -1
    _, setup_high, _, setup_close = axis(setup[-1], sign)
    prev_open, prev_high, prev_low, prev_close = axis(prior, sign)
    opened, _, low, close = axis(trigger, sign)
    structure_stop = min(axis(bar, sign)[2] for bar in setup)
    if (prev_close > prev_open or prev_close > setup_high
            or close <= max(prev_high, setup_close, opened)
            or min(prev_low, low) <= structure_stop):
        return None
    factor = FactorTriggerV1(
        trigger.close_ms, "LONG" if sign == 1 else "SHORT", trigger.close,
        sign * setup_close, sign * structure_stop,
    )
    return _candidate(inputs, spec, HorizonLane(spec.parameters["horizon_lane"]), factor)


@dataclass(frozen=True, slots=True)
class SwingTrendStrategy:
    spec: StrategySpec

    def evaluate_cycle(self, inputs: StrategyEvaluationInput) -> StrategyEvaluationOutput:
        if inputs.drain_only:
            return StrategyEvaluationOutput(market_status="NO_SETUP", reasons=("SHADOW_DRAIN_ONLY",))
        route = RegimeRouterV2().route(inputs)
        if self.spec.strategy_id not in route.eligible_strategy_ids:
            return StrategyEvaluationOutput(market_status="NO_SETUP", reasons=("REGIME_NOT_ADMITTED", route.reason))
        try:
            candidate = swing_candidate(inputs, self.spec, route.state.direction)
        except StrategyContractError as exc:
            return StrategyEvaluationOutput(market_status="NO_SETUP", reasons=(exc.code,))
        if candidate is None:
            return StrategyEvaluationOutput(market_status="NO_SETUP", reasons=("CAUSAL_TRIGGER_UNAVAILABLE",))
        signal = candidate.to_canonical_dict()
        return StrategyEvaluationOutput(
            market_status="WATCH",
            reasons=(HORIZON_CANDIDATE_EVENT,),
            diagnostics={"research_candidate": signal},
            events=((HORIZON_CANDIDATE_EVENT, signal),),
        )


def build_swing_short_trend() -> SwingTrendStrategy:
    return SwingTrendStrategy(SWING_SHORT_SPEC)


def build_swing_medium_trend() -> SwingTrendStrategy:
    return SwingTrendStrategy(SWING_MEDIUM_SPEC)
