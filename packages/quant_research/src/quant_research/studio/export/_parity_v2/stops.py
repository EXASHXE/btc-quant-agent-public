"""Continuous-episode weighted-average-entry & non-loosening catastrophe stop state machine (F1)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from quant_core.portfolio_v2 import CatastropheStopSpecV2


@dataclass
class AnchoredStopEpisodeState:
    """Continuous-episode weighted-avg-entry & non-loosening catastrophe stop state (F1)."""

    prev_weight: Decimal = Decimal("0")
    prev_qty: Decimal = Decimal("0")
    entry_px: Decimal | None = None
    anchored_stop_px: Decimal | None = None


def advance_anchored_episode_stop(
    state: AnchoredStopEpisodeState,
    *,
    weight: Decimal,
    ref_px: Decimal,
    leverage: Decimal,
    catastrophe_stop: CatastropheStopSpecV2,
    entry_stop_override: Decimal | None = None,
    atr_24h: Decimal | None = None,
) -> tuple[Decimal | None, Decimal | None, bool]:
    """Update continuous-episode anchored non-loosening stop for one symbol bar.

    - Opens at entry (or sign flip) using ``entry_stop_override`` (or ``catastrophe_stop.compute_stop_price``).
    - Holds without artificial hourly trailing/tightening toward current market price.
    - Updates weighted-average entry on same-side adds and tightens ONLY when the
      weighted-avg-entry liquidation safety cap requires tightening (never loosens).

    Returns ``(entry_px, anchored_stop_px, opened_new_episode)``.
    """
    if weight == Decimal("0"):
        state.prev_weight = Decimal("0")
        state.prev_qty = Decimal("0")
        state.entry_px = None
        state.anchored_stop_px = None
        return None, None, False

    side = 1 if weight > Decimal("0") else -1
    eff_lev = max(Decimal("1"), leverage)
    qty = abs(weight) / ref_px
    same_side = (state.prev_weight > Decimal("0") and side == 1) or (
        state.prev_weight < Decimal("0") and side == -1
    )

    opened_new = False
    if not same_side or state.entry_px is None or state.anchored_stop_px is None:
        state.entry_px = ref_px
        state.prev_qty = qty
        state.anchored_stop_px = (
            entry_stop_override
            if entry_stop_override is not None
            else catastrophe_stop.compute_stop_price(
                side=side,
                reference_px=ref_px,
                atr_24h=atr_24h,
                leverage=eff_lev,
            )
        )
        opened_new = True
    else:
        if qty > state.prev_qty:
            state.entry_px = (
                state.prev_qty * state.entry_px + (qty - state.prev_qty) * ref_px
            ) / qty
        state.prev_qty = qty
        entry_cap_stop = catastrophe_stop.compute_stop_price(
            side=side,
            reference_px=state.entry_px,
            atr_24h=None,
            leverage=eff_lev,
        )
        if side == 1:
            state.anchored_stop_px = max(state.anchored_stop_px, entry_cap_stop)
        else:
            state.anchored_stop_px = min(state.anchored_stop_px, entry_cap_stop)

    state.prev_weight = weight
    return state.entry_px, state.anchored_stop_px, opened_new
