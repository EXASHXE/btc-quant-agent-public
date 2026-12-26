"""Terminal command polling, dispatch, and simulation command handlers for ExecutionWorker."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from quant_core.automation_policy import evaluate_automation_policy
from quant_core.execution_kernel import (
    NS_PER_MS,
    ZERO,
    AccountState,
    DataDomain,
    EffectiveFilterSpec,
    ExecutionSinkKind,
    IntentKind,
    LiquidityRole,
    ObservedFillRecord,
    OrderState,
    OrderType,
    PairedPnLDecomposition,
    RiskLockKind,
    SignalIntent,
    TimeInForce,
    compute_execution_lift,
    parse_decimal,
)
from quant_core.manifest import ManifestStore
from quant_core.manifest_loader import HOLD_STRATEGY_IDS
from quant_core.pilot1 import CHALLENGER, PRIMARY
from quant_core.plugins.composite import CompositePortfolioPlugin
from quant_transport.trade_routes import (
    TradeMode,
    TradeOrderRequestV1,
    TradeOrderState,
    map_trade_state_to_kernel,
)

from ..push.notifier import Severity
from ..schemas import HIGH_IMPACT_COMMANDS, amount
from ..terminal_store import TerminalStore
from .models import DEFAULT_SHADOW_SLIPPAGE_BPS, _is_hold_strategy

if TYPE_CHECKING:
    from .runtime import ExecutionWorker


def execute_command(
    worker: ExecutionWorker,
    *,
    command_id: str,
    idempotency_key: str,
    command_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Execute a validated versioned command strictly under TRADE_MODE=SIMULATION."""
    with worker._lock:
        if (
            worker.pilot_enabled
            and command_type == "FLATTEN_REDUCE_ONLY"
            and (not isinstance(idempotency_key, str) or not idempotency_key.strip())
        ):
            return {"accepted": False, "status": "REJECTED", "reason": "IDEMPOTENCY_KEY_REQUIRED"}
        existing = worker.store.get_command_execution(idempotency_key)
        if existing is not None:
            return {**existing["result"], "idempotent_replay": True}

        was_quarantined = worker._is_quarantined()
        if was_quarantined and (
            command_type != "TRIGGER_RECONCILE"
            or worker.config.trade_mode != TradeMode.SIMULATION.value
        ):
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": "PERSISTENCE_RECOVERY_REQUIRED",
                "trade_mode": worker.config.trade_mode,
                "account_state": worker._engine.account_state.value,
            }

        now_ms = worker.now()
        if worker.config.trade_mode != TradeMode.SIMULATION.value:
            result = {
                "accepted": False,
                "status": "REJECTED",
                "reason": "TRADE_MODE_DISABLED",
                "trade_mode": worker.config.trade_mode,
                "account_state": worker._engine.account_state.value,
            }
            worker._persist_snapshot(
                command_execution={
                    "idempotency_key": idempotency_key,
                    "command_id": command_id,
                    "command_type": command_type,
                    "status": "REJECTED",
                    "processed_ms": now_ms,
                    "result": result,
                }
            )
            return result

        if command_type in HIGH_IMPACT_COMMANDS and payload.get("confirm") is not True:
            result = {
                "accepted": False,
                "status": "REJECTED",
                "reason": "EXPLICIT_CONFIRMATION_REQUIRED",
                "trade_mode": worker.config.trade_mode,
                "account_state": worker._engine.account_state.value,
            }
            worker._persist_snapshot(
                command_execution={
                    "idempotency_key": idempotency_key,
                    "command_id": command_id,
                    "command_type": command_type,
                    "status": "REJECTED",
                    "processed_ms": now_ms,
                    "result": result,
                }
            )
            return result

        handlers = {
            "STRATEGY_SET_MODE": worker._cmd_strategy_set_mode,
            "CONFIRM": worker._cmd_confirm,
            "TWEAK": worker._cmd_tweak,
            "CANCEL": worker._cmd_cancel,
            "SNOOZE": worker._cmd_snooze,
            "FLATTEN_REDUCE_ONLY": worker._cmd_flatten,
            "ARM_KILL_SWITCH": worker._cmd_arm_kill_switch,
            "DISARM_KILL_SWITCH": worker._cmd_disarm_kill_switch,
            "TRIGGER_RECONCILE": worker._cmd_reconcile,
        }
        handler = handlers.get(command_type)
        payload_sid = payload.get("strategy_id")
        payload_ep = str(payload.get("episode_id") or "")
        if _is_hold_strategy(payload_sid) or any(
            payload_ep.startswith((f"{hid}:", f"SIMULATION:{hid}:")) for hid in HOLD_STRATEGY_IDS
        ):
            result = {
                "accepted": False,
                "status": "REJECTED",
                "reason": "STRATEGY_ON_HOLD",
                "rejection_reasons": ["STRATEGY_ON_HOLD"],
            }
        elif payload_sid == CHALLENGER or payload_ep.startswith(CHALLENGER + ":"):
            result = {
                "accepted": False,
                "status": "REJECTED",
                "reason": "SHADOW_ONLY_BLOCKED_FROM_LAYER3",
                "rejection_reasons": ["SHADOW_ONLY_BLOCKED_FROM_LAYER3"],
            }
        elif worker.portfolio_enabled and command_type in ("CONFIRM", "TWEAK", "CANCEL"):
            result = {
                "accepted": False,
                "status": "REJECTED",
                "reason": "PORTFOLIO_REQUIRES_STRATEGY_CYCLE",
            }
        elif (not worker.pilot_enabled or command_type != "FLATTEN_REDUCE_ONLY") and (
            payload.get("strategy_id") == PRIMARY
            or str(payload.get("episode_id")).startswith((PRIMARY + ":", "SIMULATION:P:"))
            or worker.pilot_enabled
            and command_type in ("CONFIRM", "TWEAK", "CANCEL")
        ):
            result = {
                "accepted": False,
                "status": "REJECTED",
                "reason": "PILOT_REQUIRES_STRATEGY_CYCLE",
            }
        elif handler is None:
            result = {
                "accepted": False,
                "status": "REJECTED",
                "reason": "UNKNOWN_COMMAND",
            }
        else:
            try:
                result = handler(command_id=command_id, payload=payload, now_ms=now_ms)
            except Exception:
                if worker.pilot_enabled and command_type == "FLATTEN_REDUCE_ONLY":
                    worker._persistence_uncertain = True
                    worker._quarantined_engine = worker._engine
                raise

        status_str = "PROCESSED" if result.get("accepted") else "REJECTED"
        # P0-S2-03 & P2: Commit ledger delta, staged side-tables, overdue MANUAL_REVIEW
        # transitions (for TRIGGER_RECONCILE), worker_state, and command receipt in ONE atomic
        # SQLite transaction so first response and same-key replay are strictly identical.
        moved_overdue = worker._persist_snapshot(
            command_execution={
                "idempotency_key": idempotency_key,
                "command_id": command_id,
                "command_type": command_type,
                "status": status_str,
                "processed_ms": now_ms,
                "result": result,
            },
            allow_recovery=(was_quarantined and command_type == "TRIGGER_RECONCILE"),
            transition_overdue_before_ms=(now_ms if command_type == "TRIGGER_RECONCILE" else None),
        )
        if command_type == "TRIGGER_RECONCILE":
            result["overdue_moved_to_manual_review"] = len(moved_overdue)
        return result


