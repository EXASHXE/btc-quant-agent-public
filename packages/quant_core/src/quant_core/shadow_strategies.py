"""Wave II-C strategy implementations for explicitly selected S9 shadow slots."""

from dataclasses import dataclass

from .factor_registry import (
    D1_REGIME,
    FACTOR_REGISTRY_V1,
    H4_REGIME,
    SQUEEZE_OI,
    SWEEP_RECLAIM,
    TREND_PULLBACK,
    FactorTriggerV1,
)
from .regime_router import (
    NO_ELIGIBLE_STRATEGY,
    SQUEEZE_OI_SHADOW_V1,
    SWEEP_RECLAIM_SHADOW_V1,
    TREND_PULLBACK_SHADOW_V1,
    RegimeRouter,
)
from .strategy_b2_adapter import compute_core_file_digests
from .strategy_contracts import (
    FRAME_WIDTH_MS,
    KNOWN_SYMBOLS,
    DataRequirements,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategySpec,
    canonical_sha256,
)

SHADOW_SIGNAL_REASON = "W2C_SHADOW_SIGNAL"


def _spec(strategy_id: str, factor_id: str) -> StrategySpec:
    warmup: dict[str, int] = {}
    for name in (D1_REGIME, H4_REGIME, factor_id):
        for frame, bars in FACTOR_REGISTRY_V1.get(name).lookback_bars:
            warmup[frame] = max(warmup.get(frame, 0), bars)
    files = (
        "shadow_strategies.py", "regime_router.py", "factor_registry.py", "strategy_contracts.py",
        "market_context/contracts.py", "market_context/primitives.py",
        "market_context/structure.py", "market_context/orderflow_proxy.py",
    )
    if factor_id == SQUEEZE_OI:
        files += ("certified_oi.py", "oi_publication.py")
    deps = compute_core_file_digests(files)
    return StrategySpec(
        strategy_id=strategy_id,
        version="1",
        parameters={
            "factor_id": factor_id, "shadow_only": True, "production_eligible": False,
            "observation_window_ms": FRAME_WIDTH_MS["4h"],
            **({"oi_provenance_schema": "CertifiedOiSeriesV1"} if factor_id == SQUEEZE_OI else {}),
        },
        data_requirements=DataRequirements(
            symbols=KNOWN_SYMBOLS, raw_frames=tuple(warmup), warmup_bars=warmup,
            decision_cadence="EVERY_CYCLE",
            requires_funding=factor_id == TREND_PULLBACK,
            min_funding_points=int(factor_id == TREND_PULLBACK),
        ),
        governance_ceiling="SHADOW_ONLY",
        code_sha256=canonical_sha256(deps),
        dependency_digests=deps,
        description="Wave II-C causal shadow observation.",
    )


SWEEP_RECLAIM_SPEC = _spec(SWEEP_RECLAIM_SHADOW_V1, SWEEP_RECLAIM)
SQUEEZE_OI_SPEC = _spec(SQUEEZE_OI_SHADOW_V1, SQUEEZE_OI)
TREND_PULLBACK_SPEC = _spec(TREND_PULLBACK_SHADOW_V1, TREND_PULLBACK)


@dataclass(frozen=True, slots=True)
class _ShadowStrategy:
    spec: StrategySpec

    def evaluate_cycle(self, inputs: StrategyEvaluationInput) -> StrategyEvaluationOutput:
        route = RegimeRouter().route(inputs)
        diagnostics = {
            "daily_regime": route.daily, "local_regime": route.local,
            "shadow_route": route.strategy_id, "route_reason": route.reason,
        }
        if inputs.drain_only or route.strategy_id != self.spec.strategy_id:
            return StrategyEvaluationOutput(
                market_status="NO_SETUP",
                reasons=("SHADOW_DRAIN_ONLY" if inputs.drain_only else NO_ELIGIBLE_STRATEGY,),
                diagnostics=diagnostics,
            )
        try:
            trigger = FACTOR_REGISTRY_V1.evaluate(self.spec.parameters["factor_id"], inputs)
        except StrategyContractError as exc:
            return StrategyEvaluationOutput(
                market_status="NO_SETUP", reasons=(exc.code,), diagnostics=diagnostics,
            )
        if trigger is None:
            return StrategyEvaluationOutput(
                market_status="NO_SETUP", reasons=("CAUSAL_TRIGGER_UNAVAILABLE",),
                diagnostics=diagnostics,
            )
        assert isinstance(trigger, FactorTriggerV1)
        signal = {
            "trigger_close_ms": trigger.close_ms,
            "direction": trigger.direction,
            "reference_price": trigger.reference_price,
            "invalidation_price": trigger.invalidation,
            "trigger_level": trigger.level,
            "oi_delta_base": trigger.oi_delta_base,
            "expiry_ms": trigger.close_ms + self.spec.parameters["observation_window_ms"],
        }
        if trigger.target is not None:
            signal["target_reference_price"] = trigger.target
        if trigger.oi_provenance is not None:
            diagnostics["oi_provenance"] = trigger.oi_provenance
        return StrategyEvaluationOutput(
            market_status="WATCH", reasons=(SHADOW_SIGNAL_REASON,),
            diagnostics={**diagnostics, "shadow_signal": signal},
            events=((SHADOW_SIGNAL_REASON, signal),),
        )


def build_sweep_reclaim() -> _ShadowStrategy:
    return _ShadowStrategy(SWEEP_RECLAIM_SPEC)


def build_squeeze_oi() -> _ShadowStrategy:
    return _ShadowStrategy(SQUEEZE_OI_SPEC)


def build_trend_pullback() -> _ShadowStrategy:
    return _ShadowStrategy(TREND_PULLBACK_SPEC)
