"""EXEC-08 restart recovery, observed-snapshot translation, manual-halt clearing, and F5 flatten verification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from quant_core.execution_kernel import (
    NS_PER_MS,
    TERMINAL_ORDER_STATES,
    ZERO,
    AccountState,
    DataDomain,
    IntentKind,
    LiquidityRole,
    ObservedAccountSnapshot,
    ObservedFillRecord,
    ObservedFundingRecord,
    ObservedOrderSnapshot,
    OrderState,
    OrderType,
    RecoveryResult,
    RiskLockKind,
    RiskStateEvent,
    SignalIntent,
    TimeInForce,
)
from quant_core.portfolio_rebalancer import FlattenResult, SimulatedTakerVenue
from quant_transport.trade_routes import TradeOrderRequestV1, TradeOrderState

from ..execution_store import ExecutionReader
from ..pilot1 import observed_paper_snapshot
from ..push.notifier import Severity
from ..schemas import amount

if TYPE_CHECKING:
    from .runtime import ExecutionWorker


def build_observed_snapshot(worker: ExecutionWorker, checkpoint_ns: int) -> ObservedAccountSnapshot:
    """Translate FixtureExchange authoritative state into ObservedAccountSnapshot for EXEC-08."""
    if worker.pilot_enabled or worker.portfolio_enabled:
        row = ExecutionReader(worker.config.execution_db).read_worker_state()
        if row:
            worker._engine.last_marks.update(
                {p["symbol"]: Decimal(p["mark_price"]) for p in row["positions"]}
            )
            return observed_paper_snapshot(row, checkpoint_ns)
    assert worker.fixture is not None
    positions: dict[str, Decimal] = {}
    for (sym, _pos_side), qty in worker.fixture.positions().items():
        positions[sym] = positions.get(sym, ZERO) + qty

    open_orders: list[ObservedOrderSnapshot] = []
    for rec in worker.fixture.open_order_records():
        cid = str(rec["client_order_id"])
        meta = worker._order_meta.get(cid, {})
        local_ord = worker._engine.orders.get(cid)
        default_ikind = (
            local_ord.intent_kind.value if local_ord is not None else IntentKind.ENTRY.value
        )
        k_state = OrderState(str(rec["kernel_state"]))
        if rec["is_algo"]:
            otype = (
                OrderType.STOP_MARKET
                if rec["order_type"] == "STOP_MARKET"
                else OrderType.STOP_LIMIT
            )
            ikind = IntentKind.PROTECTIVE_STOP
        elif rec["order_type"] == "MARKET":
            otype = OrderType.MARKET
            ikind = IntentKind(meta.get("intent_kind", default_ikind))
        elif rec["time_in_force"] == "GTX":
            otype = OrderType.LIMIT_POST_ONLY
            ikind = IntentKind(meta.get("intent_kind", default_ikind))
        else:
            otype = OrderType.LIMIT
            ikind = IntentKind(meta.get("intent_kind", default_ikind))
        open_orders.append(
            ObservedOrderSnapshot(
                client_order_id=cid,
                symbol=str(rec["symbol"]),
                side=1 if rec["side"] == "BUY" else -1,
                order_state=k_state,
                original_qty=rec["quantity"],  # type: ignore[arg-type]
                cumulative_filled_qty=rec["executed_qty"],  # type: ignore[arg-type]
                remaining_qty=rec["remaining_qty"],  # type: ignore[arg-type]
                order_px=rec["price"],  # type: ignore[arg-type]
                reduce_only=bool(rec["reduce_only"]),
                intent_kind=ikind,
                exchange_event_ns=checkpoint_ns,
                order_type=otype,
                stop_px=rec["stop_price"],  # type: ignore[arg-type]
            )
        )

    fills: list[ObservedFillRecord] = []
    for fl in worker.fixture.fills():
        fill_ns = fl.fill_ms * NS_PER_MS if fl.fill_ms > 0 else checkpoint_ns
        fills.append(
            ObservedFillRecord(
                fill_id=fl.fill_id,
                client_order_id=fl.client_order_id,
                symbol=fl.symbol,
                side=1 if fl.side == "BUY" else -1,
                fill_ns=fill_ns,
                fill_px=fl.price,
                fill_qty=fl.quantity,
                aggressor_side=1 if fl.side == "BUY" else -1,
                liquidity_role=(
                    LiquidityRole.MAKER if fl.liquidity_role == "MAKER" else LiquidityRole.TAKER
                ),
                fee_amount=fl.fee_usdt,
                fee_asset="USDT",
                fee_usdt=fl.fee_usdt,
                arrival_mid=fl.price,
                reference_px=fl.price,
                exchange_event_ns=fill_ns,
                receive_ns=fill_ns,
            )
        )

    fundings: list[ObservedFundingRecord] = []
    for fn in worker.fixture.funding_settlements():
        s_ns = fn.settlement_ms * NS_PER_MS
        fundings.append(
            ObservedFundingRecord(
                settlement_id=fn.settlement_id,
                symbol=fn.symbol,
                settlement_ns=s_ns,
                signed_position_qty=fn.signed_position_qty,
                funding_rate=fn.funding_rate,
                mark_px=fn.mark_price,
                mark_available_ns=s_ns,
                observed_funding=fn.cashflow_usdt,
            )
        )

    return ObservedAccountSnapshot(
        checkpoint_ns=checkpoint_ns,
        connection_epoch=worker.fixture.connection_epoch,
        cash=worker.fixture.cash,
        total_fees_usdt=worker.fixture.total_fees_usdt,
        positions=positions,
        open_orders=tuple(open_orders),
        fills=tuple(fills),
        funding_settlements=tuple(fundings),
    )


def bootstrap_or_recover(
    worker: ExecutionWorker,
    *,
    persist: bool = True,
    allow_recovery: bool = False,
    record_portfolio_restart: bool = True,
) -> RecoveryResult:
    """Run initial bootstrap or full EXEC-08 restart recovery on worker engine."""
    now_ns = worker._now_ns()
    has_history = bool(
        worker._engine.ledger.intent_events
        or worker._engine.ledger.order_events
        or worker._engine.ledger.fill_events
        or worker._engine.ledger.risk_state_events
        or worker._engine.ledger.reconciliation_events
    )
    if has_history:
        worker._engine._rebuild_state_from_ledger()
        # Restore monotonic event counter above all persisted ledger event IDs so post-restart
        # events never collide with prior SQLite primary keys (INSERT OR IGNORE).
        max_counter = max(
            worker._engine._event_counter,
            len(worker._engine.ledger.order_events)
            + len(worker._engine.ledger.reconciliation_events)
            + len(worker._engine.ledger.risk_state_events),
        )
        for eid in (
            [e.event_id for e in worker._engine.ledger.order_events]
            + [e.reconcile_id for e in worker._engine.ledger.reconciliation_events]
            + [e.event_id for e in worker._engine.ledger.risk_state_events]
        ):
            tail = eid.rsplit("_", 1)[-1]
            if tail.isdigit():
                max_counter = max(max_counter, int(tail))
        worker._engine._event_counter = max_counter
        # Reconcile durable owner manual Kill Switch disarm events (never clears integrity/durability halts).
        manual_ks_armed = False
        for rse in worker._engine.ledger.risk_state_events:
            if rse.lock_name != "MANUAL_KILL_SWITCH":
                continue
            if rse.event_kind == "STICKY_HALT_SET":
                manual_ks_armed = True
            elif rse.event_kind == "MANUAL_KILL_SWITCH_DISARMED":
                manual_ks_armed = False
        if not manual_ks_armed:
            worker._engine.sticky_halt_reasons.discard("MANUAL_KILL_SWITCH")
        worker._engine._invalidate_unsubmitted_entry_reservations(
            reason="PROCESS_RESTART_EXPIRED", all_intents=True
        )
        worker._engine._escalate_inflight_submitted_orders_in_memory(
            reason="RESTART_IN_FLIGHT_UNCONFIRMED"
        )
        worker._engine.connection_known = False
        worker._engine.unresolved_reconciliation = True
        if worker._engine.account_state == AccountState.DISABLED:
            worker._engine._transition_account(AccountState.BOOTSTRAP, reason="RESTART_FROM_SQLITE")
        if worker._engine.sticky_halt_reasons:
            if worker._engine.account_state != AccountState.HALTED:
                worker._engine._transition_account(
                    AccountState.HALTED, reason="RESTORED_STICKY_HALT"
                )
        elif worker._engine.account_state == AccountState.BOOTSTRAP:
            worker._engine._transition_account(
                AccountState.RECOVERY_REQUIRED, reason="PENDING_EXEC08_RECOVERY"
            )
    if worker.live:
        return worker.live._recover(allow_recovery=allow_recovery)
    if has_history:
        observed = worker._build_observed_snapshot(now_ns)
        res = worker._engine.run_restart_recovery(observed)
        if worker.portfolio_enabled and worker.rebalancer is not None:
            if record_portfolio_restart:
                worker.rebalancer.record_restart(worker.now())
            worker.rebalancer.child_seq = max(
                worker.rebalancer.child_seq,
                max((o.child_seq for o in worker._engine.orders.values()), default=0),
            )
            if isinstance(worker.rebalancer.venue, SimulatedTakerVenue):
                worker.rebalancer.venue.sync_from_engine(worker._engine)
    else:
        observed = worker._build_observed_snapshot(now_ns)
        res = worker._engine.bootstrap_and_reconcile(
            checkpoint_ns=now_ns,
            observed_snapshot=observed,
        )
        if (
            worker.portfolio_enabled
            and worker.rebalancer is not None
            and isinstance(worker.rebalancer.venue, SimulatedTakerVenue)
        ):
            worker.rebalancer.venue.sync_from_engine(worker._engine)
    worker._sync_kill_switch_and_daily_loss()
    if persist:
        worker._persist_snapshot(
            allow_recovery=allow_recovery,
            transition_overdue_before_ms=worker.now(),
        )
    return res


def clear_manual_halt(
    worker: ExecutionWorker, now_ns: int, reason: str, command_id: str
) -> None:
    """Explicit owner disarm: clear manual lock & persist durable MANUAL_KILL_SWITCH_DISARMED."""
    # Never clears non-manual integrity/durability sticky halts; caller runs EXEC-08 reconcile.
    worker._engine.clear_risk_lock(
        RiskLockKind.MANUAL_REDUCE_ONLY.value,
        now_ns=now_ns,
        reason=reason,
    )
    was_manual_halted = "MANUAL_KILL_SWITCH" in worker._engine.sticky_halt_reasons
    if was_manual_halted and not worker._engine.ledger.persistence_uncertain:
        proc_ns = worker._engine._resolve_processing_ns(now_ns, advance=False)
        ev_id = worker._engine._peek_event_id("rsk")
        mono_ns = worker._engine._peek_monotonic_ns()
        worker._engine.ledger.append_risk_state(
            RiskStateEvent(
                event_id=ev_id,
                event_ns=now_ns,
                event_kind="MANUAL_KILL_SWITCH_DISARMED",
                lock_name="MANUAL_KILL_SWITCH",
                reason=reason,
                detail=f"command={command_id}",
                day_start_nav=worker._engine.day_start_nav,
                external_cashflows_total=worker._engine.external_cashflows_total,
                external_cashflows_today=worker._engine.external_cashflows_today,
                local_monotonic_ns=mono_ns,
                processing_ns=proc_ns,
                utc_day=worker._engine.last_utc_day,
                connection_epoch=worker._engine.connection_epoch,
            )
        )
        worker._engine._event_counter += 1
        worker._engine._monotonic_ns = mono_ns
        worker._engine._last_processing_ns = proc_ns
    worker._engine.sticky_halt_reasons.discard("MANUAL_KILL_SWITCH")


def collect_post_flatten_verification_locked(
    worker: ExecutionWorker,
    *,
    candidate_flattened: Sequence[str],
    partial_exits: Mapping[str, Any] | None = None,
    blocked_symbols: Mapping[str, str] | None = None,
    fault_codes: Sequence[str] = (),
    faults: Sequence[Mapping[str, Any]] = (),
    symbol_statuses: Mapping[str, Any] | None = None,
    pending_cancel_stop_ids: Mapping[str, Sequence[str]] | None = None,
    raw_all_flattened: bool | None = None,
) -> dict[str, Any]:
    """Verify final positions are ZERO and zero open/pending exits exist before reporting flat."""
    outstanding_positions: dict[str, str] = {
        sym: amount(qty)
        for sym, qty in sorted(worker._engine.positions.items())
        if qty != ZERO
    }
    remaining_qty: dict[str, str] = {
        sym: amount(abs(qty))
        for sym, qty in sorted(worker._engine.positions.items())
        if qty != ZERO
    }
    pending_exit_orders: list[str] = []
    pending_exit_symbols: set[str] = set()
    for o in sorted(worker._engine.orders.values(), key=lambda x: x.client_order_id):
        if (
            o.intent_kind in (IntentKind.EXIT, IntentKind.FLATTEN, IntentKind.EMERGENCY_REDUCE)
            and o.state not in TERMINAL_ORDER_STATES
        ):
            pending_exit_orders.append(o.client_order_id)
            pending_exit_symbols.add(o.symbol)

    blocked_map: dict[str, str] = {
        str(sym): str(code) for sym, code in sorted((blocked_symbols or {}).items())
    }
    partial_map: dict[str, str] = {}
    for sym, val in sorted((partial_exits or {}).items()):
        if isinstance(val, Mapping):
            rem = val.get("remaining_qty", remaining_qty.get(str(sym), "0"))
            partial_map[str(sym)] = str(rem)
        elif isinstance(val, Decimal):
            partial_map[str(sym)] = amount(abs(val)) or "0"
        else:
            partial_map[str(sym)] = str(val)

    # Any symbol with an outstanding position or open exit order that wasn't already flagged
    # as blocked is an incomplete/partial exit.
    for sym in sorted(set(outstanding_positions) | pending_exit_symbols):
        if sym not in blocked_map and sym not in partial_map:
            partial_map[sym] = remaining_qty.get(sym, "0")

    # Only report a symbol as flattened when its final position is genuinely ZERO
    # AND it has zero open/pending exit orders and is not blocked/partial.
    verified_flattened = sorted(
        {
            str(sym)
            for sym in candidate_flattened
            if worker._engine.positions.get(str(sym), ZERO) == ZERO
            and str(sym) not in pending_exit_symbols
            and str(sym) not in blocked_map
            and str(sym) not in partial_map
        }
    )

    codes: list[str] = []
    for c in fault_codes:
        sc = str(c)
        if sc and sc not in codes:
            codes.append(sc)
    for code in blocked_map.values():
        if code not in codes:
            codes.append(code)
    if partial_map or pending_exit_orders:
        if "PARTIAL_EXIT" not in codes:
            codes.append("PARTIAL_EXIT")
        if "FLATTEN_INCOMPLETE" not in codes:
            codes.append("FLATTEN_INCOMPLETE")

    all_flattened = (
        not outstanding_positions
        and not pending_exit_orders
        and not blocked_map
        and not partial_map
        and (raw_all_flattened is not False)
    )
    if not all_flattened and "FLATTEN_INCOMPLETE" not in codes:
        codes.append("FLATTEN_INCOMPLETE")

    if all_flattened:
        status = "FLATTENED"
        reason = None
    elif any(c == "FILTER_UNAVAILABLE_EXIT_BLOCKED" for c in codes) and not partial_map:
        status = "FILTER_UNAVAILABLE_EXIT_BLOCKED"
        reason = "FILTER_UNAVAILABLE_EXIT_BLOCKED"
    elif partial_map and not blocked_map:
        status = "FLATTEN_INCOMPLETE"
        reason = "PARTIAL_EXIT"
    else:
        status = "FLATTEN_INCOMPLETE"
        reason = codes[0] if codes else "FLATTEN_INCOMPLETE"

    serialized_statuses: dict[str, Any] = {}
    for sym, st in sorted((symbol_statuses or {}).items()):
        serialized_statuses[str(sym)] = st.to_dict() if hasattr(st, "to_dict") else dict(st)
    for sym in verified_flattened:
        serialized_statuses.setdefault(
            sym,
            {
                "symbol": sym,
                "status": "FLATTENED",
                "remaining_qty": "0",
                "open_exit_order_ids": [],
            },
        )
    for sym, code in blocked_map.items():
        serialized_statuses.setdefault(
            sym,
            {
                "symbol": sym,
                "status": code,
                "remaining_qty": remaining_qty.get(sym, "0"),
                "open_exit_order_ids": [],
            },
        )
    for sym, rem in partial_map.items():
        serialized_statuses.setdefault(
            sym,
            {
                "symbol": sym,
                "status": "PARTIAL_EXIT",
                "remaining_qty": rem,
                "open_exit_order_ids": [
                    o.client_order_id
                    for o in worker._engine.orders.values()
                    if o.symbol == sym
                    and o.intent_kind
                    in (IntentKind.EXIT, IntentKind.FLATTEN, IntentKind.EMERGENCY_REDUCE)
                    and o.state not in TERMINAL_ORDER_STATES
                ],
            },
        )

    return {
        "accepted": all_flattened,
        "status": status,
        "all_flattened": all_flattened,
        "flattened_positions": len(verified_flattened),
        "flattened_symbols": verified_flattened,
        "outstanding_positions": outstanding_positions,
        "remaining_qty": remaining_qty,
        "partial_exits": partial_map,
        "blocked_symbols": blocked_map,
        "pending_exit_orders": pending_exit_orders,
        "pending_cancel_stop_ids": {
            str(s): list(cids) for s, cids in sorted((pending_cancel_stop_ids or {}).items())
        },
        "symbol_statuses": serialized_statuses,
        "faults": [dict(f) for f in faults],
        "fault_codes": codes,
        **({"reason": reason} if reason is not None else {}),
        "account_state": worker._engine.account_state.value,
    }


def flatten_fixture_positions_locked(
    worker: ExecutionWorker, now_ms: int
) -> tuple[list[str], dict[str, str]]:
    """Cancel working entries and flatten open positions on FixtureExchange."""
    assert worker.fixture is not None
    now_ns = now_ms * NS_PER_MS
    # First cancel any working ENTRY orders.
    for o in list(worker._engine.orders.values()):
        if o.intent_kind == IntentKind.ENTRY and o.state in (
            OrderState.ACKNOWLEDGED,
            OrderState.PARTIAL,
        ):
            worker._engine.request_cancel(o.client_order_id, cancel_request_ns=now_ns)
            c_ack = worker.fixture.cancel(o.symbol, o.client_order_id, is_algo=False)
            if c_ack.status is TradeOrderState.CANCELED:
                worker._engine.on_cancel_ack(
                    o.client_order_id, cancel_ack_ns=now_ns, exchange_event_ns=now_ns
                )

    marks = worker._current_marks()
    flattened_syms: list[str] = []
    blocked_syms: dict[str, str] = {}
    for sym, qty in sorted(worker._engine.positions.items()):
        if qty == ZERO:
            continue
        exit_side_int = -1 if qty > ZERO else 1
        exit_side_str = "SELL" if exit_side_int == -1 else "BUY"
        abs_qty = abs(qty)
        px = marks.get(sym, Decimal("100"))
        filter_spec = worker.filters.get(sym)
        if filter_spec is None:
            blocked_syms[sym] = "FILTER_UNAVAILABLE_EXIT_BLOCKED"
            continue
        flatten_sig = SignalIntent(
            strategy_hash="flatten_reduce_only",
            signal_id=f"flatten_{sym}_{now_ms}_{len(flattened_syms)}",
            symbol=sym,
            side=exit_side_int,
            origin_ms=now_ms,
            decision_reference_px=px,
            requested_risk_usdt=ZERO,
            target_qty=abs_qty,
            stop_px=ZERO,
            exit_policy_id="FLATTEN_REDUCE_ONLY",
            sizing_policy_hash="b12_default_v1",
            intent_kind=IntentKind.FLATTEN,
            order_type=OrderType.MARKET,
            tif=TimeInForce.IOC,
            reduce_only=True,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
        )
        adm = worker._engine.admit_and_reserve_order(
            signal=flatten_sig,
            filter_spec=filter_spec,
            now_ns=now_ns,
            marks=marks,
        )
        if not adm.admitted or adm.client_order_id is None or adm.order_request is None:
            blocked_syms[sym] = "FLATTEN_ORDER_NOT_ADMITTED"
            continue
        cid = adm.client_order_id
        worker._order_meta[cid] = {"intent_kind": IntentKind.FLATTEN.value}
        worker._engine.mark_submitted(cid, submit_ns=now_ns)
        f_req = TradeOrderRequestV1(
            client_order_id=cid,
            symbol=sym,
            side=exit_side_str,
            position_side="BOTH",
            order_type="MARKET",
            quantity=adm.order_request.qty,
            price=None,
            stop_price=None,
            reduce_only=True,
            time_in_force=None,
            is_algo=False,
        )
        f_ack = worker.fixture.submit(f_req, now_ms=now_ms)
        if f_ack.status is TradeOrderState.ACKNOWLEDGED:
            worker._engine.on_order_ack(cid, ack_ns=now_ns, exchange_event_ns=now_ns)
            worker.fixture.fill(
                sym, cid, adm.order_request.qty, px, fill_ms=now_ms, liquidity_role="TAKER"
            )
            last_fill = worker.fixture.fills()[-1]
            worker._engine.on_fill(
                ObservedFillRecord(
                    fill_id=last_fill.fill_id,
                    client_order_id=cid,
                    symbol=sym,
                    side=exit_side_int,
                    fill_ns=now_ns,
                    fill_px=last_fill.price,
                    fill_qty=last_fill.quantity,
                    aggressor_side=exit_side_int,
                    liquidity_role=LiquidityRole.TAKER,
                    fee_amount=last_fill.fee_usdt,
                    fee_asset="USDT",
                    fee_usdt=last_fill.fee_usdt,
                    arrival_mid=px,
                    reference_px=px,
                    exchange_event_ns=now_ns,
                    receive_ns=now_ns,
                ),
                receive_ns=now_ns,
                processing_ns=now_ns,
            )
            # Cancel protective stops ONLY if symbol is actually flat!
            if worker._engine.positions.get(sym, ZERO) == ZERO:
                for sl_cid in list(worker._engine.active_protection_by_symbol.get(sym, [])):
                    sl_ord = worker._engine.orders.get(sl_cid)
                    if sl_ord and sl_ord.state in (OrderState.ACKNOWLEDGED, OrderState.PARTIAL):
                        worker._engine.request_cancel(sl_cid, cancel_request_ns=now_ns)
                        c_sl = worker.fixture.cancel(sym, sl_cid, is_algo=True)
                        if c_sl.status is TradeOrderState.CANCELED:
                            worker._engine.on_cancel_ack(
                                sl_cid, cancel_ack_ns=now_ns, exchange_event_ns=now_ns
                            )
                flattened_syms.append(sym)
            worker._emit_push(
                severity=Severity.INFO,
                code="FILL",
                dedupe_key=f"flatten_{last_fill.fill_id}",
                symbol=sym,
            )
    return flattened_syms, blocked_syms


def flatten_all_positions_detail_locked(
    worker: ExecutionWorker, *, now_ms: int, reason: str
) -> dict[str, Any] | None:
    """Execute reduce-only flatten across fixture, rebalancer, or legacy pilot with F5 verification."""
    del reason
    now_ns = now_ms * NS_PER_MS
    # If halted ONLY by manual owner Kill Switch (zero integrity/durability faults),
    # temporarily enter REDUCE_ONLY via clean EXEC-08 reconcile to execute reduce-only flatten,
    # then restore HALTED afterward. Never bypass non-manual halts!
    restore_manual_halt = False
    if worker._engine.account_state == AccountState.HALTED:
        if (
            worker._engine.sticky_halt_reasons == {"MANUAL_KILL_SWITCH"}
            and not worker._engine.ledger.persistence_uncertain
        ):
            restore_manual_halt = True
            worker._engine.sticky_halt_reasons.discard("MANUAL_KILL_SWITCH")
            worker._engine._transition_account(
                AccountState.DISABLED, reason="OWNER_FLATTEN_MANUAL_HALT_STEP"
            )
            observed = worker._build_observed_snapshot(now_ns)
            worker._engine.bootstrap_and_reconcile(
                checkpoint_ns=now_ns, observed_snapshot=observed
            )
        else:
            if worker.pilot is not None or worker.rebalancer is not None:
                return None
            return worker._collect_post_flatten_verification_locked(candidate_flattened=())

    try:
        if worker.pilot is None and worker.rebalancer is None:
            cand, blocked = worker._flatten_fixture_positions_locked(now_ms)
            return worker._collect_post_flatten_verification_locked(
                candidate_flattened=cand,
                blocked_symbols=blocked,
            )
        if (
            not worker._engine.connection_known
            or worker._engine.sticky_halt_reasons
            or (
                worker._engine.account_state
                not in (
                    AccountState.READY,
                    AccountState.ACTIVE,
                    AccountState.DEGRADED,
                    AccountState.REDUCE_ONLY,
                )
            )
        ):
            return None
        if worker.rebalancer is not None:
            raw_res = worker.rebalancer.flatten_all(now_ms=now_ms)
            if isinstance(raw_res, FlattenResult):
                return worker._collect_post_flatten_verification_locked(
                    candidate_flattened=raw_res.flattened_symbols,
                    partial_exits=raw_res.partial_exits,
                    blocked_symbols=raw_res.blocked_symbols,
                    fault_codes=raw_res.fault_codes,
                    faults=raw_res.faults,
                    symbol_statuses=raw_res.symbol_statuses,
                    pending_cancel_stop_ids=raw_res.pending_cancel_stop_ids,
                    raw_all_flattened=raw_res.all_flattened,
                )
            cand_syms = tuple(str(s) for s in raw_res)
            return worker._collect_post_flatten_verification_locked(
                candidate_flattened=cand_syms,
            )
        assert worker.pilot is not None
        pilot_syms = worker.pilot.flatten(now_ms)
        return worker._collect_post_flatten_verification_locked(
            candidate_flattened=tuple(str(s) for s in pilot_syms),
        )
    finally:
        if restore_manual_halt:
            worker._engine.sticky_halt_reasons.add("MANUAL_KILL_SWITCH")
            if worker._engine.account_state != AccountState.HALTED:
                worker._engine._transition_account(
                    AccountState.HALTED, reason="RESTORE_MANUAL_KILL_SWITCH_AFTER_FLATTEN"
                )
