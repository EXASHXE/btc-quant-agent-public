"""Causal 1D/4H routing for the S9 shadow lane."""

from dataclasses import dataclass

from .factor_registry import D1_REGIME, FACTOR_REGISTRY_V1, H4_REGIME, UNKNOWN_REGIME
from .strategy_contracts import StrategyContractError, StrategyEvaluationInput

NO_ELIGIBLE_STRATEGY = "NO_ELIGIBLE_STRATEGY"
SWEEP_RECLAIM_SHADOW_V1 = "SWEEP_RECLAIM_SHADOW_V1"
SQUEEZE_OI_SHADOW_V1 = "SQUEEZE_OI_SHADOW_V1"
SHADOW_STRATEGY_IDS = (SWEEP_RECLAIM_SHADOW_V1, SQUEEZE_OI_SHADOW_V1)
CONFIRMATION_BARS = 2


@dataclass(frozen=True, slots=True)
class RegimeRoute:
    cycle_ms: int
    daily: str
    local: str
    strategy_id: str
    reason: str


def _confirmed(labels: tuple[str, ...]) -> str:
    """Recover the latest confirmed regime from the contiguous finalized suffix."""
    for end in range(len(labels), 0, -1):
        label = labels[end - 1]
        if label == UNKNOWN_REGIME:
            break
        run = labels[max(0, end - CONFIRMATION_BARS):end]
        if run == (label,) * CONFIRMATION_BARS:
            return label
    return UNKNOWN_REGIME


@dataclass(frozen=True, slots=True)
class RegimeRouter:
    """Derive a fixed decision from one boundary snapshot, with no mutable replay state.

    Each replacement needs two distinct closes on its own timeframe. A confirmed
    regime therefore dwells for at least two bars before a normal replacement.
    Dislocation invalidates the previous confirmation immediately.
    """

    def route(self, inputs: StrategyEvaluationInput) -> RegimeRoute:
        try:
            daily_labels = FACTOR_REGISTRY_V1.evaluate(D1_REGIME, inputs)
            local_labels = FACTOR_REGISTRY_V1.evaluate(H4_REGIME, inputs)
        except StrategyContractError as exc:
            return RegimeRoute(inputs.cycle_ms, UNKNOWN_REGIME, UNKNOWN_REGIME,
                               NO_ELIGIBLE_STRATEGY, exc.code)
        assert isinstance(daily_labels, tuple) and isinstance(local_labels, tuple)
        daily, local = _confirmed(daily_labels), _confirmed(local_labels)
        selected = NO_ELIGIBLE_STRATEGY
        if UNKNOWN_REGIME not in (daily, local):
            if local == "COMPRESSION":
                selected = SQUEEZE_OI_SHADOW_V1
            elif local == "RANGE" or daily == "RANGE" or daily == local:
                selected = SWEEP_RECLAIM_SHADOW_V1
        if UNKNOWN_REGIME in (daily, local):
            reason = UNKNOWN_REGIME
        elif selected == NO_ELIGIBLE_STRATEGY:
            reason = "REGIME_MISMATCH"
        else:
            reason = "MATCHED_REGIME"
        return RegimeRoute(inputs.cycle_ms, daily, local, selected, reason)