def poll_terminal_commands(
    worker: ExecutionWorker,
    terminal_store: TerminalStore,
    *,
    max_commands: int = 50,
    page_size: int = 50,
) -> list[dict[str, Any]]:
    """Page pending commands in oldest-first FIFO order, capping work on unprocessed items only."""
    if type(max_commands) is not int or max_commands < 1:
        raise ValueError("INVALID_MAX_COMMANDS")
    if type(page_size) is not int or not 1 <= page_size <= 500:
        raise ValueError("INVALID_PAGE_SIZE")
    if worker._is_quarantined():
        return []

    results: list[dict[str, Any]] = []
    after_submitted_ms: int | None = None
    after_rowid: int | None = None

    while len(results) < max_commands:
        page = terminal_store.list_commands_fifo_page(
            status="PENDING",
            after_submitted_ms=after_submitted_ms,
            after_rowid=after_rowid,
            limit=page_size,
        )
        if not page:
            break
        after_submitted_ms = page[-1]["submitted_ms"]
        after_rowid = page[-1]["rowid"]
        executed = worker.store.get_executed_idempotency_keys(
            [cmd["idempotency_key"] for cmd in page]
        )
        for cmd in page:
            if cmd["idempotency_key"] in executed:
                if worker.pilot_enabled or worker.portfolio_enabled:
                    durable = worker.store.get_command_execution(cmd["idempotency_key"])
                    assert durable is not None
                    terminal_store.update_command_status(
                        cmd["idempotency_key"],
                        status=durable["status"],
                        result=durable["result"],
                    )
                continue
            res = worker.execute_command(
                command_id=cmd["command_id"],
                idempotency_key=cmd["idempotency_key"],
                command_type=cmd["command_type"],
                payload=cmd["payload"],
            )
            if worker.pilot_enabled or worker.portfolio_enabled:
                durable = worker.store.get_command_execution(cmd["idempotency_key"])
                if durable is not None:
                    terminal_store.update_command_status(
                        cmd["idempotency_key"],
                        status=durable["status"],
                        result=durable["result"],
                    )
            results.append(res)
            if len(results) >= max_commands:
                break
        if len(page) < page_size:
            break
    return results


