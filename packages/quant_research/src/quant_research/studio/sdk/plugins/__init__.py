"""Built-in Studio strategy family registrations and drop-in plugin discovery.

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
    def _build(name: str, panel: Any, window: Any, capital: Any, params: Any, *, symbols: Any = None) -> dict[str, Any]:
        _ = capital
        policy = build_fn(name, panel, params, start_ms=window[0], symbols=symbols)
        return {
            "decide": policy.decide,
            "safety_decide": safety_factory(terminal_buffer_ms=2 * hour_ms),
            "decision_timestamps_ms": policy.decision_timestamps(*window),
        }

    return _build


def _make_batch1_adapter(
    build_fn: Callable[..., Any],
    safety_factory: Callable[..., Any],
    hour_ms: int,
) -> Callable[..., dict[str, Any]]:
    def _build(name: str, panel: Any, window: Any, capital: Any, params: Any, *, symbols: Any = None) -> dict[str, Any]:
        _ = (capital, symbols)
        policy = build_fn(name, panel, params, start_ms=window[0])
        return {
            "decide": policy.decide,
            "safety_decide": safety_factory(terminal_buffer_ms=2 * hour_ms),
            "decision_timestamps_ms": policy.decision_timestamps(*window),
        }

    return _build


def register_builtins(
    registry: StrategyRegistry,
    *,
    pack2_catalog: tuple[str, ...],
    pack2_builder: Callable[..., dict[str, Any]],
    safety_factory: Callable[..., Any],
    hour_ms: int,
) -> None:
    """Register all 5 existing strategy families in exact backward-compatible order."""
    from ..batch1_abc import BATCH1_ABC_CATALOG, BATCH1_ABC_ROTATION, build_batch1_policy
    from ..swarm_r1 import SWARM_R1_CATALOG, SWARM_R1_NEEDS_24_CONTEXT, build_swarm_r1_policy
    from ..swarm_r2 import SWARM_R2_CATALOG, SWARM_R2_NEEDS_24_CONTEXT, build_swarm_r2_policy
    from ..swarm_r2b import SWARM_R2B_CATALOG, SWARM_R2B_NEEDS_24_CONTEXT, build_swarm_r2b_policy

    batch1_adapter = _make_batch1_adapter(build_batch1_policy, safety_factory, hour_ms)
    r1_adapter = _make_policy_adapter(build_swarm_r1_policy, safety_factory, hour_ms)
    r2_adapter = _make_policy_adapter(build_swarm_r2_policy, safety_factory, hour_ms)
    r2b_adapter = _make_policy_adapter(build_swarm_r2b_policy, safety_factory, hour_ms)

    registry.register_many(
        StrategyRegistration(name=name, builder=pack2_builder, family="reference")
        for name in pack2_catalog
    )
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=batch1_adapter,
            family="batch1_abc",
            needs_24_context=name in BATCH1_ABC_ROTATION,
            extended_panel=True,
        )
        for name in BATCH1_ABC_CATALOG
    )
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=r1_adapter,
            family="swarm_r1",
            needs_24_context=name in SWARM_R1_NEEDS_24_CONTEXT,
            extended_panel=True,
            swarm_panel=True,
            pass_raw_params=True,
        )
        for name in SWARM_R1_CATALOG
    )
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=r2_adapter,
            family="swarm_r2",
            needs_24_context=name in SWARM_R2_NEEDS_24_CONTEXT,
            extended_panel=True,
            swarm_panel=True,
            pass_raw_params=True,
        )
        for name in SWARM_R2_CATALOG
    )
    registry.register_many(
        StrategyRegistration(
            name=name,
            builder=r2b_adapter,
            family="swarm_r2b",
            needs_24_context=name in SWARM_R2B_NEEDS_24_CONTEXT,
            extended_panel=True,
            swarm_panel=True,
            pass_raw_params=True,
        )
        for name in SWARM_R2B_CATALOG
    )


def build_default_registry(
    *,
    pack2_catalog: tuple[str, ...],
    pack2_builder: Callable[..., dict[str, Any]],
    safety_factory: Callable[..., Any],
    hour_ms: int,
) -> StrategyRegistry:
    """Create the default StrategyRegistry with all builtins and discovered plugins."""
    registry = StrategyRegistry()
    register_builtins(
        registry,
        pack2_catalog=pack2_catalog,
        pack2_builder=pack2_builder,
        safety_factory=safety_factory,
        hour_ms=hour_ms,
    )
    registry.discover_plugins(__name__)
    return registry


__all__ = ["build_default_registry", "register_builtins"]
