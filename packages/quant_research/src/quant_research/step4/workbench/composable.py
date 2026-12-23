"""Small composable strategy specifications for causal research panels."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from .panel_store import CLOCK_MS

Array = np.ndarray
EntryFn = Callable[[Mapping[str, Array], "ComposableStrategySpec"], Array]
ParamFn = Callable[[Mapping[str, Array], "ComposableStrategySpec"], Array]
SizingFn = Callable[[Mapping[str, Array], Array, "ComposableStrategySpec"], Array]


def _entry(name: str, data: Mapping[str, Array], spec: ComposableStrategySpec) -> Array:
    close = np.asarray(data["close"], dtype=float)
    if callable(spec.entry):
        return np.asarray(spec.entry(data, spec), dtype=float)
    c = pd.Series(close)
    trend = c.pct_change(spec.lookback, fill_method=None)
    r = c.pct_change(fill_method=None)
    if name == "breakout":
        hi = pd.Series(data["high"]).shift().rolling(spec.lookback).max()
        lo = pd.Series(data["low"]).shift().rolling(spec.lookback).min()
        return np.where(c > hi, c / hi - 1, np.where(c < lo, c / lo - 1, 0.0))
    if name == "pullback":
        return np.where(trend * r < 0, -r, 0.0)
    if name == "reacceleration":
        return np.where((trend * r > 0) & (r.abs() > r.shift().abs()), r, 0.0)
    raise ValueError(f"unknown entry implementation {name!r}")


def _params(data: Mapping[str, Array], signal: Array, spec: ComposableStrategySpec) -> Array:
    if callable(spec.param_mode):
        return np.asarray(spec.param_mode(data, spec), dtype=float)
    if spec.param_mode == "static":
        return np.full(signal.shape, float(spec.threshold))
    if spec.param_mode == "rolling_quantile":
        x = np.abs(np.asarray(data.get("ret_1", signal), float))
        floor = float(spec.absolute_floor or 0.0)
        q = float(spec.quantile)
        return pd.Series(x).rolling(spec.lookback).quantile(q).clip(lower=floor).to_numpy()
    if spec.param_mode == "regime_conditioned":
        return np.where(
            np.asarray(data.get("rv_24", np.zeros_like(signal)), float) > spec.regime_vol_threshold,
            spec.high_vol_threshold,
            spec.threshold,
        )
    raise ValueError(f"unknown parameter mode {spec.param_mode!r}")


@dataclass(frozen=True)
class ComposableStrategySpec:
    direction: str | Callable = "both"
    decision_clock: str = "1h"
    hold_horizon: str | int | Callable | None = "24h"
    entry: str | EntryFn = "reacceleration"
    param_mode: str | ParamFn = "static"
    exit: str | Callable[..., Any] = "fixed_horizon"
    sizing: str | SizingFn = "fixed_r"
    threshold: float = 0.0
    quantile: float = 0.8
    lookback: int = 100
    absolute_floor: float | None = None
    regime_vol_threshold: float = 0.03
    high_vol_threshold: float = 0.0
    risk_fraction: float = 0.1
    trailing: float = 0.03
    protect: float = 0.02
    vol_target: float = 0.01
    name: str = "composable"

    def __post_init__(self):
        clock = self.decision_clock
        if callable(clock):
            clock = clock(self)
        if clock.lower() not in CLOCK_MS:
            raise ValueError("unknown clock")
        object.__setattr__(self, "decision_clock", clock.lower())


@dataclass(frozen=True)
class WeightStrategy:
    weights_fn: Callable[[Mapping[str, Array]], Mapping[str, Array]]
    decision_clock: str = "1h"
    name: str = "weight_strategy"


@dataclass(frozen=True)
class SystemStrategy:
    decide: Callable[..., Any]
    safety_decide: Callable[..., Any] | None = None
    model_ref: Any = None
    weights_fn: Callable[[Mapping[str, Array]], Mapping[str, Array]] | None = None
    decision_clock: str = "1h"
    name: str = "system_strategy"
    refit: Callable[..., Any] | None = None


def weights(
    strategy: ComposableStrategySpec | WeightStrategy | SystemStrategy,
    decision: Mapping[str, Mapping[str, Array]],
) -> dict[str, Array]:
    """Return per-symbol aligned signed weights from causal dense arrays."""
    if isinstance(strategy, (WeightStrategy, SystemStrategy)):
        fn = strategy.weights_fn
        if fn is None:
            raise ValueError("SystemStrategy needs weights_fn for L2 evaluation")
        return {str(k): np.asarray(v, dtype=float) for k, v in fn(decision).items()}
    if not isinstance(strategy, ComposableStrategySpec):
        raise TypeError(
            "strategy must be a ComposableStrategySpec, WeightStrategy, or SystemStrategy"
        )
    return {
        sym: _path(strategy, decision[sym], a)
        for sym, a in entry_weights(strategy, decision).items()
    }


def entry_weights(strategy, decision):
    """Independent opening opportunities, without any simulated position history."""
    if hasattr(strategy, "opportunities"):
        return strategy.opportunities(decision)
    out: dict[str, Array] = {}
    for sym, raw in decision.items():
        data = {k: np.asarray(v) for k, v in raw.items()}
        sig = (
            _entry(strategy.entry, data, strategy)
            if isinstance(strategy.entry, str)
            else np.asarray(strategy.entry(data, strategy), float)
        )
        threshold = _params(data, sig, strategy)
        if callable(strategy.entry) and not np.isfinite(sig).all():
            raise ValueError("nonfinite entry")
        sig = np.where(np.abs(sig) >= threshold, np.sign(sig), 0.0)
        if callable(strategy.direction):
            sig = np.asarray(strategy.direction(data, sig, strategy), float)
            direction = "both"
        else:
            direction = strategy.direction.lower()
        if direction == "long":
            sig = np.maximum(sig, 0)
        elif direction == "short":
            sig = np.minimum(sig, 0)
        elif direction != "both":
            raise ValueError(f"invalid direction {strategy.direction!r}")
        if isinstance(strategy.sizing, str):
            if strategy.sizing == "fixed_r":
                scale = np.full(sig.shape, strategy.risk_fraction)
            elif strategy.sizing == "vol_target":
                scale = (
                    strategy.risk_fraction
                    * strategy.vol_target
                    / np.maximum(np.asarray(data.get("rv_24", np.ones_like(sig)), float), 1e-12)
                )
            elif strategy.sizing == "quality_weighted":
                scale = strategy.risk_fraction * np.clip(
                    np.abs(np.asarray(data.get("clv", np.ones_like(sig)), float)), 0, 1
                )
            else:
                raise ValueError(f"unknown sizing implementation {strategy.sizing!r}")
        else:
            scale = np.asarray(strategy.sizing(data, sig, strategy), float)
        candidate = sig * scale
        if np.isinf(candidate).any() or (
            callable(strategy.sizing) and not np.isfinite(candidate).all()
        ):
            raise ValueError("nonfinite sizing")
        candidate = np.nan_to_num(candidate, nan=0.0)
        out[str(sym)] = candidate
    return out


def horizon_ms(spec):
    cap = spec.hold_horizon
    if callable(cap):
        cap = cap(spec)
    if cap is not None:
        cap = (
            pd.Timedelta(cap.replace("d", "D") if isinstance(cap, str) else f"{cap}h").value
            // 1000000
        )
        if cap <= 0 or cap > 21 * 86400000 or cap % CLOCK_MS[spec.decision_clock]:
            raise ValueError("horizon must fit the decision clock and 21d limit")
    if not callable(spec.exit) and spec.exit not in (
        "fixed_horizon",
        "dynamic_protection",
        "trend_invalidation",
    ):
        raise ValueError("unknown exit")
    return cap


def exit_target(spec, data, i, pos, entry, age, px, trend, candidate, cap, best, trimmed):
    """Position and target use the same scale (L2 weight or L3 filled units)."""
    side = np.sign(pos)
    gain = (px / entry - 1) * side
    best = max(best, gain)
    if cap and age >= cap:
        pos = 0.0
    elif callable(spec.exit):
        pos = spec.exit(data, i, pos, entry, best, age)
    elif spec.exit == "trend_invalidation" and side * (px - trend) < 0:
        pos = 0.0
    elif spec.exit == "dynamic_protection":
        if best - gain >= spec.trailing or (best >= spec.protect and gain <= 0):
            pos = 0.0
        elif not trimmed and gain >= spec.protect:
            trimmed = True
            pos *= 0.5
    elif cap is None and candidate * side <= 0:
        pos = 0.0
    return pos, best, trimmed


def _path(spec, data, candidate):
    cap = horizon_ms(spec)
    result = np.zeros_like(candidate)
    if cap and spec.exit in ("fixed_horizon", "dynamic_protection"):
        # Dense, regular panel. Skip flat periods and process only reachable entries.
        times = np.asarray(data["decision_ms"])
        prices = np.asarray(data["close"])
        entries = np.flatnonzero((candidate != 0) & np.isfinite(prices))
        ends = np.searchsorted(times, times[entries] + cap)
        flat = 0
        dynamic = spec.exit == "dynamic_protection"
        for i, end in zip(entries.tolist(), ends.tolist(), strict=True):
            if i < flat:
                continue
            qty = float(candidate[i])
            if not dynamic:
                result[i:end] = qty
            else:
                entry = float(prices[i])
                side = 1 if qty > 0 else -1
                best, trimmed = 0.0, False
                result[i] = qty
                for k in range(i + 1, end):
                    gain = (float(prices[k]) / entry - 1) * side
                    best = max(best, gain)
                    if best - gain >= spec.trailing or (best >= spec.protect and gain <= 0):
                        end = k
                        break
                    if not trimmed and gain >= spec.protect:
                        qty *= 0.5
                        trimmed = True
                    result[k] = qty
            flat = end + 1
        return result
    pos = 0.0
    start, entry, best, trimmed = 0, 0.0, 0.0, False
    trend = pd.Series(data["close"]).rolling(spec.lookback).mean().to_numpy()
    for i, (t, px) in enumerate(zip(data["decision_ms"], data["close"], strict=True)):
        if pos:
            pos, best, trimmed = exit_target(
                spec, data, i, pos, entry, t - start, px, trend[i], candidate[i], cap, best, trimmed
            )
        elif candidate[i] and np.isfinite(px):
            pos = candidate[i]
            start, entry, best, trimmed = t, px, 0.0, False
        result[i] = pos
    return result