def attach_protective_stop_locked(
    worker: ExecutionWorker,
    *,
    symbol: str,
    entry_side: int,
    qty: Decimal,
    stop_px: Decimal,
    entry_px: Decimal,
    parent_intent_id: str,
    signal_id: str,
    strategy_id: str,
    filter_spec: EffectiveFilterSpec,
    now_ms: int,
) -> str | None:
    """Attach mandatory SL-before-TP protective stop on FixtureExchange."""
    assert worker.fixture is not None
    now_ns = now_ms * NS_PER_MS
    exit_side_int = -entry_side
    exit_side_str = "SELL" if exit_side_int == -1 else "BUY"
    stop_signal = SignalIntent(
        strategy_hash=strategy_id,
        signal_id=f"{signal_id}:sl",
        symbol=symbol,
        side=exit_side_int,
        origin_ms=now_ms,
        decision_reference_px=entry_px,
        requested_risk_usdt=ZERO,
        target_qty=qty,
        stop_px=stop_px,
        exit_policy_id="PROTECTIVE_SL",
        sizing_policy_hash="b12_default_v1",
        intent_kind=IntentKind.PROTECTIVE_STOP,
        order_type=OrderType.STOP_MARKET,
        tif=TimeInForce.GTC,
        reduce_only=True,
        data_domain=DataDomain.SYNTHETIC_EXECUTION,
        parent_intent_id=parent_intent_id,
    )
    sl_adm = worker._engine.admit_and_reserve_order(
        signal=stop_signal,
        filter_spec=filter_spec,
        now_ns=now_ns,
        marks=worker._current_marks(),
    )
    if not sl_adm.admitted or sl_adm.client_order_id is None or sl_adm.order_request is None:
        worker._emit_push(
            severity=Severity.CRITICAL,
            code="GUARDIAN_MISSING_STOP",
            dedupe_key=f"missing_stop_{symbol}_{now_ms}",
            symbol=symbol,
        )
        return None

    sl_cid = sl_adm.client_order_id
    worker._order_meta[sl_cid] = {"intent_kind": IntentKind.PROTECTIVE_STOP.value}
    worker._engine.mark_submitted(sl_cid, submit_ns=now_ns)
    sl_req = TradeOrderRequestV1(
        client_order_id=sl_cid,
        symbol=symbol,
        side=exit_side_str,
        position_side="BOTH",
        order_type="STOP_MARKET",
        quantity=sl_adm.order_request.qty,
        price=None,
        stop_price=stop_px,
        reduce_only=True,
        time_in_force=None,
        is_algo=True,
    )
    sl_ack = worker.fixture.submit(sl_req, now_ms=now_ms)
    if sl_ack.status is TradeOrderState.ACKNOWLEDGED:
        worker._engine.on_order_ack(sl_cid, ack_ns=now_ns, exchange_event_ns=now_ns)
        return sl_cid
    worker._engine.on_order_reject(
        sl_cid, event_ns=now_ns, reason=sl_ack.error_code or "SL_REJECT"
    )
    worker._emit_push(
        severity=Severity.CRITICAL,
        code="GUARDIAN_MISSING_STOP",
        dedupe_key=f"missing_stop_{symbol}_{now_ms}",
        symbol=symbol,
    )
    return None


