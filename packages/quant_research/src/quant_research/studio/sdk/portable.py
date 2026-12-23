"""Serializable decision kernel with fill-owned lifecycle inputs."""

from dataclasses import dataclass, field

from ...step4.lanes.common import TargetOrderIntent


@dataclass
class Portable:
    rule: object
    params: dict
    name: str
    symbol: str = "BTCUSDT"
    clock: str = "1h"
    state: dict = field(default_factory=dict)
    records: list = field(default_factory=list)
    weight_mode: bool = False
    capture: bool = False

    def __call__(self, view, account, model):
        t = view.decision_ms
        bars = view.bars_by_frame[self.clock][self.symbol].tail(self.params["lookback"] + 1)
        if bars.empty or int(bars.close_ms.iloc[-1]) != t:
            return []
        pos = account.positions.get(self.symbol)
        position = (
            None
            if pos is None
            else {
                "opened_ms": pos.continuous_exposure_start_ms,
                "units": pos.signed_units,
                "entry": pos.avg_entry_price,
            }
        )
        closes = tuple(map(float, bars.close))
        if self.weight_mode:
            w = self.rule({self.symbol: {"close": closes}})[self.symbol][-1] * 10000
            if abs(w - round(w)) > 1e-9:
                raise ValueError("weight cannot be represented in integral bp")
            target = round(w)
        else:
            target, self.state = self.rule(closes, t, position, self.state, self.params)
        if self.capture:
            self.records.append(
                {
                    "time": t,
                    "position": position,
                    "bars": bars[
                        ["open_ms", "close_ms", "open", "high", "low", "close", "volume"]
                    ].values.tolist(),
                    "target": target,
                    "state": self.state,
                }
            )
        if target is None or (target == 0 and not pos):
            return []
        price = view.reference_prices[self.symbol]
        qty = account.initial_capital_usdt * target / 10000 / price
        return [
            TargetOrderIntent(
                str(t),
                str(t),
                self.symbol,
                qty,
                t,
                t,
                "portable",
                reference_price=price,
                initial_risk_usdt=abs(qty) * price * self.params["stop_bp"] / 10000
                if qty
                else None,
                reduction_fraction=1.0 if not qty else None,
                cohort_id=pos.cohort_id if pos else None,
            )
        ]


def portable(strategy, *, symbol="BTCUSDT", lookback=24, stop_bp=None):
    """Lower a portable SDK expression to a closed rule and its canonical parameters."""
    from ...step4.workbench.composable import horizon_ms
    from . import ComposableStrategy, SystemStrategy, WeightStrategy
    from .rules import composition

    if isinstance(strategy, SystemStrategy):
        if strategy.safety_decide or strategy.refit or strategy.model_ref:
            raise ValueError("include all safety and refit semantics inside the portable rule")
        strategy = strategy.decide
    if isinstance(strategy, Portable):
        return strategy
    if not stop_bp or not 0 < stop_bp < 10000:
        raise ValueError("an explicit stop_bp is required by the V2 entry contract")
    if isinstance(strategy, ComposableStrategy):
        if (
            strategy.entry not in ("reacceleration", "pullback")
            or strategy.param_mode != "static"
            or strategy.exit != "fixed_horizon"
            or strategy.sizing != "fixed_r"
            or strategy.lookback < 2
            or strategy.direction not in ("both", "long", "short")
            or not strategy.hold_horizon
            or any(
                (
                    strategy.universe,
                    strategy.signal,
                    strategy.regime,
                    strategy.risk,
                    strategy.portfolio,
                    strategy.per_asset,
                )
            )
        ):
            raise ValueError("custom compositions must supply a self-contained portable rule")
        bp = strategy.risk_fraction * 10000
        if not bp.is_integer():
            raise ValueError("weight cannot be represented in integral bp")
        return Portable(
            composition,
            {
                "lookback": strategy.lookback,
                "stop_bp": stop_bp,
                "weight_bp": int(bp),
                "hold_ms": int(horizon_ms(strategy)),
                "entry": strategy.entry,
                "threshold": str(strategy.threshold),
                "direction": strategy.direction,
            },
            strategy.name.upper(),
            symbol,
            strategy.decision_clock,
        )
    if isinstance(strategy, WeightStrategy):
        # The callable consumes a finite causal close prefix and returns a weight per bar.
        return Portable(
            strategy.weights_fn,
            {"lookback": lookback, "stop_bp": stop_bp, "symbol": symbol},
            strategy.name.upper(),
            symbol,
            strategy.decision_clock,
            weight_mode=True,
        )
    raise TypeError("unsupported strategy")
