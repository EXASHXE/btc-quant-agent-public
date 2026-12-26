"""Pure-stdlib leverage validation, mark parsing, and two-phase rebalance planning."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ..execution_kernel import ZERO, EffectiveFilterSpec, floor_qty_to_grid
from ..portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LEG_LEVERAGE,
    ExecutionProfileSpecV2,
    PortfolioTargetDecisionV2,
)
from ..strategy_contracts import require_contract
from ..strategy_v2 import format_canonical_decimal, parse_strict_decimal
from .models import UnfillableSuppressedEvent, _DailyStats

Phase1Exit = tuple[str, int, Decimal, bool, EffectiveFilterSpec]
Phase2Entry = tuple[str, int, Decimal, bool, EffectiveFilterSpec, Decimal]


@dataclass(slots=True)
class RebalancePlan:
    phase1_exits: list[Phase1Exit]
    phase2_entries: list[Phase2Entry]
    filters_by_sym: dict[str, EffectiveFilterSpec]
    deadband_held: list[str]
    suppressed_events: list[UnfillableSuppressedEvent]
    faults: list[dict[str, Any]]


def validate_decision_weights(
    decision: PortfolioTargetDecisionV2,
    profile: ExecutionProfileSpecV2,
) -> tuple[dict[str, Decimal], Decimal, Decimal]:
    """Enforce zero-tolerance leg and gross leverage caps before any execution."""
    max_gross_cap = min(
        profile.max_gross_leverage,
        decision.max_gross_leverage,
        DEFAULT_MAX_GROSS_LEVERAGE,
    )
    max_leg_cap = min(
        profile.max_leg_leverage,
        decision.max_leg_leverage,
        DEFAULT_MAX_LEG_LEVERAGE,
    )
    effective_weights: dict[str, Decimal] = {}
    gross_requested = ZERO
    for sym, raw_w in sorted(decision.target_weights.items()):
        w = ZERO if (profile.btc_policy == "exclude" and sym == "BTCUSDT") else raw_w
        require_contract(abs(w) <= max_leg_cap, "LEG_LEVERAGE_CAP_BREACH", sym)
        effective_weights[sym] = w
        gross_requested += abs(w)
    require_contract(
        gross_requested <= max_gross_cap, "GROSS_LEVERAGE_CAP_BREACH", str(gross_requested)
    )
    return effective_weights, max_gross_cap, max_leg_cap


def parse_cycle_marks(
    all_symbols: list[str],
    marks: Mapping[str, Decimal | str | int],
) -> dict[str, Decimal]:
    """Parse strictly positive Decimal marks for all manifest, decision, and held symbols."""
    parsed_marks: dict[str, Decimal] = {}
    for sym in all_symbols:
        require_contract(sym in marks, "MISSING_MARK_PRICE", sym)
        px = parse_strict_decimal(marks[sym], f"marks[{sym}]", positive=True)
        assert px is not None
        parsed_marks[sym] = px
    return parsed_marks


def plan_rebalance_cycle(
    rebalancer: Any,
    *,
    decision: PortfolioTargetDecisionV2,
    all_symbols: list[str],
    effective_weights: Mapping[str, Decimal],
    parsed_marks: Mapping[str, Decimal],
    equity_before: Decimal,
    max_leg_cap: Decimal,
    max_gross_cap: Decimal,
    t_ms: int,
    daily: _DailyStats,
    resolved_filters: Mapping[str, EffectiveFilterSpec | None] | None = None,
) -> RebalancePlan:
    """Plan Phase-1 REDUCE_ONLY exits and Phase-2 ENTRY orders with zero cross-bar debt."""
    filters_lookup: Mapping[str, EffectiveFilterSpec | None] = (
        resolved_filters
        if resolved_filters is not None
        else {sym: rebalancer.filter_resolver(sym, t_ms) for sym in all_symbols}
    )
    suppressed_events: list[UnfillableSuppressedEvent] = []
    deadband_held: list[str] = []
    faults: list[dict[str, Any]] = []
    phase1_exits: list[Phase1Exit] = []
    phase2_entries: list[Phase2Entry] = []
    filters_by_sym: dict[str, EffectiveFilterSpec] = {}

    cur_gross_weight = sum(
        (
            abs(rebalancer.engine.positions.get(s, ZERO)) * parsed_marks[s] / equity_before
            for s in all_symbols
        ),
        ZERO,
    )

    for sym in all_symbols:
        ref_px = parsed_marks[sym]
        eff = filters_lookup[sym]
        cur_qty = rebalancer.engine.positions.get(sym, ZERO)
        w = effective_weights.get(sym, ZERO)

        if eff is None:
            if cur_qty != ZERO and w == ZERO:
                # F5: Never silently skip an open position targeting 0 when filter is unavailable!
                faults.append(
                    {
                        "severity": "ERROR",
                        "code": "FILTER_UNAVAILABLE_EXIT_BLOCKED",
                        "symbol": sym,
                        "target_weight": "0",
                        "remaining_qty": format_canonical_decimal(cur_qty),
                        "detail": "filter_resolver returned None for open position targeting zero",
                    }
                )
                rebalancer._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason="FILTER_UNAVAILABLE_EXIT_BLOCKED",
                        action="EXIT_BLOCKED_HOLD_PROTECTED",
                        target_weight=ZERO,
                        equity_usdt=equity_before,
                        ref_px=ref_px,
                        raw_qty=abs(cur_qty),
                        floored_qty=ZERO,
                        raw_notional_usdt=abs(cur_qty) * ref_px,
                        floored_notional_usdt=ZERO,
                        min_qty=ZERO,
                        step_size=ZERO,
                        min_notional=ZERO,
                        min_notional_buffer=rebalancer.profile.min_notional_buffer,
                        min_notional_floor_usdt=ZERO,
                    ),
                    daily,
                    suppressed_events,
                )
            elif w != ZERO:
                raw_not = abs(w) * equity_before
                rebalancer._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason="FILTER_UNAVAILABLE",
                        action="STAY_FLAT" if cur_qty == ZERO else "HOLD_EXISTING",
                        target_weight=w,
                        equity_usdt=equity_before,
                        ref_px=ref_px,
                        raw_qty=raw_not / ref_px,
                        floored_qty=ZERO,
                        raw_notional_usdt=raw_not,
                        floored_notional_usdt=ZERO,
                        min_qty=ZERO,
                        step_size=ZERO,
                        min_notional=ZERO,
                        min_notional_buffer=rebalancer.profile.min_notional_buffer,
                        min_notional_floor_usdt=ZERO,
                    ),
                    daily,
                    suppressed_events,
                )
            continue

        filters_by_sym[sym] = eff
        cur_sign = 1 if cur_qty > ZERO else (-1 if cur_qty < ZERO else 0)
        cur_weight = (cur_qty * ref_px) / equity_before

        # Case 0: Target weight is zero -> full REDUCE_ONLY close (never blocked by deadband/min_notional).
        if w == ZERO:
            if cur_qty != ZERO:
                phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
            continue

        target_sign = 1 if w > ZERO else -1
        same_dir = cur_qty != ZERO and cur_sign == target_sign
        is_flip = cur_qty != ZERO and cur_sign != target_sign

        # Deadband check for same-direction resizes (never suppresses opens, flips, or full closes;
        # never blocks risk reduction if held position exceeds max_leg_cap or portfolio exceeds max_gross_cap).
        if same_dir and abs(cur_weight) <= max_leg_cap and cur_gross_weight <= max_gross_cap:
            tol = max(
                rebalancer.profile.deadband_abs,
                rebalancer.profile.deadband_rel * abs(cur_weight),
            )
            if tol > ZERO and abs(w - cur_weight) <= tol:
                deadband_held.append(sym)
                continue

        # Compute strict ROUND_FLOOR target qty from target_weights[sym] * equity_usdt / ref_px.
        raw_target_notional = abs(w) * equity_before
        raw_target_qty = raw_target_notional / ref_px
        floored_target_abs = floor_qty_to_grid(raw_target_qty, eff.effective_grid)
        floored_target_notional = floored_target_abs * ref_px
        min_notional_floor = eff.min_notional * rebalancer.profile.min_notional_buffer

        below_min_qty = floored_target_abs < eff.min_qty or floored_target_abs <= ZERO
        below_min_notional = (
            rebalancer.profile.min_notional_aware and floored_target_notional < min_notional_floor
        )

        if below_min_qty or below_min_notional:
            reason = "BELOW_MIN_QTY" if below_min_qty else "BELOW_MIN_NOTIONAL_BUFFER"
            if is_flip:
                # Close stale opposite position via REDUCE_ONLY, suppress unfillable opposite ENTRY.
                phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
                action = "CLOSE_OPPOSITE_AND_SUPPRESS_ENTRY"
            elif cur_qty == ZERO:
                action = "STAY_FLAT"
            else:
                action = "HOLD_EXISTING"
            rebalancer._record_suppressed(
                UnfillableSuppressedEvent(
                    symbol=sym,
                    decision_ms=decision.decision_ms,
                    reason=reason,
                    action=action,
                    target_weight=w,
                    equity_usdt=equity_before,
                    ref_px=ref_px,
                    raw_qty=raw_target_qty,
                    floored_qty=floored_target_abs,
                    raw_notional_usdt=raw_target_notional,
                    floored_notional_usdt=floored_target_notional,
                    min_qty=eff.min_qty,
                    step_size=eff.lot_step,
                    min_notional=eff.min_notional,
                    min_notional_buffer=rebalancer.profile.min_notional_buffer,
                    min_notional_floor_usdt=min_notional_floor,
                ),
                daily,
                suppressed_events,
            )
            continue

        # Target is fillable on grid & above min_notional * buffer.
        if cur_qty == ZERO:
            phase2_entries.append((sym, target_sign, floored_target_abs, False, eff, w))
        elif is_flip:
            # Direction flip: REDUCE_ONLY full exit FIRST, then opposite ENTRY SECOND.
            phase1_exits.append((sym, -cur_sign, abs(cur_qty), True, eff))
            phase2_entries.append((sym, target_sign, floored_target_abs, False, eff, w))
        else:
            # Same direction resize: shrink or add.
            cur_abs = abs(cur_qty)
            if floored_target_abs < cur_abs:
                shrink_qty = floor_qty_to_grid(cur_abs - floored_target_abs, eff.effective_grid)
                if shrink_qty >= eff.min_qty:
                    is_full = shrink_qty >= cur_abs
                    phase1_exits.append(
                        (sym, -cur_sign, min(shrink_qty, cur_abs), is_full, eff)
                    )
            elif floored_target_abs > cur_abs:
                add_raw = floored_target_abs - cur_abs
                add_qty = floor_qty_to_grid(add_raw, eff.effective_grid)
                add_notional = add_qty * ref_px
                add_below_qty = add_qty < eff.min_qty or add_qty <= ZERO
                add_below_not = (
                    rebalancer.profile.min_notional_aware and add_notional < min_notional_floor
                )
                if add_below_qty or add_below_not:
                    rebalancer._record_suppressed(
                        UnfillableSuppressedEvent(
                            symbol=sym,
                            decision_ms=decision.decision_ms,
                            reason=(
                                "ADD_DELTA_BELOW_MIN_QTY"
                                if add_below_qty
                                else "ADD_DELTA_BELOW_MIN_NOTIONAL_BUFFER"
                            ),
                            action="HOLD_EXISTING",
                            target_weight=w,
                            equity_usdt=equity_before,
                            ref_px=ref_px,
                            raw_qty=add_raw,
                            floored_qty=add_qty,
                            raw_notional_usdt=add_raw * ref_px,
                            floored_notional_usdt=add_notional,
                            min_qty=eff.min_qty,
                            step_size=eff.lot_step,
                            min_notional=eff.min_notional,
                            min_notional_buffer=rebalancer.profile.min_notional_buffer,
                            min_notional_floor_usdt=min_notional_floor,
                        ),
                        daily,
                        suppressed_events,
                    )
                else:
                    phase2_entries.append((sym, target_sign, add_qty, True, eff, w))

    return RebalancePlan(
        phase1_exits=phase1_exits,
        phase2_entries=phase2_entries,
        filters_by_sym=filters_by_sym,
        deadband_held=deadband_held,
        suppressed_events=suppressed_events,
        faults=faults,
    )