def cmd_confirm(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    """Handle CONFIRM command in simulation fixture mode."""
    assert worker.fixture is not None
    symbol = payload.get("symbol")
    side_str = payload.get("side")
    entry_raw = payload.get("entry_price")
    stop_raw = payload.get("stop_price")
    if not symbol or side_str not in ("BUY", "SELL") or not entry_raw or not stop_raw:
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": "MISSING_CONFIRM_ORDER_FIELDS",
        }
    entry_px = parse_decimal(entry_raw, name="entry_price")
    stop_px = parse_decimal(stop_raw, name="stop_price")
    current_px = (
        parse_decimal(payload["current_price"], name="current_price")
        if payload.get("current_price")
        else entry_px
    )
    side_int = 1 if side_str == "BUY" else -1
    strategy_id = str(payload.get("strategy_id") or "B2_TREND_SETUP_V1")
    req_risk_frac = parse_decimal(
        payload.get("requested_risk_fraction") or "0.005", name="requested_risk_fraction"
    )
    leverage = parse_decimal(payload.get("leverage") or "3", name="leverage")
    margin_mode = str(payload.get("margin_mode") or "ISOLATED")
    obs_mode = str(payload.get("observation_mode") or "ELIGIBLE")
    gov_ceiling = str(payload.get("governance_ceiling") or "ELIGIBLE")

    eval_marks = {**worker._current_marks(), symbol: current_px}
    nav = worker._engine.marked_nav(eval_marks)
    _, held_gross, _, _ = worker._engine.held_exposures(eval_marks)
    _, pending_gross, _, _ = worker._engine.pending_entry_reservations()
    held_risk_usdt = held_gross + pending_gross
    cur_risk_frac = (held_risk_usdt / nav) if nav > ZERO else Decimal("1")
    active_pos_count = sum(1 for q in worker._engine.positions.values() if q != ZERO)

    policy_check = evaluate_automation_policy(
        policy=worker.policy,
        strategy_id=strategy_id,
        requested_risk_fraction=req_risk_frac,
        current_combined_risk_fraction=cur_risk_frac,
        active_position_count=active_pos_count,
        margin_mode=margin_mode,
        venue_leverage=leverage,
        account_state=worker._engine.account_state,
        observation_mode=obs_mode,
        governance_ceiling=gov_ceiling,
        enforce_allowlist=True,
        side=side_int,
        planned_entry_px=entry_px,
        stop_px=stop_px,
        current_px=current_px,
        daily_loss_tier=worker._daily_loss_tier,
    )
    if not policy_check.allowed:
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": policy_check.rejection_reasons[0],
            "rejection_reasons": list(policy_check.rejection_reasons),
            "policy_check": policy_check.as_dict(),
            "account_state": worker._engine.account_state.value,
        }

    filter_spec = worker.filters.get(symbol)
    if filter_spec is None:
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": "FILTER_UNAVAILABLE",
        }

    req_risk_usdt = nav * req_risk_frac
    unit_risk = abs(entry_px - stop_px)
    raw_target_qty = (
        parse_decimal(payload["quantity"], name="quantity")
        if payload.get("quantity")
        else (req_risk_usdt / unit_risk if unit_risk > ZERO else ZERO)
    )
    order_type_str = str(payload.get("order_type") or "POST_ONLY_TTL")
    if order_type_str == "MARKET":
        k_otype = OrderType.MARKET
        k_tif = TimeInForce.IOC
        f_otype = "MARKET"
        f_tif = None
        f_price = None
    elif order_type_str == "LIMIT":
        k_otype = OrderType.LIMIT
        k_tif = TimeInForce.GTC
        f_otype = "LIMIT"
        f_tif = "GTC"
        f_price = entry_px
    else:
        k_otype = OrderType.LIMIT_POST_ONLY
        k_tif = TimeInForce.GTX
        f_otype = "LIMIT"
        f_tif = "GTX"
        f_price = entry_px

    signal = SignalIntent(
        strategy_hash=strategy_id,
        signal_id=str(payload.get("intent_id") or command_id),
        symbol=symbol,
        side=side_int,
        origin_ms=now_ms,
        decision_reference_px=entry_px,
        requested_risk_usdt=req_risk_usdt,
        target_qty=raw_target_qty,
        stop_px=stop_px,
        exit_policy_id=str(payload.get("extra", {}).get("exit_policy_id") or "STOP_PROTECTED"),
        sizing_policy_hash="b12_default_v1",
        intent_kind=IntentKind.ENTRY,
        order_type=k_otype,
        tif=k_tif,
        reduce_only=False,
        data_domain=DataDomain.SYNTHETIC_EXECUTION,
        decision_mid=current_px,
        decision_mark=current_px,
        ttl_ms=payload.get("ttl_ms"),
    )
    now_ns = now_ms * NS_PER_MS
    admission = worker._engine.admit_and_reserve_order(
        signal=signal,
        filter_spec=filter_spec,
        now_ns=now_ns,
        order_px=f_price,
        marks=eval_marks,
    )
    if (
        not admission.admitted
        or admission.order_request is None
        or admission.client_order_id is None
    ):
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": admission.reject_code.value
            if admission.reject_code
            else "ADMISSION_REJECTED",
            "detail": admission.detail,
            "account_state": worker._engine.account_state.value,
        }

    req = admission.order_request
    cid = req.client_order_id
    worker._order_meta[cid] = {
        "intent_kind": IntentKind.ENTRY.value,
        "episode_id": payload.get("episode_id"),
    }
    worker._engine.mark_submitted(cid, submit_ns=now_ns)
    fixture_req = TradeOrderRequestV1(
        client_order_id=cid,
        symbol=symbol,
        side=side_str,
        position_side="BOTH",
        order_type=f_otype,
        quantity=req.qty,
        price=f_price,
        stop_price=None,
        reduce_only=False,
        time_in_force=f_tif,
        is_algo=False,
    )
    ack = worker.fixture.submit(fixture_req, ttl_ms=payload.get("ttl_ms"), now_ms=now_ms)
    if ack.status is TradeOrderState.REJECTED:
        worker._engine.on_order_reject(cid, event_ns=now_ns, reason=ack.error_code or "REJECTED")
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": ack.error_code or "VENUE_REJECTED",
            "client_order_id": cid,
            "account_state": worker._engine.account_state.value,
        }
    if ack.status is TradeOrderState.UNKNOWN:
        worker._engine.on_submit_unknown(cid, event_ns=now_ns, reason=ack.error_code or "UNKNOWN")
        return {
            "accepted": True,
            "status": "SUBMIT_UNKNOWN",
            "client_order_id": cid,
            "account_state": worker._engine.account_state.value,
        }

    worker._engine.on_order_ack(cid, ack_ns=now_ns, exchange_event_ns=now_ns)

    filled_info: dict[str, Any] | None = None
    protection_cid: str | None = None
    lift_summary: dict[str, Any] | None = None
    if payload.get("simulate_fill", True):
        fill_px = entry_px
        fill_ack = worker.fixture.fill(
            symbol,
            cid,
            req.qty,
            fill_px,
            fill_ms=now_ms,
            liquidity_role="MAKER" if f_tif == "GTX" else "TAKER",
        )
        if fill_ack.status in (TradeOrderState.FILLED, TradeOrderState.PARTIALLY_FILLED):
            last_fill = worker.fixture.fills()[-1]
            obs_fill = ObservedFillRecord(
                fill_id=last_fill.fill_id,
                client_order_id=cid,
                symbol=symbol,
                side=side_int,
                fill_ns=now_ns,
                fill_px=last_fill.price,
                fill_qty=last_fill.quantity,
                aggressor_side=side_int,
                liquidity_role=(
                    LiquidityRole.MAKER
                    if last_fill.liquidity_role == "MAKER"
                    else LiquidityRole.TAKER
                ),
                fee_amount=last_fill.fee_usdt,
                fee_asset="USDT",
                fee_usdt=last_fill.fee_usdt,
                arrival_mid=current_px,
                reference_px=entry_px,
                exchange_event_ns=now_ns,
                receive_ns=now_ns,
            )
            booking = worker._engine.on_fill(obs_fill, receive_ns=now_ns, processing_ns=now_ns)

            # EXEC-05 / B09: Immediately attach mandatory SL-before-TP protection on first fill.
            protection_cid = worker._attach_protective_stop_locked(
                symbol=symbol,
                entry_side=side_int,
                qty=last_fill.quantity,
                stop_px=stop_px,
                entry_px=fill_px,
                parent_intent_id=req.intent_id,
                signal_id=signal.signal_id,
                strategy_id=strategy_id,
                filter_spec=filter_spec,
                now_ms=now_ms,
            )

            # Compute & persist real paired ExecutionLift = PnL_observed - PnL_shadow.
            shadow_px = (
                parse_decimal(payload["shadow_fill_price"], name="shadow_fill_price")
                if payload.get("shadow_fill_price")
                else entry_px
                * (
                    Decimal("1")
                    + Decimal(side_int) * DEFAULT_SHADOW_SLIPPAGE_BPS / Decimal("10000")
                )
            )
            notional = last_fill.quantity * entry_px
            obs_gross = Decimal(side_int) * (current_px - last_fill.price) * last_fill.quantity
            shd_gross = Decimal(side_int) * (current_px - shadow_px) * last_fill.quantity
            shd_fee = last_fill.quantity * shadow_px * filter_spec.taker_fee_bps / Decimal("10000")
            lift = compute_execution_lift(
                PairedPnLDecomposition(
                    pair_id=req.pair_id,
                    sink=ExecutionSinkKind.SYNTHETIC_LIVE.value,
                    gross_price_pnl_usdt=obs_gross,
                    fees_usdt=last_fill.fee_usdt,
                    funding_usdt=ZERO,
                ),
                PairedPnLDecomposition(
                    pair_id=req.pair_id,
                    sink=ExecutionSinkKind.SHADOW_SIM.value,
                    gross_price_pnl_usdt=shd_gross,
                    fees_usdt=shd_fee,
                    funding_usdt=ZERO,
                ),
            )
            worker._staged_execution_lifts.append(
                {
                    "lift": lift,
                    "symbol": symbol,
                    "notional_usdt": notional,
                    "recorded_ms": now_ms,
                    "episode_id": payload.get("episode_id"),
                }
            )
            lift_summary = lift.as_dict()
            filled_info = {
                "fill_id": booking.fill_id,
                "fill_px": amount(last_fill.price),
                "fill_qty": amount(last_fill.quantity),
                "fee_usdt": amount(last_fill.fee_usdt),
                "liquidity_role": last_fill.liquidity_role,
                "protection_client_order_id": protection_cid,
            }
            worker._emit_push(
                severity=Severity.INFO,
                code="FILL",
                dedupe_key=f"fill_{last_fill.fill_id}",
                episode_id=payload.get("episode_id"),
                symbol=symbol,
                direction="LONG" if side_int == 1 else "SHORT",
            )

    return {
        "accepted": True,
        "status": "FILLED" if filled_info else "ACKNOWLEDGED",
        "trade_mode": worker.config.trade_mode,
        "intent_id": req.intent_id,
        "pair_id": req.pair_id,
        "client_order_id": cid,
        "exchange_order_id": ack.exchange_order_id,
        "quantity": amount(req.qty),
        "fill": filled_info,
        "protection_client_order_id": protection_cid,
        "execution_lift": lift_summary,
        "account_state": worker._engine.account_state.value,
    }


