"""Pure-stdlib order execution and 3-phase rebalance cycle runners (exits, entries, stops)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from ..execution_kernel import (
    BPS_SCALE,
    ONE,
    TERMINAL_ORDER_STATES,
    ZERO,
    AccountState,
    DataDomain,
    EffectiveFilterSpec,
    IntentKind,
    OrderState,
    OrderType,
    SignalIntent,
    TimeInForce,
    exact_decimal,
    floor_qty_to_grid,
)
from ..portfolio_v2 import PortfolioTargetDecisionV2
from ..strategy_contracts import require_contract
from ..strategy_v2 import format_canonical_decimal
from .models import (
    _RISK_EPSILON,
    ProtectiveStopAction,
    RebalanceOrderRecord,
    UnfillableSuppressedEvent,
    _DailyStats,
)
from .planner import Phase1Exit, Phase2Entry


@exact_decimal
def execute_order(
    rebalancer: Any,
    *,
    phase: str,
    symbol: str,
    side: int,
    intent_kind: IntentKind,
    qty: Decimal,
    ref_px: Decimal,
    stop_px: Decimal,
    eff: EffectiveFilterSpec,
    marks: Mapping[str, Decimal],
    now_ms: int,
    signal_tag: str,
    executed_orders: list[RebalanceOrderRecord],
) -> tuple[bool, Decimal, Decimal, Decimal, str | None]:
    """Admit, submit, ACK, and book fills for one ENTRY / EXIT / FLATTEN order."""
    reduce_only = intent_kind in (
        IntentKind.EXIT,
        IntentKind.FLATTEN,
        IntentKind.EMERGENCY_REDUCE,
    )
    seq = rebalancer._next_seq()
    now_ns = rebalancer._ns(now_ms)

    if reduce_only:
        req_risk_usdt = ZERO
        intent_stop = ZERO
    else:
        # Match evaluate_order_sizing unit_risk exactly; add tiny epsilon so target_qty
        # governs raw_qty cleanly with zero Decimal division rounding drift.
        entry_px = ref_px * (ONE + Decimal(side) * rebalancer.impact_bps / BPS_SCALE)
        unit_risk = abs(entry_px - stop_px)
        require_contract(unit_risk > ZERO, "INVALID_STOP_UNIT_RISK", symbol)
        req_risk_usdt = qty * unit_risk + _RISK_EPSILON
        intent_stop = stop_px

    signal = SignalIntent(
        strategy_hash=rebalancer.manifest.spec_sha256,
        signal_id=f"{signal_tag}:{symbol}:{intent_kind.value}:{seq}",
        symbol=symbol,
        side=side,
        origin_ms=now_ms,
        feature_asof_ms=now_ms,
        decision_reference_px=ref_px,
        decision_mark=marks.get(symbol, ref_px),
        decision_mid=ref_px,
        requested_risk_usdt=req_risk_usdt,
        target_qty=qty,
        stop_px=intent_stop,
        exit_policy_id="PORTFOLIO_REBALANCE_V4",
        sizing_policy_hash=rebalancer.manifest.spec_sha256,
        intent_kind=intent_kind,
        order_type=OrderType.MARKET,
        tif=TimeInForce.IOC,
        reduce_only=reduce_only,
        data_domain=DataDomain.SYNTHETIC_EXECUTION,
        ttl_ms=None,
    )
    adm = rebalancer.engine.admit_and_reserve_order(
        signal=signal,
        filter_spec=eff,
        now_ns=now_ns,
        child_seq=seq,
        marks=marks,
        entry_impact_bps=rebalancer.impact_bps,
        entry_fee_bps=eff.taker_fee_bps,
        quantize_stop=False,
    )
    if not adm.admitted or adm.client_order_id is None or adm.order_request is None:
        return False, ZERO, ZERO, ZERO, None

    cid = adm.client_order_id
    rebalancer.engine.mark_submitted(cid, submit_ns=rebalancer._ns(now_ms))
    res = rebalancer.venue.submit_order(
        adm.order_request,
        ref_px=ref_px,
        filter_spec=eff,
        now_ms=now_ms,
    )
    if not res.accepted or res.order_state == OrderState.REJECTED:
        rebalancer.engine.on_order_reject(
            cid,
            event_ns=rebalancer._ns(now_ms),
            reason=res.reject_reason or "VENUE_REJECTED",
        )
        executed_orders.append(
            RebalanceOrderRecord(
                seq=len(executed_orders) + 1,
                phase=phase,
                symbol=symbol,
                side=side,
                intent_kind=intent_kind,
                reduce_only=reduce_only,
                client_order_id=cid,
                qty=adm.order_request.qty,
                ref_px=ref_px,
                fill_px=None,
                fee_usdt=ZERO,
                slippage_usdt=ZERO,
                stop_px=None if reduce_only else stop_px,
                order_state=OrderState.REJECTED,
            )
        )
        return False, ZERO, ZERO, ZERO, adm.intent_id

    if res.order_state == OrderState.SUBMIT_UNKNOWN:
        rebalancer.engine.on_submit_unknown(
            cid,
            event_ns=rebalancer._ns(now_ms),
            reason=res.reject_reason or "SUBMIT_UNKNOWN",
        )
        return False, ZERO, ZERO, ZERO, adm.intent_id

    ack_ns = rebalancer._ns(now_ms)
    rebalancer.engine.on_order_ack(
        cid,
        ack_ns=ack_ns,
        exchange_event_ns=res.exchange_event_ns or ack_ns,
    )

    total_fee = ZERO
    total_slippage = ZERO
    total_turnover = ZERO
    weighted_px_sum = ZERO
    total_filled = ZERO
    for fill in res.fills:
        prev_pos = rebalancer.engine.positions.get(fill.symbol, ZERO)
        recv_ns = rebalancer._ns(now_ms)
        rebalancer.engine.on_fill(fill, receive_ns=recv_ns, processing_ns=recv_ns)
        rebalancer._update_avg_entry_px(
            symbol=fill.symbol,
            prev_pos=prev_pos,
            fill_side=fill.side,
            fill_qty=fill.fill_qty,
            fill_px=fill.fill_px,
        )
        total_fee += fill.fee_usdt
        total_slippage += Decimal(side) * (fill.fill_px - ref_px) * fill.fill_qty
        total_turnover += fill.fill_qty * fill.fill_px
        weighted_px_sum += fill.fill_qty * fill.fill_px
        total_filled += fill.fill_qty

    avg_fill_px = (weighted_px_sum / total_filled) if total_filled > ZERO else None
    executed_orders.append(
        RebalanceOrderRecord(
            seq=len(executed_orders) + 1,
            phase=phase,
            symbol=symbol,
            side=side,
            intent_kind=intent_kind,
            reduce_only=reduce_only,
            client_order_id=cid,
            qty=adm.order_request.qty,
            ref_px=ref_px,
            fill_px=avg_fill_px,
            fee_usdt=total_fee,
            slippage_usdt=total_slippage,
            stop_px=None if reduce_only else stop_px,
            order_state=rebalancer.engine.orders[cid].state,
        )
    )
    return True, total_fee, total_slippage, total_turnover, adm.intent_id


def execute_phase1_exits(
    rebalancer: Any,
    *,
    phase1_exits: Sequence[Phase1Exit],
    decision: PortfolioTargetDecisionV2,
    parsed_marks: Mapping[str, Decimal],
    atr_map: Mapping[str, Decimal | None],
    t_ms: int,
    signal_tag: str,
    executed_orders: list[RebalanceOrderRecord],
    stop_actions: list[ProtectiveStopAction],
    faults: list[dict[str, Any]],
    touched_symbols: set[str],
) -> tuple[Decimal, Decimal, Decimal]:
    """Phase 1: execute all REDUCE_ONLY exits first (shrinks, full closes, flip close legs)."""
    fees = ZERO
    slippage = ZERO
    turnover = ZERO

    for sym, exit_side, exit_qty, is_full, eff in phase1_exits:
        ref_px = parsed_marks[sym]
        ok, fee_u, slip_u, turn_u, intent_id = rebalancer._execute_order(
            phase="REDUCE_ONLY_EXIT",
            symbol=sym,
            side=exit_side,
            intent_kind=IntentKind.EXIT,
            qty=exit_qty,
            ref_px=ref_px,
            stop_px=ZERO,
            eff=eff,
            marks=parsed_marks,
            now_ms=t_ms,
            signal_tag=signal_tag,
            executed_orders=executed_orders,
        )
        if not ok:
            continue
        fees += fee_u
        slippage += slip_u
        turnover += turn_u
        touched_symbols.add(sym)
        rem_pos = rebalancer.engine.positions.get(sym, ZERO)
        open_exits = rebalancer._open_exit_order_ids(sym)
        if rem_pos == ZERO:
            # Cancel obsolete protective stop now that position is flat.
            e_fee, e_slip, e_turn = rebalancer._sync_protective_stop(
                symbol=sym,
                ref_px=ref_px,
                eff=eff,
                stop_px=ZERO,
                marks=parsed_marks,
                now_ms=t_ms,
                signal_tag=signal_tag,
                stop_actions=stop_actions,
                parent_intent_id=intent_id,
                executed_orders=executed_orders,
                faults=faults,
            )
            fees += e_fee
            slippage += e_slip
            turnover += e_turn
            if is_full and open_exits:
                faults.append(
                    {
                        "severity": "WARNING",
                        "code": "FLATTEN_INCOMPLETE",
                        "symbol": sym,
                        "remaining_qty": "0",
                        "open_exit_order_ids": list(open_exits),
                        "detail": "OPEN_EXIT_ORDERS_PENDING",
                    }
                )
        else:
            if is_full:
                faults.append(
                    {
                        "severity": "WARNING",
                        "code": "PARTIAL_EXIT",
                        "symbol": sym,
                        "remaining_qty": format_canonical_decimal(rem_pos),
                        "open_exit_order_ids": list(open_exits),
                        "detail": "FLATTEN_INCOMPLETE",
                    }
                )
            # Partial shrink: preserve existing stop (tighten only on liq-safety cap violation).
            rem_side = 1 if rem_pos > ZERO else -1
            cur_nav = rebalancer.engine.marked_nav(parsed_marks)
            leg_lev = (abs(rem_pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
            old_cid = rebalancer._active_stop_order_id(sym)
            old_stop = rebalancer.engine.orders[old_cid].stop_px if old_cid else None
            new_stop = rebalancer._compute_target_stop(
                symbol=sym,
                side=rem_side,
                ref_px=ref_px,
                eff=eff,
                atr_24h=atr_map.get(sym),
                leverage=max(ONE, leg_lev),
                decision_stop=decision.catastrophe_stops.get(sym),
                existing_stop=old_stop,
            )
            e_fee, e_slip, e_turn = rebalancer._sync_protective_stop(
                symbol=sym,
                ref_px=ref_px,
                eff=eff,
                stop_px=new_stop,
                marks=parsed_marks,
                now_ms=t_ms,
                signal_tag=signal_tag,
                stop_actions=stop_actions,
                parent_intent_id=intent_id,
                executed_orders=executed_orders,
                faults=faults,
            )
            fees += e_fee
            slippage += e_slip
            turnover += e_turn

    return fees, slippage, turnover


def execute_phase2_entries(
    rebalancer: Any,
    *,
    phase2_entries: Sequence[Phase2Entry],
    decision: PortfolioTargetDecisionV2,
    parsed_marks: Mapping[str, Decimal],
    atr_map: Mapping[str, Decimal | None],
    max_leg_cap: Decimal,
    max_gross_cap: Decimal,
    t_ms: int,
    signal_tag: str,
    daily: _DailyStats,
    executed_orders: list[RebalanceOrderRecord],
    stop_actions: list[ProtectiveStopAction],
    suppressed_events: list[UnfillableSuppressedEvent],
    faults: list[dict[str, Any]],
    touched_symbols: set[str],
) -> tuple[Decimal, Decimal, Decimal]:
    """Phase 2: execute entries/additions with zero-tolerance leverage caps and EXEC-05 SL."""
    fees = ZERO
    slippage = ZERO
    turnover = ZERO

    # Pre-estimate conservative total Phase-2 fee+slippage drag so post-fill realized leg and
    # gross leverage NEVER breach <=0.95 / <=1.85 even after taker fees reduce NAV.
    remaining_cost_by_idx: list[Decimal] = []
    for sym, _entry_side, req_qty, _is_add, eff, _target_w in phase2_entries:
        cost_rate = (eff.taker_fee_bps + rebalancer.impact_bps) / BPS_SCALE
        remaining_cost_by_idx.append(req_qty * parsed_marks[sym] * cost_rate)

    for idx_p2, (sym, entry_side, req_qty, _is_add, eff, target_w) in enumerate(phase2_entries):
        if (
            rebalancer.engine.account_state
            in (AccountState.HALTED, AccountState.REDUCE_ONLY, AccountState.DISABLED)
            or rebalancer.engine.has_uncovered_protection()
        ):
            break
        ref_px = parsed_marks[sym]
        cur_nav = rebalancer.engine.marked_nav(parsed_marks)
        if cur_nav <= ZERO:
            break

        # Fail closed on direction flip if Phase-1 REDUCE_ONLY_EXIT did not flatten the opposite leg.
        cur_pos = rebalancer.engine.positions.get(sym, ZERO)
        if cur_pos != ZERO and (
            (cur_pos > ZERO and entry_side < 0) or (cur_pos < ZERO and entry_side > 0)
        ):
            min_notional_floor = eff.min_notional * rebalancer.profile.min_notional_buffer
            rebalancer._record_suppressed(
                UnfillableSuppressedEvent(
                    symbol=sym,
                    decision_ms=decision.decision_ms,
                    reason="OPPOSITE_POSITION_NOT_FLAT",
                    action="SUPPRESSED_OPPOSITE_EXIT_INCOMPLETE",
                    target_weight=target_w,
                    equity_usdt=cur_nav,
                    ref_px=ref_px,
                    raw_qty=req_qty,
                    floored_qty=ZERO,
                    raw_notional_usdt=req_qty * ref_px,
                    floored_notional_usdt=ZERO,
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

        # Fail closed if a stale opposite-direction protective stop failed to cancel after close.
        if cur_pos == ZERO:
            stale_opposite_stop = any(
                (ord_obj := rebalancer.engine.orders.get(cid)) is not None
                and ord_obj.state not in TERMINAL_ORDER_STATES
                and ord_obj.side == entry_side
                for cid in rebalancer.engine.active_protection_by_symbol.get(sym, ())
            )
            if stale_opposite_stop:
                min_notional_floor = eff.min_notional * rebalancer.profile.min_notional_buffer
                rebalancer._record_suppressed(
                    UnfillableSuppressedEvent(
                        symbol=sym,
                        decision_ms=decision.decision_ms,
                        reason="STALE_OPPOSITE_STOP_PENDING_CANCEL",
                        action="SUPPRESSED_STALE_OPPOSITE_STOP",
                        target_weight=target_w,
                        equity_usdt=cur_nav,
                        ref_px=ref_px,
                        raw_qty=req_qty,
                        floored_qty=ZERO,
                        raw_notional_usdt=req_qty * ref_px,
                        floored_notional_usdt=ZERO,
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

        # Reserve estimated execution cost of this and remaining Phase-2 entries from NAV denominator.
        rem_cost = sum(remaining_cost_by_idx[idx_p2:], ZERO)
        eff_nav = cur_nav - rem_cost
        if eff_nav <= ZERO:
            break

        # Enforce zero-tolerance leg (<=0.95) and gross (<=1.85) leverage caps against post-cost NAV.
        held_notional = sum(
            (abs(q) * parsed_marks[s] for s, q in rebalancer.engine.positions.items() if q != ZERO),
            ZERO,
        )
        cur_sym_notional = abs(cur_pos) * ref_px
        max_add_notional_leg = max(ZERO, max_leg_cap * eff_nav - cur_sym_notional)
        max_add_notional_gross = max(ZERO, max_gross_cap * eff_nav - held_notional)
        max_add_notional = min(max_add_notional_leg, max_add_notional_gross)
        cap_qty = floor_qty_to_grid(max_add_notional / ref_px, eff.effective_grid)
        entry_qty = min(req_qty, cap_qty)
        min_notional_floor = eff.min_notional * rebalancer.profile.min_notional_buffer

        if entry_qty < eff.min_qty or (
            rebalancer.profile.min_notional_aware and entry_qty * ref_px < min_notional_floor
        ):
            rebalancer._record_suppressed(
                UnfillableSuppressedEvent(
                    symbol=sym,
                    decision_ms=decision.decision_ms,
                    reason=(
                        "LEVERAGE_CAP_TRIMMED_BELOW_MIN_FLOOR"
                        if cap_qty < req_qty
                        else "BELOW_MIN_NOTIONAL_BUFFER"
                    ),
                    action="SUPPRESSED_AT_ENTRY_PHASE",
                    target_weight=target_w,
                    equity_usdt=cur_nav,
                    ref_px=ref_px,
                    raw_qty=req_qty,
                    floored_qty=entry_qty,
                    raw_notional_usdt=req_qty * ref_px,
                    floored_notional_usdt=entry_qty * ref_px,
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

        old_cid = rebalancer._active_stop_order_id(sym) if cur_pos != ZERO else None
        old_stop = rebalancer.engine.orders[old_cid].stop_px if old_cid else None
        proj_leg_lev = (cur_sym_notional + entry_qty * ref_px) / cur_nav
        entry_px_est = ref_px * (ONE + Decimal(entry_side) * rebalancer.impact_bps / BPS_SCALE)
        if cur_pos != ZERO:
            cur_avg = rebalancer._avg_entry_px.get(sym) or ref_px
            proj_avg_entry = (abs(cur_pos) * cur_avg + entry_qty * entry_px_est) / (
                abs(cur_pos) + entry_qty
            )
        else:
            proj_avg_entry = entry_px_est
        stop_px = rebalancer._compute_target_stop(
            symbol=sym,
            side=entry_side,
            ref_px=ref_px,
            eff=eff,
            atr_24h=atr_map.get(sym),
            leverage=max(ONE, proj_leg_lev),
            decision_stop=decision.catastrophe_stops.get(sym),
            existing_stop=old_stop,
            projected_avg_entry_px=proj_avg_entry,
        )
        if cur_pos == ZERO:
            violates_init, init_cap = rebalancer._stop_violates_liquidation_cap(
                side=entry_side,
                stop_px=stop_px,
                avg_entry_px=entry_px_est,
                leverage=max(ONE, proj_leg_lev),
                eff=eff,
            )
            if violates_init:
                stop_px = max(stop_px, init_cap) if entry_side == 1 else min(stop_px, init_cap)
        # Protective sanity: stop must lie strictly on the protective side of reference/entry price.
        if (ref_px - stop_px) * entry_side <= ZERO or (entry_px_est - stop_px) * entry_side <= ZERO:
            continue

        ok, fee_u, slip_u, turn_u, intent_id = rebalancer._execute_order(
            phase="ENTRY",
            symbol=sym,
            side=entry_side,
            intent_kind=IntentKind.ENTRY,
            qty=entry_qty,
            ref_px=ref_px,
            stop_px=stop_px,
            eff=eff,
            marks=parsed_marks,
            now_ms=t_ms,
            signal_tag=signal_tag,
            executed_orders=executed_orders,
        )
        if ok:
            fees += fee_u
            slippage += slip_u
            turnover += turn_u
            touched_symbols.add(sym)
            # EXEC-05: Immediately place or atomically replace confirmed PROTECTIVE_STOP
            # covering full net position BEFORE admitting any subsequent symbol's ENTRY.
            e_fee, e_slip, e_turn = rebalancer._sync_protective_stop(
                symbol=sym,
                ref_px=ref_px,
                eff=eff,
                stop_px=stop_px,
                marks=parsed_marks,
                now_ms=t_ms,
                signal_tag=signal_tag,
                stop_actions=stop_actions,
                parent_intent_id=intent_id,
                executed_orders=executed_orders,
                faults=faults,
            )
            fees += e_fee
            slippage += e_slip
            turnover += e_turn

    return fees, slippage, turnover


def maintain_unchanged_stops(
    rebalancer: Any,
    *,
    all_symbols: Sequence[str],
    touched_symbols: set[str],
    filters_by_sym: Mapping[str, EffectiveFilterSpec],
    decision: PortfolioTargetDecisionV2,
    parsed_marks: Mapping[str, Decimal],
    atr_map: Mapping[str, Decimal | None],
    t_ms: int,
    signal_tag: str,
    executed_orders: list[RebalanceOrderRecord],
    stop_actions: list[ProtectiveStopAction],
    faults: list[dict[str, Any]],
) -> tuple[Decimal, Decimal, Decimal]:
    """Phase 3: F1 non-ratcheting protective stop maintenance on untouched open positions."""
    fees = ZERO
    slippage = ZERO
    turnover = ZERO

    for sym in all_symbols:
        if sym in touched_symbols:
            continue
        pos = rebalancer.engine.positions.get(sym, ZERO)
        if pos == ZERO:
            if rebalancer._active_stop_order_id(sym) is not None and sym in filters_by_sym:
                e_fee, e_slip, e_turn = rebalancer._sync_protective_stop(
                    symbol=sym,
                    ref_px=parsed_marks[sym],
                    eff=filters_by_sym[sym],
                    stop_px=ZERO,
                    marks=parsed_marks,
                    now_ms=t_ms,
                    signal_tag=signal_tag,
                    stop_actions=stop_actions,
                    executed_orders=executed_orders,
                    faults=faults,
                )
                fees += e_fee
                slippage += e_slip
                turnover += e_turn
            continue
        eff = filters_by_sym.get(sym)
        if eff is None:
            continue
        ref_px = parsed_marks[sym]
        pos_side = 1 if pos > ZERO else -1
        cur_nav = rebalancer.engine.marked_nav(parsed_marks)
        leg_lev = (abs(pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
        old_cid = rebalancer._active_stop_order_id(sym)
        old_stop = rebalancer.engine.orders[old_cid].stop_px if old_cid else None
        uncovered_now = rebalancer.engine.uncovered_protection_qty(sym)
        avg_entry = rebalancer._avg_entry_px.get(sym) or ref_px

        if old_cid is not None and old_stop is not None:
            violates_liq, cap_stop = rebalancer._stop_violates_liquidation_cap(
                side=pos_side,
                stop_px=old_stop,
                avg_entry_px=avg_entry,
                leverage=max(ONE, leg_lev),
                eff=eff,
            )
            if uncovered_now == ZERO and not violates_liq:
                # F1: Retain confirmed full-coverage stop untouched (zero hourly ratcheting!).
                rebalancer._active_stop_px[sym] = old_stop
                stop_actions.append(
                    ProtectiveStopAction(
                        symbol=sym,
                        action="RETAINED",
                        new_client_order_id=None,
                        old_client_order_id=old_cid,
                        stop_px=old_stop,
                        qty=abs(pos),
                        uncovered_qty_after=ZERO,
                        detail="EXISTING_STOP_RETAINED_NON_RATCHETING",
                    )
                )
                continue
            target_stop = (
                (max(old_stop, cap_stop) if pos_side == 1 else min(old_stop, cap_stop))
                if violates_liq
                else old_stop
            )
        else:
            target_stop = rebalancer._compute_target_stop(
                symbol=sym,
                side=pos_side,
                ref_px=ref_px,
                eff=eff,
                atr_24h=atr_map.get(sym),
                leverage=max(ONE, leg_lev),
                decision_stop=decision.catastrophe_stops.get(sym),
                existing_stop=old_stop,
            )

        if (ref_px - target_stop) * pos_side > ZERO or uncovered_now > ZERO:
            e_fee, e_slip, e_turn = rebalancer._sync_protective_stop(
                symbol=sym,
                ref_px=ref_px,
                eff=eff,
                stop_px=target_stop,
                marks=parsed_marks,
                now_ms=t_ms,
                signal_tag=signal_tag,
                stop_actions=stop_actions,
                executed_orders=executed_orders,
                faults=faults,
            )
            fees += e_fee
            slippage += e_slip
            turnover += e_turn

    return fees, slippage, turnover
