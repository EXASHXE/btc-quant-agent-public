"""Causal 1D/4H routing for the S9 shadow lane."""

from dataclasses import dataclass
from types import MappingProxyType

from quant_core.strategy_contracts import StrategyContractError, StrategyEvaluationInput

from .factor_registry import D1_REGIME, FACTOR_REGISTRY_V1, H4_REGIME, UNKNOWN_REGIME

NO_ELIGIBLE_STRATEGY = "NO_ELIGIBLE_STRATEGY"
SWEEP_RECLAIM_SHADOW_V1 = "SWEEP_RECLAIM_SHADOW_V1"
SQUEEZE_OI_SHADOW_V1 = "SQUEEZE_OI_SHADOW_V1"
TREND_PULLBACK_SHADOW_V1 = "TREND_PULLBACK_SHADOW_V1"
SHADOW_STRATEGY_IDS = (SWEEP_RECLAIM_SHADOW_V1, SQUEEZE_OI_SHADOW_V1, TREND_PULLBACK_SHADOW_V1)
CONFIRMATION_BARS = 2
TRANSITION = "TRANSITION"
_OPPOSING_TRENDS = frozenset({("TREND_UP", "TREND_DOWN"), ("TREND_DOWN", "TREND_UP")})

# Keys are (1D background, 4H local). Every unlisted pair abstains.
REGIME_STRATEGY_MATRIX = MappingProxyType({
    ("TREND_UP", "TREND_UP"): TREND_PULLBACK_SHADOW_V1,
    ("TREND_DOWN", "TREND_DOWN"): TREND_PULLBACK_SHADOW_V1,
    ("TREND_UP", "RANGE"): SWEEP_RECLAIM_SHADOW_V1,
    ("TREND_DOWN", "RANGE"): SWEEP_RECLAIM_SHADOW_V1,
    ("RANGE", "RANGE"): SWEEP_RECLAIM_SHADOW_V1,
    ("RANGE", "TREND_UP"): SWEEP_RECLAIM_SHADOW_V1,
    ("RANGE", "TREND_DOWN"): SWEEP_RECLAIM_SHADOW_V1,
    ("TREND_UP", "COMPRESSION"): SQUEEZE_OI_SHADOW_V1,
    ("TREND_DOWN", "COMPRESSION"): SQUEEZE_OI_SHADOW_V1,
    ("RANGE", "COMPRESSION"): SQUEEZE_OI_SHADOW_V1,
})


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
        if UNKNOWN_REGIME in (daily, local):
            return RegimeRoute(inputs.cycle_ms, daily, local, NO_ELIGIBLE_STRATEGY, UNKNOWN_REGIME)

        latest_daily, latest_local = daily_labels[-1], local_labels[-1]
        if any(pair in _OPPOSING_TRENDS for pair in (
            (daily, local), (latest_daily, latest_local),
            (daily, latest_local), (latest_daily, local),
        )):
            return RegimeRoute(inputs.cycle_ms, daily, local, NO_ELIGIBLE_STRATEGY, TRANSITION)
        selected = REGIME_STRATEGY_MATRIX.get((daily, local), NO_ELIGIBLE_STRATEGY)
        reason = "MATCHED_REGIME" if selected != NO_ELIGIBLE_STRATEGY else TRANSITION
        return RegimeRoute(inputs.cycle_ms, daily, local, selected, reason)
