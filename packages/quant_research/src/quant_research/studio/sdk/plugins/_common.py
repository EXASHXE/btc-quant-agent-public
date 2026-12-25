"""Shared validation, policy-adapter, and registration helpers for Studio SDK plugins.

CRITICAL (F12 circular-import immunity):
This module MUST NOT import ``..reference`` at module top level. The policy
adapter imports ``make_terminal_safety_decide`` lazily on invocation so that
importing any plugin module before ``quant_research.studio.sdk.reference`` never
triggers a re-entrant circular import during ``StrategyRegistry.discover_plugins``.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ...data.exogenous import HOUR_MS
from ..causal_panel import CausalMatrixPanel
from ..registry import StrategyRegistration, StrategyRegistry


def finite_float(key: str, value: Any) -> float:
    """Validate that ``value`` is a strict finite Python int/float (rejecting bools/NaN/Inf)."""
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{key} must be a finite number, got {value!r}")
    return float(value)


def normalize_exogenous_opts(opts: dict[str, Any], *, for_ledger: bool = False) -> None:
    """Validate optional ``exogenous_root`` and ``exogenous_data`` in-place on ``opts``."""
    if opts.get("exogenous_root") is not None:
        if not isinstance(opts["exogenous_root"], (str, Path)) or not str(opts["exogenous_root"]):
            raise ValueError("exogenous_root must be a non-empty path")
        opts["exogenous_root"] = str(opts["exogenous_root"])
    data = opts.get("exogenous_data")
    if data is not None and (
        not isinstance(data, dict)
        or any(not isinstance(k, str) or not isinstance(v, pd.DataFrame) for k, v in data.items())
    ):
        raise ValueError("exogenous_data must map series names to DataFrames")
    if for_ledger:
        opts.pop("exogenous_data", None)


def validate_declared_symbols(
    strategy_name: str,
    declared_symbols: Iterable[str],
    symbols: tuple[str, ...] | list[str] | None,
) -> None:
    """Fail closed before weight computation if declared legs exceed the admitted universe."""
    if symbols is not None:
        declared_outside = sorted(set(declared_symbols).difference(symbols))
        if declared_outside:
            raise ValueError(
                f"{strategy_name} declared target(s) outside execution universe: {declared_outside}"
            )


def validate_active_symbols(
    strategy_name: str,
    c: CausalMatrixPanel,
    weights: np.ndarray,
    symbols: tuple[str, ...] | list[str] | None,
) -> None:
    """Fail closed after weight computation if any non-zero target lies outside admitted symbols."""
    if symbols is not None:
        active = {c.symbols[j] for j in np.flatnonzero(np.any(weights != 0, axis=0))}
        outside = active.difference(symbols)
        if outside:
            raise ValueError(
                f"{strategy_name} targets outside execution universe: {sorted(outside)}"
            )


def make_plugin_policy_adapter(
    build_policy_fn: Callable[..., Any],
    *,
    pass_capital: bool = False,
    terminal_buffer_hours: int = 2,
) -> Callable[..., dict[str, Any]]:
    """Return a ``StrategyRegistry`` builder wrapping ``build_policy_fn`` with lazy safety import."""

    def _policy_adapter(
        name: str,
        panel: Any,
        window: Any,
        capital: Any,
        params: Any,
        *,
        symbols: Any = None,
    ) -> dict[str, Any]:
        # Lazy import preserves F12 circular-import order independence across all SDK plugins.
        from ..reference import make_terminal_safety_decide

        if pass_capital:
            policy = build_policy_fn(
                name,
                panel,
                params,
                start_ms=window[0],
                symbols=symbols,
                capital_usdt=float(capital) if capital is not None else None,
            )
        else:
            _ = capital
            policy = build_policy_fn(
                name,
                panel,
                params,
                start_ms=window[0],
                symbols=symbols,
            )
        return {
            "decide": policy.decide,
            "safety_decide": make_terminal_safety_decide(
                terminal_buffer_ms=terminal_buffer_hours * HOUR_MS
            ),
            "decision_timestamps_ms": policy.decision_timestamps(*window),
        }

    return _policy_adapter


def register_plugin_catalog(
    registry: StrategyRegistry,
    *,
    catalog: Iterable[str],
    builder: Callable[..., dict[str, Any]],
    family: str,
    normalize_params: Callable[..., dict[str, Any]],
    needs_24_context: bool = False,
    extended_panel: bool = True,
    swarm_panel: bool = True,
    pass_raw_params: bool = True,
) -> None:
    """Register all strategies in ``catalog`` into ``registry`` with uniform plugin flags."""
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=builder,
            family=family,
            needs_24_context=needs_24_context,
            extended_panel=extended_panel,
            swarm_panel=swarm_panel,
            pass_raw_params=pass_raw_params,
            normalize_params=normalize_params,
        )
        for name in catalog
    )


__all__ = [
    "finite_float",
    "make_plugin_policy_adapter",
    "normalize_exogenous_opts",
    "register_plugin_catalog",
    "validate_active_symbols",
    "validate_declared_symbols",
]
