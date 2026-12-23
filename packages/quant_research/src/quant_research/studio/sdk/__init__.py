"""Thin extensions to the shared causal workbench SDK."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace

import numpy as np

from ...step4.workbench.composable import (
    ComposableStrategySpec,
    SystemStrategy,
    WeightStrategy,
    weights,
)


@dataclass(frozen=True)
class ComposableStrategy(ComposableStrategySpec):
    universe: Callable | None = None
    signal: Callable | None = None
    regime: Callable | None = None
    portfolio: Callable | None = None
    risk: Callable | None = None
    per_asset: dict = field(default_factory=dict)

    def opportunities(self, decision):
        from ...step4.workbench.composable import entry_weights

        out = {}
        for sym, data in decision.items():
            spec = replace(self, **self.per_asset.get(sym, {}))
            cfg = ComposableStrategySpec(
                **{k: getattr(spec, k) for k in ComposableStrategySpec.__dataclass_fields__}
            )
            if spec.signal:
                cfg = replace(cfg, entry=spec.signal)
            a = entry_weights(cfg, {sym: data})[sym]
            for mask in (spec.universe, spec.regime):
                if mask:
                    a = np.where(mask(sym, data), a, 0.0)
            out[sym] = a
        for op in (self.portfolio, self.risk):
            if op:
                out = op(decision, out)
        return out


def net_sleeves(*sleeves):
    """Combine complete sleeve target vectors before sending a single account order."""
    clocks = {s.decision_clock for _, s in sleeves}
    if len(clocks) != 1:
        raise ValueError("align sleeves to one clock first")

    def targets(data):
        out = {s: np.zeros_like(row["close"], dtype=float) for s, row in data.items()}
        for budget, spec in sleeves:
            for sym, a in weights(spec, data).items():
                out[sym] += budget * a
        return out

    return WeightStrategy(targets, clocks.pop(), "netted")


__all__ = ["ComposableStrategy", "SystemStrategy", "WeightStrategy", "net_sleeves"]
