"""Built-in Studio strategy registrations and drop-in plugin discovery.

Adding a new plugin module under ``studio/sdk/plugins/<name>.py`` with a
``register(registry: StrategyRegistry) -> None`` function automatically exposes
it to ``CATALOG``, ``reference()``, and ``evaluate.py`` with zero edits to core
engine files.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..registry import StrategyRegistration, StrategyRegistry


def _make_policy_adapter(
    build_fn: Callable[..., Any],
    safety_factory: Callable[..., Any],
    hour_ms: int,
) -> Callable[..., dict[str, Any]]:
    def _build(
        name: str, panel: Any, window: Any, capital: Any, params: Any, *, symbols: Any = None
    ) -> dict[str, Any]:
        _ = capital
        policy = build_fn(name, panel, params, start_ms=window[0], symbols=symbols)
        return {
            "decide": policy.decide,
            "safety_decide": safety_factory(terminal_buffer_ms=2 * hour_ms),
            "decision_timestamps_ms": policy.decision_timestamps(*window),
        }

    return _build


def register_builtins(
    registry: StrategyRegistry,
    *,
    safety_factory: Callable[..., Any],
    hour_ms: int,
) -> None:
    """Register frozen B1 host strategies before discovering active drop-in plugins."""
    from ..swarm_directional import (
        FROZEN_B1_HOST_CATALOG,
        build_frozen_b1_host_policy,
        normalize_frozen_b1_host_params,
    )

    b1_adapter = _make_policy_adapter(build_frozen_b1_host_policy, safety_factory, hour_ms)
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=b1_adapter,
            family="frozen_b1_host",
            extended_panel=True,
            swarm_panel=True,
            pass_raw_params=True,
            normalize_params=normalize_frozen_b1_host_params,
        )
        for name in FROZEN_B1_HOST_CATALOG
    )


def build_default_registry(
    *,
    safety_factory: Callable[..., Any],
    hour_ms: int,
) -> StrategyRegistry:
    """Create the default StrategyRegistry with frozen B1 hosts and discovered plugins."""
    registry = StrategyRegistry()
    register_builtins(
        registry,
        safety_factory=safety_factory,
        hour_ms=hour_ms,
    )
    registry.discover_plugins(__name__)
    return registry


__all__ = ["build_default_registry", "register_builtins"]