def cmd_tweak(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    del command_id
    cid = payload.get("client_order_id")
    symbol = payload.get("symbol")
    new_px = payload.get("entry_price")
    new_qty = payload.get("quantity")
    if cid and symbol and new_px and new_qty:
        assert worker.fixture is not None
        order = worker._engine.orders.get(cid)
        if order is None:
            return {"accepted": False, "status": "REJECTED", "reason": "ORDER_NOT_FOUND"}
        ack = worker.fixture.amend_order(
            symbol,
            client_order_id=cid,
            exchange_order_id=None,
            side="BUY" if order.side == 1 else "SELL",
            quantity=str(new_qty),
            price=str(new_px),
        )
        if ack.status is TradeOrderState.REJECTED:
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": ack.error_code or "AMEND_REJECTED",
            }
        order.order_px = parse_decimal(new_px, name="entry_price")
        order.original_qty = parse_decimal(new_qty, name="quantity")
        order.remaining_qty = order.original_qty - order.cumulative_filled_qty
        return {
            "accepted": True,
            "status": "AMENDED",
            "client_order_id": cid,
            "order_px": amount(order.order_px),
            "quantity": amount(order.original_qty),
        }
    # Draft-parameter tweak recorded cleanly for pending UI action.
    return {
        "accepted": True,
        "status": "TWEAK_RECORDED",
        "episode_id": payload.get("episode_id"),
        "symbol": symbol,
        "updated_ms": now_ms,
    }


