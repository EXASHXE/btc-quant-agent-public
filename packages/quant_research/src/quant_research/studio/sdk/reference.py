"""Studio V2 strategy registry dispatcher and unconditional terminal safety exit."""

from __future__ import annotations

from typing import Any

from ...step4.lanes.common import (
    HOUR_MS,
    AsofMarketView,
    FilledAccountState,
    TargetOrderIntent,
)
from .plugins import build_default_registry


def make_terminal_safety_decide(
    terminal_buffer_ms: int = 2 * HOUR_MS,
) -> Any:
    """Unconditional safety callback ensuring clean terminal flat before authorized_end_ms."""

    def _safety(view: AsofMarketView, state: FilledAccountState) -> list[TargetOrderIntent]:
        dec_ms = int(view.decision_ms)
        if dec_ms < int(view.authorized_end_ms) - int(terminal_buffer_ms):
            return []
        intents: list[TargetOrderIntent] = []
        for sym, pos in sorted(state.positions.items()):
            if abs(pos.signed_units) <= 1e-12:
                continue
            intents.append(
                TargetOrderIntent(
                    intent_id=f"SAFETY_TERM:{state.account_id}:{sym}:{dec_ms}",
                    group_id=f"SAFETY_TERM:{dec_ms}",
                    symbol=sym,
                    target_units=0.0,
                    decision_ms=dec_ms,
                    release_ms=dec_ms,
                    reason="terminal_flat_before_authorized_end",
                    role="terminal",
                    sleeve="safety",
                    cohort_id=pos.cohort_id,
                    reduction_fraction=1.0,
                    reference_price=view.reference_prices.get(sym),
                    priority=1000.0,
                )
            )
        return intents

    return _safety


REGISTRY = build_default_registry(
    safety_factory=make_terminal_safety_decide,
    hour_ms=HOUR_MS,
)
CATALOG = REGISTRY.names()


def reference(name, panel, window, capital, params=None, *, symbols=None):
    """Dispatch any registered frozen B1 host or Studio SDK plugin policy."""
    if not REGISTRY.contains(name):
        raise ValueError(name)
    reg = REGISTRY.get(name)
    opts = params if reg.pass_raw_params else dict(params or {})
    return reg.builder(name, panel, window, capital, opts, symbols=symbols)


__all__ = ["CATALOG", "REGISTRY", "make_terminal_safety_decide", "reference"]