def cmd_cancel(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    del command_id
    assert worker.fixture is not None
    cid = payload.get("client_order_id")
    symbol = payload.get("symbol")
    if not cid or not symbol:
        return {"accepted": False, "status": "REJECTED", "reason": "CLIENT_ORDER_ID_REQUIRED"}
    order = worker._engine.orders.get(cid)
    if order is None:
        return {"accepted": False, "status": "REJECTED", "reason": "ORDER_NOT_FOUND"}
    now_ns = now_ms * NS_PER_MS
    worker._engine.request_cancel(cid, cancel_request_ns=now_ns)
    is_algo = order.intent_kind == IntentKind.PROTECTIVE_STOP
    ack = worker.fixture.cancel(symbol, cid, is_algo=is_algo)
    k_state = map_trade_state_to_kernel(
        ack.status, cancel_pending=worker.fixture.is_cancel_pending(cid)
    )
    if ack.status is TradeOrderState.CANCELED:
        worker._engine.on_cancel_ack(cid, cancel_ack_ns=now_ns, exchange_event_ns=now_ns)
        return {
            "accepted": True,
            "status": "CANCELED",
            "client_order_id": cid,
            "kernel_state": k_state.value,
            "account_state": worker._engine.account_state.value,
        }
    return {
        "accepted": True,
        "status": "CANCEL_PENDING",
        "client_order_id": cid,
        "kernel_state": k_state.value,
        "account_state": worker._engine.account_state.value,
    }


def cmd_snooze(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    ep = payload.get("episode_id") or command_id
    symbol = payload.get("symbol") or "BTCUSDT"
    direction = "LONG" if payload.get("side") != "SELL" else "SHORT"
    snooze_until = payload.get("snooze_until_ms") or (now_ms + 900_000)
    worker._staged_pending_actions.append(
        {
            "action_id": str(payload.get("intent_id") or ep),
            "episode_id": str(ep),
            "revision": int(payload.get("revision") or 1),
            "symbol": str(symbol),
            "direction": direction,
            "status": "SNOOZED",
            "expires_ms": int(snooze_until),
            "snooze_until_ms": int(snooze_until),
            "now_ms": now_ms,
            "detail": {"reason": payload.get("reason", "")},
        }
    )
    return {
        "accepted": True,
        "status": "SNOOZED",
        "episode_id": ep,
        "snooze_until_ms": int(snooze_until),
    }


def cmd_flatten(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    del command_id
    detail = worker._flatten_all_positions_detail_locked(
        now_ms=now_ms, reason=str(payload.get("reason") or "OWNER_FLATTEN")
    )
    if detail is None:
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": "PILOT_ACCOUNT_BLOCKED",
            "all_flattened": False,
            "account_state": worker._engine.account_state.value,
        }
    return detail


def cmd_arm_kill_switch(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    now_ns = now_ms * NS_PER_MS
    reason = str(payload.get("reason") or "OWNER_ARMED_KILL_SWITCH")
    # Cancel pending entry orders immediately.
    for o in list(worker._engine.orders.values()):
        if o.intent_kind == IntentKind.ENTRY and o.state in (
            OrderState.ACKNOWLEDGED,
            OrderState.PARTIAL,
        ):
            if worker.pilot is not None:
                worker.pilot.cancel_entry(o.symbol, now_ms)
                continue
            if worker.rebalancer is not None:
                worker.rebalancer._cancel_order_clean(o.client_order_id, now_ms=now_ms)
                continue
            assert worker.fixture is not None
            worker._engine.request_cancel(o.client_order_id, cancel_request_ns=now_ns)
            c_ack = worker.fixture.cancel(o.symbol, o.client_order_id, is_algo=False)
            if c_ack.status is TradeOrderState.CANCELED:
                worker._engine.on_cancel_ack(
                    o.client_order_id, cancel_ack_ns=now_ns, exchange_event_ns=now_ns
                )
    worker._engine.activate_risk_lock(
        RiskLockKind.MANUAL_REDUCE_ONLY.value,
        now_ns=now_ns,
        reason=reason,
        detail=f"command={command_id}",
    )
    worker._engine._trigger_halt(
        now_ns=now_ns,
        reason="MANUAL_KILL_SWITCH",
        detail=reason,
    )
    worker._kill_switch_armed = True
    push_status = worker._emit_push(
        severity=Severity.CRITICAL,
        code="KILL_SWITCH",
        dedupe_key=f"kill_switch_{command_id}",
    )
    return {
        "accepted": True,
        "status": "KILL_SWITCH_ARMED",
        "account_state": worker._engine.account_state.value,
        "kill_switch_armed": True,
        "push_status": push_status,
    }


def cmd_disarm_kill_switch(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    now_ns = now_ms * NS_PER_MS
    reason = str(payload.get("reason") or "OWNER_DISARMED_KILL_SWITCH")
    worker._clear_manual_halt(now_ns, reason, command_id)
    observed = worker._build_observed_snapshot(now_ns)
    if (
        worker._engine.account_state == AccountState.HALTED
        and not worker._engine.sticky_halt_reasons
    ):
        worker._engine._transition_account(AccountState.DISABLED, reason="OWNER_DISARM_RESET")
        recon = worker._engine.bootstrap_and_reconcile(
            checkpoint_ns=now_ns, observed_snapshot=observed
        )
    else:
        recon = worker._engine.run_restart_recovery(observed)
    worker._sync_kill_switch_and_daily_loss()
    push_status = worker._emit_push(
        severity=Severity.INFO,
        code="DISARM",
        dedupe_key=f"disarm_{command_id}",
    )
    return {
        "accepted": not worker._kill_switch_armed,
        "status": "KILL_SWITCH_DISARMED" if not worker._kill_switch_armed else "STILL_HALTED",
        "account_state": worker._engine.account_state.value,
        "zero_diff": recon.zero_diff,
        "kill_switch_armed": worker._kill_switch_armed,
        "sticky_halt_reasons": sorted(worker._engine.sticky_halt_reasons),
        "push_status": push_status,
    }


def cmd_reconcile(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    del command_id, payload
    now_ns = now_ms * NS_PER_MS
    if worker._is_quarantined():
        prev_marks = dict(worker._engine.last_marks)
        worker._engine = worker._build_engine()
        worker._engine.last_marks.update(prev_marks)
        recon = worker._bootstrap_or_recover(persist=False)
    else:
        observed = worker._build_observed_snapshot(now_ns)
        recon = worker._engine.run_restart_recovery(observed)
    if not recon.zero_diff:
        worker._emit_push(
            severity=Severity.CRITICAL,
            code="RECONCILE_REQUIRED",
            dedupe_key=f"reconcile_diff_{now_ms}",
        )
    return {
        "accepted": True,
        "status": "RECONCILED",
        "zero_diff": recon.zero_diff,
        "final_account_state": recon.final_account_state.value,
        "overdue_moved_to_manual_review": 0,
        "reconcile_id": recon.reconciliation_event.reconcile_id,
    }


def cmd_strategy_set_mode(
    worker: ExecutionWorker, *, command_id: str, payload: dict[str, Any], now_ms: int
) -> dict[str, Any]:
    """Execute emergency PAUSE_NEW_ENTRIES, FLATTEN_AND_PAUSE, or resume ACTIVE immediately."""
    del command_id
    sid = payload.get("strategy_id")
    target_mode = payload.get("target_mode")
    if not isinstance(sid, str) or target_mode not in (
        "PAUSE_NEW_ENTRIES",
        "FLATTEN_AND_PAUSE",
        "ACTIVE",
    ):
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": "INVALID_STRATEGY_MODE",
        }
    if _is_hold_strategy(sid):
        return {"accepted": False, "status": "REJECTED", "reason": "STRATEGY_ON_HOLD"}
    if target_mode == "FLATTEN_AND_PAUSE" and payload.get("confirm") is not True:
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": "EXPLICIT_CONFIRMATION_REQUIRED",
        }
    if not worker.portfolio_enabled or worker.rebalancer is None or worker.loaded_primary is None:
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": "PORTFOLIO_REQUIRES_SIMULATION",
        }

    plugin = worker.rebalancer.plugin
    is_composite = isinstance(plugin, CompositePortfolioPlugin)
    m_store = ManifestStore(worker.config.state_root)

    if is_composite:
        try:
            plugin.child_by_id(sid)
        except KeyError:
            return {
                "accepted": False,
                "status": "REJECTED",
                "reason": "STRATEGY_NOT_LOADED_IN_WORKER",
            }
    elif sid != worker.loaded_primary.strategy_id:
        return {
            "accepted": False,
            "status": "REJECTED",
            "reason": "STRATEGY_NOT_LOADED_IN_WORKER",
        }

    def persist_mode(mode: str) -> None:
        if m_store.exists():
            m_store.set_mode(sid, mode, worker_active_version=worker._loaded_active_config_version)

    if target_mode in ("PAUSE_NEW_ENTRIES", "ACTIVE"):
        if is_composite:
            cur_st = worker.rebalancer.state or plugin.initial_state(now_ms)
            cs, vw, modes, counts = plugin._decode_state(cur_st)
            modes[sid] = target_mode
            next_state = cur_st.with_payload(
                plugin._encode_payload(
                    child_states=cs,
                    virtual_weights=vw,
                    child_modes=modes,
                    child_bar_counts=counts,
                ),
                updated_ms=max(cur_st.updated_ms, now_ms),
            )
        persist_mode(target_mode)
        if is_composite:
            plugin.set_child_mode(sid, target_mode)
            worker.rebalancer.state = next_state
        else:
            worker._single_strategy_mode = target_mode
        return {
            "accepted": True,
            "status": target_mode,
            "strategy_id": sid,
            "mode": target_mode,
        }

    # FLATTEN_AND_PAUSE
    if is_composite:
        _cs, old_vw, _modes, _counts = plugin._decode_state(worker.rebalancer.state)
        child_old_vw = old_vw.get(sid, {})
        flatten_dec = plugin.build_flatten_child_decision(
            worker.rebalancer.state,
            strategy_id=sid,
            decision_ms=now_ms,
            transition_to_pause=True,
        )
        marks = {**worker._current_marks(), **worker.rebalancer.latest_marks}
        # Keep actual fills in the ledger. Commit the virtual handoff only after
        # confirming that execution reached the remaining portfolio safely.
        previous = worker.rebalancer.latest_decision
        cursor = worker.rebalancer.last_decision_ms
        res = worker.rebalancer.rebalance_decision(flatten_dec, marks=marks, now_ms=now_ms)
        # An out-of-band command must not advance the market-data cursor.
        worker.rebalancer.last_decision_ms = cursor
        faults = [
            f for f in res.faults
            if f.get("severity") in ("ERROR", "CRITICAL")
            or f.get("code") in ("PARTIAL_EXIT", "FLATTEN_INCOMPLETE")
        ]
        benign_flat_syms: set[str] = set()
        for event in res.suppressed:
            if event.reason in ("FILTER_UNAVAILABLE", "FILTER_UNAVAILABLE_EXIT_BLOCKED"):
                faults.append({"code": event.reason, "symbol": event.symbol})
            elif event.reason in ("BELOW_MIN_QTY", "BELOW_MIN_NOTIONAL_BUFFER"):
                if event.action in ("STAY_FLAT", "CLOSE_OPPOSITE_AND_SUPPRESS_ENTRY"):
                    benign_flat_syms.add(event.symbol)
                elif child_old_vw.get(event.symbol, ZERO) != ZERO:
                    faults.append({"code": event.reason, "symbol": event.symbol})
            elif event.reason not in ("ADD_DELTA_BELOW_MIN_QTY", "ADD_DELTA_BELOW_MIN_NOTIONAL_BUFFER"):
                faults.append({"code": event.reason, "symbol": event.symbol})
        for sym, weight in flatten_dec.target_weights.items():
            qty = res.positions_after.get(sym, ZERO)
            if (weight == ZERO and qty != ZERO) or (
                weight != ZERO
                and (weight * qty < ZERO or (qty == ZERO and sym not in benign_flat_syms))
            ):
                faults.append({"code": "NET_TARGET_UNREACHED", "symbol": sym})
        for order in res.executed_orders:
            if order.order_state != OrderState.FILLED:
                faults.append({"code": "ORDER_NOT_FILLED", "symbol": order.symbol})
        if res.uncovered_protection_qty > ZERO or faults:
            worker.rebalancer.latest_decision = previous
            return {
                "accepted": False,
                "status": "FLATTEN_FAULT",
                "strategy_id": sid,
                "uncovered_protection_qty": amount(res.uncovered_protection_qty),
                "faults": faults,
                "positions_after": {s: amount(q) for s, q in res.positions_after.items()},
            }
        persist_mode("PAUSE_NEW_ENTRIES")
        worker.rebalancer.state = flatten_dec.next_state
        plugin.set_child_mode(sid, "PAUSE_NEW_ENTRIES")
        return {
            "accepted": True,
            "status": "FLATTENED_AND_PAUSED",
            "strategy_id": sid,
            "mode": "PAUSE_NEW_ENTRIES",
            "orders_executed": len(res.executed_orders),
            "positions_after": {s: amount(q) for s, q in res.positions_after.items()},
            "uncovered_protection_qty": amount(res.uncovered_protection_qty),
        }

    detail = worker._flatten_all_positions_detail_locked(
        now_ms=now_ms, reason=f"FLATTEN_AND_PAUSE:{sid}"
    )
    if not detail or not detail.get("all_flattened"):
        return {
            "accepted": False,
            "status": "FLATTEN_FAILED",
            "strategy_id": sid,
            "detail": detail,
        }
    persist_mode("PAUSE_NEW_ENTRIES")
    worker._single_strategy_mode = "PAUSE_NEW_ENTRIES"
    return {
        "accepted": True,
        "status": "FLATTENED_AND_PAUSED",
        "strategy_id": sid,
        "mode": "PAUSE_NEW_ENTRIES",
        "all_flattened": True,
        "flattened_positions": int(detail.get("flattened_positions", 0)),
    }
