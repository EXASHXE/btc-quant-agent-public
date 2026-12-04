"""Reliable Owner-confirmed trade execution coordinator (TRADE-01B).

Implements the durable state machine and all 10 reliability invariants from
TRADE_EXECUTION_CONTRACT.md (§2, §3, §4):
  1. Bind confirmation to exact (intent_id, revision, plan_sha256, account_scope, symbol, action, legs).
  2. Duplicate callback_token_id or repeated confirmations are idempotent and never duplicate orders.
  3. Persist (intent_id, revision, client_order_id, state='SUBMITTING') BEFORE calling transport.
  4. On timeout or UNKNOWN, reconcile via transport query using client_order_id / exchange_order_id;
     never blindly resubmit.
  5. ACKNOWLEDGED is strictly distinct from FILLED.
  6. REDUCE_POSITION and CLOSE_POSITION enforce reduce_only / capped quantity and cannot reverse
     or enlarge an existing position.
  7. Protective TP/SL orders size against actual confirmed position quantity (handling partial fills).
  8. Non-atomic entry + protection workflows report partial_failure=True truthfully without claiming
     full protection.
  9. REPLACE_TP_SL submits and confirms replacement protection before canceling old protection where
     supported, or explicitly reports any unguarded window; never silently removes existing stops.
 10. Restart recovery inspects persisted SUBMITTING / UNKNOWN rows and reconciles rather than
     recreating submitted orders.

Release default is TradeMode.DISABLED (fail closed before signing or network I/O).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
import hmac
import time
from typing import Any

from quant_core.model import digest
from quant_core.trade_planner import (
    ZERO,
    OrderLegV1,
    OrderPlanV1,
    PositionContextV1,
    SymbolTradingRulesV1,
    closing_side_for_position,
    format_decimal,
    normalize_quantity,
    parse_decimal,
    plan_trade,
    size_protective_legs_for_filled_qty,
)

from .trade_contracts import (
    DEFAULT_TRADE_MODE,
    ExecutionResultV1,
    LegExecutionResultV1,
    TradeAction,
    TradeConfirmationV1,
    TradeExecutionError,
    TradeIntentV1,
    TradeMode,
    TradeOrderAckLike,
    TradeOrderRequestV1,
    TradeOrderState,
    TradeTransport,
    canonical_decimal_str,
    verify_confirmation_callback_hmac,
)
from .trade_store import TradeExecutionStore

_ACTIVE_PROTECTION_STATES = frozenset(
    {
        TradeOrderState.ACKNOWLEDGED,
        TradeOrderState.PARTIALLY_FILLED,
        TradeOrderState.FILLED,
    }
)


def make_client_order_id(intent_id: str, revision: int, leg_index: int, role: str) -> str:
    """Deterministic Binance-safe client_order_id (<= 36 chars, [A-Za-z0-9_-])."""
    token = digest(["QUANT_V14_ORDER", intent_id, revision, leg_index, role])[:20]
    return f"q14_{token}_{leg_index}"


def _now_ms_default() -> int:
    return int(time.time() * 1000)


def _dec_or_zero(value: str | Decimal | None) -> Decimal:
    if value is None:
        return ZERO
    parsed = parse_decimal(value, "qty")
    return parsed if parsed is not None else ZERO


def _resolve_ack_state(ack: TradeOrderAckLike, requested_qty: Decimal) -> TradeOrderState:
    """Map transport ack to TradeOrderState while strictly separating ACKNOWLEDGED from FILLED."""
    if bool(ack.ambiguous):
        return TradeOrderState.UNKNOWN

    raw = str(ack.status).strip().upper()
    executed = _dec_or_zero(ack.executed_qty)

    if raw in ("UNKNOWN", "TIMEOUT", "AMBIGUOUS"):
        return TradeOrderState.UNKNOWN
    if raw == "FILLED":
        return TradeOrderState.FILLED
    if raw == "PARTIALLY_FILLED":
        return TradeOrderState.PARTIALLY_FILLED
    if raw in ("NEW", "ACKNOWLEDGED", "ACCEPTED", "OPEN"):
        if executed > ZERO and requested_qty > ZERO:
            if executed >= requested_qty:
                return TradeOrderState.FILLED
            return TradeOrderState.PARTIALLY_FILLED
        return TradeOrderState.ACKNOWLEDGED
    if raw in ("CANCELED", "CANCELLED"):
        return TradeOrderState.CANCELED
    if raw in ("EXPIRED", "EXPIRED_IN_MATCH"):
        return TradeOrderState.EXPIRED
    if raw in ("REJECTED", "NOT_FOUND", "ERROR"):
        return TradeOrderState.REJECTED
    return TradeOrderState.UNKNOWN


def _leg_row_to_result(row: dict[str, Any], *, message: str = "") -> LegExecutionResultV1:
    return LegExecutionResultV1(
        leg_index=int(row["leg_index"]),
        role=str(row["role"]),
        client_order_id=str(row["client_order_id"]),
        exchange_order_id=row["exchange_order_id"],
        state=TradeOrderState(row["state"]),
        requested_qty=str(row["requested_qty"]),
        executed_qty=str(row["executed_qty"]),
        avg_price=row["avg_price"],
        is_algo=bool(row["is_algo"]),
        reduce_only=bool(row["reduce_only"]),
        error_code=row["error_code"],
        ambiguous=bool(row["ambiguous"]),
        message=message,
    )


def _compute_journal_link_id(
    intent_id: str,
    revision: int,
    leg_results: tuple[LegExecutionResultV1, ...],
) -> str | None:
    """Stable journal link ID for reconciled fills without blending research outcomes."""
    filled_exchange_ids = sorted(
        {
            leg.exchange_order_id
            for leg in leg_results
            if leg.exchange_order_id
            and (_dec_or_zero(leg.executed_qty) > ZERO or leg.state in (TradeOrderState.PARTIALLY_FILLED, TradeOrderState.FILLED))
        }
    )
    if not filled_exchange_ids:
        return None
    short = digest(["QUANT_TRADE_JOURNAL_LINK_V1", intent_id, revision, filled_exchange_ids])[:24]
    return f"jlnk_{short}"


def _resize_protection_without_rules(
    planned_legs: tuple[OrderLegV1, ...],
    confirmed_qty: Decimal,
    planned_entry_qty: Decimal,
) -> tuple[OrderLegV1, ...]:
    """Fallback deterministic protective sizing when SymbolTradingRulesV1 is omitted at execution."""
    if confirmed_qty <= ZERO:
        return ()
    ratio = (confirmed_qty / planned_entry_qty) if planned_entry_qty > ZERO else Decimal("1")
    if ratio > Decimal("1"):
        ratio = Decimal("1")

    tp_legs = [leg for leg in planned_legs if leg.role == "TP"]
    sl_legs = [leg for leg in planned_legs if leg.role == "SL"]
    resized: list[OrderLegV1] = []

    if tp_legs:
        remaining = confirmed_qty
        for idx, leg in enumerate(tp_legs):
            if remaining <= ZERO:
                break
            if idx == len(tp_legs) - 1 and sum((l.quantity for l in tp_legs), ZERO) >= planned_entry_qty:
                qty = remaining
            else:
                qty = min(remaining, (leg.quantity * ratio).normalize())
            if qty > ZERO:
                resized.append(replace(leg, quantity=qty, reduce_only=True, is_algo=True))
                remaining -= qty

    for sl_leg in sl_legs:
        resized.append(replace(sl_leg, quantity=confirmed_qty, reduce_only=True, is_algo=True))

    return tuple(resized)


class TradeCoordinator:
    """Owner-confirmed trade execution coordinator backed by durable SQLite state."""

    def __init__(
        self,
        store: TradeExecutionStore,
        transport: TradeTransport | None = None,
        *,
        mode: TradeMode = DEFAULT_TRADE_MODE,
        trade_api_key_configured: bool = False,
        live_trading_authorized: bool = False,
        action_signing_key: bytes | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self.store = store
        self.transport = transport
        self.mode = mode if isinstance(mode, TradeMode) else TradeMode(mode)
        self.trade_api_key_configured = bool(trade_api_key_configured)
        self.live_trading_authorized = bool(live_trading_authorized)
        self._action_signing_key = action_signing_key
        self._clock_ms = clock_ms or _now_ms_default

    def _now_ms(self) -> int:
        return int(self._clock_ms())

    def _assert_execution_mode_allowed(self) -> TradeTransport:
        """Fail closed in DISABLED mode or unauthorized LIVE mode BEFORE any signing or transport call."""
        if self.mode == TradeMode.DISABLED:
            raise TradeExecutionError(
                "TRADE_MODE_DISABLED",
                "Execution blocked: TRADE_MODE=DISABLED (fail closed before signing/network I/O)",
            )
        if self.mode == TradeMode.LIVE_OWNER_CONFIRMED:
            if not self.trade_api_key_configured or not self.live_trading_authorized:
                raise TradeExecutionError(
                    "TRADE_LIVE_NOT_AUTHORIZED",
                    "LIVE_OWNER_CONFIRMED requires explicit Owner live authorization and dedicated trade credentials",
                )
        if self.transport is None:
            raise TradeExecutionError("TRADE_TRANSPORT_UNCONFIGURED", f"mode={self.mode.value}")
        if self.transport.mode != self.mode:
            raise TradeExecutionError("TRADE_TRANSPORT_MODE_MISMATCH", f"mode={self.mode.value}")
        return self.transport

    def draft_intent(self, intent: TradeIntentV1) -> TradeIntentV1:
        """Persist a drafted TradeIntentV1 in DRAFT state (offline, no transport I/O)."""
        self.store.save_intent(
            intent,
            state=TradeOrderState.DRAFT,
            mode=self.mode,
            now_ms=self._now_ms(),
            reason="INTENT_DRAFTED",
        )
        return intent

    def preview_intent(
        self,
        intent: TradeIntentV1,
        rules: SymbolTradingRulesV1,
        *,
        position: PositionContextV1 | None = None,
        reference_price: str | Decimal | None = None,
    ) -> OrderPlanV1:
        """Deterministically plan, validate, and persist a TradeIntentV1 -> PREVIEWED (or REJECTED)."""
        now_ms = self._now_ms()
        self.store.save_intent(
            intent,
            state=TradeOrderState.DRAFT,
            mode=self.mode,
            now_ms=now_ms,
            reason="INTENT_DRAFTED",
        )
        plan = plan_trade(
            intent_id=intent.intent_id,
            revision=intent.revision,
            account_scope=intent.account_scope,
            symbol=intent.symbol,
            action=intent.action.value,
            side=intent.side,
            order_type=intent.order_type,
            quantity=intent.quantity,
            rules=rules,
            price=intent.price,
            tp_targets=intent.tp_targets,
            sl_price=intent.sl_price,
            position=position,
            position_side=intent.position_side,
            time_in_force=intent.time_in_force,
            target_order_id=intent.target_order_id,
            target_client_order_id=intent.target_client_order_id,
            existing_protection_order_ids=intent.existing_protection_order_ids,
            reduce_only=intent.reduce_only,
            reference_price=reference_price,
        )
        target_state = TradeOrderState.PREVIEWED if plan.valid else TradeOrderState.REJECTED
        self.store.save_plan(
            plan,
            new_intent_state=target_state,
            mode=self.mode,
            now_ms=now_ms,
            reason="PLAN_PREVIEWED" if plan.valid else "PLAN_VALIDATION_REJECTED",
        )
        return plan

    def _verify_confirmation_binding(
        self,
        confirmation: TradeConfirmationV1,
        intent: TradeIntentV1,
        plan: OrderPlanV1,
    ) -> None:
        """Invariant 1: verify exact binding to (intent_id, revision, plan_sha256, account_scope, symbol, action, legs)."""
        if not plan.valid:
            raise TradeExecutionError("TRADE_PLAN_INVALID", ",".join(plan.rejection_reasons))

        recomputed_sha = plan.recompute_plan_sha256()
        if not hmac.compare_digest(recomputed_sha, plan.plan_sha256):
            raise TradeExecutionError("TRADE_PLAN_TAMPERED", "persisted plan_sha256 does not match canonical legs")
        if not hmac.compare_digest(confirmation.plan_sha256, recomputed_sha):
            raise TradeExecutionError("CONFIRMATION_PLAN_SHA256_MISMATCH", "confirmation plan_sha256 mismatch")

        if (
            intent.intent_id != plan.intent_id
            or intent.revision != plan.revision
            or intent.account_scope != plan.account_scope
            or intent.symbol != plan.symbol
            or intent.action.value != plan.action
        ):
            raise TradeExecutionError("CONFIRMATION_BINDING_MISMATCH", "intent/plan identity mismatch")

        if confirmation.account_scope is not None and confirmation.account_scope != plan.account_scope:
            raise TradeExecutionError("CONFIRMATION_BINDING_MISMATCH", "account_scope mismatch")
        if confirmation.symbol is not None and confirmation.symbol != plan.symbol:
            raise TradeExecutionError("CONFIRMATION_BINDING_MISMATCH", "symbol mismatch")
        if confirmation.action is not None and confirmation.action != intent.action:
            raise TradeExecutionError("CONFIRMATION_BINDING_MISMATCH", "action mismatch")
        if confirmation.legs_sha256 is not None and not hmac.compare_digest(confirmation.legs_sha256, plan.legs_sha256):
            raise TradeExecutionError("CONFIRMATION_BINDING_MISMATCH", "legs_sha256 mismatch")

    def confirm_and_execute(
        self,
        confirmation: TradeConfirmationV1,
        *,
        rules: SymbolTradingRulesV1 | None = None,
        position: PositionContextV1 | None = None,
        supports_overlap_replace: bool = True,
        allow_unguarded_cancel_first: bool = False,
    ) -> ExecutionResultV1:
        """Verify Owner confirmation and execute the bound plan reliably."""
        transport = self._assert_execution_mode_allowed()

        if self._action_signing_key is not None:
            if not verify_confirmation_callback_hmac(self._action_signing_key, confirmation):
                raise TradeExecutionError("CONFIRMATION_HMAC_INVALID", "callback_hmac verification failed")

        intent_rec = self.store.get_intent_record(confirmation.intent_id, confirmation.revision)
        if intent_rec is None:
            raise TradeExecutionError("TRADE_INTENT_NOT_FOUND", f"{confirmation.intent_id}:{confirmation.revision}")
        intent, _, _ = intent_rec

        plan = self.store.get_plan(confirmation.intent_id, confirmation.revision)
        if plan is None:
            raise TradeExecutionError("TRADE_PLAN_NOT_FOUND", f"{confirmation.intent_id}:{confirmation.revision}")

        self._verify_confirmation_binding(confirmation, intent, plan)

        now_ms = self._now_ms()
        record_status, _ = self.store.record_confirmation(
            confirmation,
            account_scope=plan.account_scope,
            symbol=plan.symbol,
            action=plan.action,
            legs_sha256=plan.legs_sha256,
            mode=self.mode,
            now_ms=now_ms,
        )

        # Invariant 2: duplicate callback token or repeated confirmation is idempotent and never duplicates orders.
        if record_status == "DUPLICATE":
            existing_result = self.store.get_execution_result(confirmation.intent_id, confirmation.revision)
            if existing_result is not None:
                return replace(existing_result, duplicate_confirmation=True)
            reconstructed = self._build_result_from_store(
                intent=intent,
                plan=plan,
                confirmation_id=confirmation.confirmation_id,
                duplicate_confirmation=True,
                message="DUPLICATE_CONFIRMATION_REPLAYED",
            )
            return reconstructed

        if intent.action in (TradeAction.OPEN_POSITION, TradeAction.ADD_POSITION):
            result = self._execute_entry_and_protection(
                transport=transport,
                intent=intent,
                plan=plan,
                confirmation=confirmation,
                rules=rules,
                position=position,
            )
        elif intent.action in (TradeAction.REDUCE_POSITION, TradeAction.CLOSE_POSITION):
            result = self._execute_reduce_or_close(
                transport=transport,
                intent=intent,
                plan=plan,
                confirmation=confirmation,
                rules=rules,
                position=position,
            )
        elif intent.action == TradeAction.AMEND_ORDER:
            result = self._execute_amend(
                transport=transport,
                intent=intent,
                plan=plan,
                confirmation=confirmation,
            )
        elif intent.action == TradeAction.CANCEL_ORDER:
            result = self._execute_cancel(
                transport=transport,
                intent=intent,
                plan=plan,
                confirmation=confirmation,
            )
        elif intent.action == TradeAction.SET_TP_SL:
            result = self._execute_set_tp_sl(
                transport=transport,
                intent=intent,
                plan=plan,
                confirmation=confirmation,
                rules=rules,
                position=position,
            )
        elif intent.action == TradeAction.REPLACE_TP_SL:
            result = self._execute_replace_tp_sl(
                transport=transport,
                intent=intent,
                plan=plan,
                confirmation=confirmation,
                rules=rules,
                position=position,
                supports_overlap_replace=supports_overlap_replace,
                allow_unguarded_cancel_first=allow_unguarded_cancel_first,
            )
        else:
            raise TradeExecutionError("UNSUPPORTED_TRADE_ACTION", str(intent.action))

        final_ms = self._now_ms()
        self.store.update_intent_state(
            intent.intent_id,
            intent.revision,
            result.state,
            reason="EXECUTION_COMPLETED",
            detail={
                "partial_failure": result.partial_failure,
                "reconcile_required": result.reconcile_required,
                "unguarded_window": result.unguarded_window,
            },
            now_ms=final_ms,
            mode=self.mode,
        )
        self.store.save_execution_result(result, now_ms=final_ms)
        return result

    def _submit_and_reconcile_leg(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        leg: OrderLegV1,
    ) -> LegExecutionResultV1:
        """Persist SUBMITTING before calling transport (Invariant 3); reconcile on timeout/UNKNOWN (Invariant 4)."""
        client_order_id = make_client_order_id(intent.intent_id, intent.revision, leg.leg_index, leg.role)
        req_qty_str = format_decimal(leg.quantity) or "0"
        price_str = format_decimal(leg.price)
        stop_price_str = format_decimal(leg.stop_price)

        created, existing_row = self.store.persist_leg_submitting(
            intent_id=intent.intent_id,
            revision=intent.revision,
            leg_index=leg.leg_index,
            role=leg.role,
            client_order_id=client_order_id,
            symbol=leg.symbol,
            side=leg.side,
            position_side=leg.position_side,
            order_type=leg.order_type,
            requested_qty=req_qty_str,
            price=price_str,
            stop_price=stop_price_str,
            reduce_only=leg.reduce_only,
            time_in_force=leg.time_in_force,
            is_algo=leg.is_algo,
            target_order_id=leg.target_order_id,
            target_client_order_id=leg.target_client_order_id,
            mode=self.mode,
            now_ms=self._now_ms(),
        )

        # Never resubmit an already-persisted leg; reconcile if unresolved.
        if not created:
            existing_state = TradeOrderState(existing_row["state"])
            if existing_state in (TradeOrderState.SUBMITTING, TradeOrderState.UNKNOWN):
                return self._reconcile_leg_row(transport, existing_row)
            return _leg_row_to_result(existing_row, message="LEG_ALREADY_PERSISTED")

        request = TradeOrderRequestV1(
            client_order_id=client_order_id,
            symbol=leg.symbol,
            side=leg.side,
            position_side=leg.position_side,
            order_type=leg.order_type,
            quantity=req_qty_str,
            price=price_str,
            stop_price=stop_price_str,
            reduce_only=leg.reduce_only,
            time_in_force=leg.time_in_force,
            is_algo=leg.is_algo,
        )

        try:
            ack = transport.submit_order(request)
        except Exception as exc:
            unknown_row = self.store.update_leg_state(
                client_order_id=client_order_id,
                state=TradeOrderState.UNKNOWN,
                error_code=type(exc).__name__,
                ambiguous=True,
                reason="TRANSPORT_SUBMIT_EXCEPTION",
                detail={"exception": type(exc).__name__, "message": str(exc)},
                now_ms=self._now_ms(),
            )
            return self._reconcile_leg_row(transport, unknown_row)

        resolved_state = _resolve_ack_state(ack, leg.quantity)
        exec_qty = canonical_decimal_str(ack.executed_qty, "executed_qty") or "0"
        avg_price = canonical_decimal_str(ack.avg_price, "avg_price", allow_none=True)

        updated_row = self.store.update_leg_state(
            client_order_id=client_order_id,
            state=resolved_state,
            exchange_order_id=ack.exchange_order_id,
            executed_qty=exec_qty,
            avg_price=avg_price,
            error_code=ack.error_code,
            ambiguous=bool(ack.ambiguous) or resolved_state == TradeOrderState.UNKNOWN,
            reason="TRANSPORT_SUBMIT_ACK",
            detail={"status": str(ack.status), "ambiguous": bool(ack.ambiguous)},
            now_ms=self._now_ms(),
        )

        if resolved_state == TradeOrderState.UNKNOWN or bool(ack.ambiguous):
            return self._reconcile_leg_row(transport, updated_row)

        return _leg_row_to_result(updated_row, message=f"LEG_{resolved_state.value}")

    def _cancel_and_reconcile_leg(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        leg: OrderLegV1,
    ) -> LegExecutionResultV1:
        """Persist SUBMITTING before calling cancel_order; reconcile on ambiguity without blind resubmit."""
        client_order_id = make_client_order_id(intent.intent_id, intent.revision, leg.leg_index, leg.role)
        created, existing_row = self.store.persist_leg_submitting(
            intent_id=intent.intent_id,
            revision=intent.revision,
            leg_index=leg.leg_index,
            role=leg.role,
            client_order_id=client_order_id,
            symbol=leg.symbol,
            side=leg.side,
            position_side=leg.position_side,
            order_type=leg.order_type,
            requested_qty="0",
            price=None,
            stop_price=None,
            reduce_only=True,
            time_in_force=None,
            is_algo=leg.is_algo,
            target_order_id=leg.target_order_id,
            target_client_order_id=leg.target_client_order_id,
            mode=self.mode,
            now_ms=self._now_ms(),
        )
        if not created:
            existing_state = TradeOrderState(existing_row["state"])
            if existing_state in (TradeOrderState.SUBMITTING, TradeOrderState.UNKNOWN):
                return self._reconcile_leg_row(transport, existing_row)
            return _leg_row_to_result(existing_row, message="CANCEL_LEG_ALREADY_PERSISTED")

        try:
            ack = transport.cancel_order(
                symbol=leg.symbol,
                client_order_id=leg.target_client_order_id,
                exchange_order_id=leg.target_order_id,
                is_algo=leg.is_algo,
            )
        except Exception as exc:
            unknown_row = self.store.update_leg_state(
                client_order_id=client_order_id,
                state=TradeOrderState.UNKNOWN,
                exchange_order_id=leg.target_order_id,
                error_code=type(exc).__name__,
                ambiguous=True,
                reason="TRANSPORT_CANCEL_EXCEPTION",
                detail={"exception": type(exc).__name__, "message": str(exc)},
                now_ms=self._now_ms(),
            )
            return self._reconcile_leg_row(transport, unknown_row)

        resolved_state = _resolve_ack_state(ack, ZERO)
        updated_row = self.store.update_leg_state(
            client_order_id=client_order_id,
            state=resolved_state,
            exchange_order_id=ack.exchange_order_id or leg.target_order_id,
            executed_qty=canonical_decimal_str(ack.executed_qty, "executed_qty") or "0",
            avg_price=canonical_decimal_str(ack.avg_price, "avg_price", allow_none=True),
            error_code=ack.error_code,
            ambiguous=bool(ack.ambiguous) or resolved_state == TradeOrderState.UNKNOWN,
            reason="TRANSPORT_CANCEL_ACK",
            detail={"status": str(ack.status)},
            now_ms=self._now_ms(),
        )
        if resolved_state == TradeOrderState.UNKNOWN or bool(ack.ambiguous):
            return self._reconcile_leg_row(transport, updated_row)
        return _leg_row_to_result(updated_row, message=f"CANCEL_{resolved_state.value}")

    def _amend_and_reconcile_leg(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        leg: OrderLegV1,
    ) -> LegExecutionResultV1:
        """Persist SUBMITTING before calling amend_order; reconcile on ambiguity."""
        client_order_id = make_client_order_id(intent.intent_id, intent.revision, leg.leg_index, leg.role)
        req_qty_str = format_decimal(leg.quantity) or "0"
        price_str = format_decimal(leg.price) or "0"
        created, existing_row = self.store.persist_leg_submitting(
            intent_id=intent.intent_id,
            revision=intent.revision,
            leg_index=leg.leg_index,
            role=leg.role,
            client_order_id=client_order_id,
            symbol=leg.symbol,
            side=leg.side,
            position_side=leg.position_side,
            order_type=leg.order_type,
            requested_qty=req_qty_str,
            price=price_str,
            stop_price=None,
            reduce_only=leg.reduce_only,
            time_in_force=leg.time_in_force,
            is_algo=False,
            target_order_id=leg.target_order_id,
            target_client_order_id=leg.target_client_order_id,
            mode=self.mode,
            now_ms=self._now_ms(),
        )
        if not created:
            existing_state = TradeOrderState(existing_row["state"])
            if existing_state in (TradeOrderState.SUBMITTING, TradeOrderState.UNKNOWN):
                return self._reconcile_leg_row(transport, existing_row)
            return _leg_row_to_result(existing_row, message="AMEND_LEG_ALREADY_PERSISTED")

        try:
            ack = transport.amend_order(
                symbol=leg.symbol,
                client_order_id=leg.target_client_order_id,
                exchange_order_id=leg.target_order_id,
                side=leg.side,
                quantity=req_qty_str,
                price=price_str,
            )
        except Exception as exc:
            unknown_row = self.store.update_leg_state(
                client_order_id=client_order_id,
                state=TradeOrderState.UNKNOWN,
                exchange_order_id=leg.target_order_id,
                error_code=type(exc).__name__,
                ambiguous=True,
                reason="TRANSPORT_AMEND_EXCEPTION",
                detail={"exception": type(exc).__name__, "message": str(exc)},
                now_ms=self._now_ms(),
            )
            return self._reconcile_leg_row(transport, unknown_row)

        resolved_state = _resolve_ack_state(ack, leg.quantity)
        updated_row = self.store.update_leg_state(
            client_order_id=client_order_id,
            state=resolved_state,
            exchange_order_id=ack.exchange_order_id or leg.target_order_id,
            executed_qty=canonical_decimal_str(ack.executed_qty, "executed_qty") or "0",
            avg_price=canonical_decimal_str(ack.avg_price, "avg_price", allow_none=True),
            error_code=ack.error_code,
            ambiguous=bool(ack.ambiguous) or resolved_state == TradeOrderState.UNKNOWN,
            reason="TRANSPORT_AMEND_ACK",
            detail={"status": str(ack.status)},
            now_ms=self._now_ms(),
        )
        if resolved_state == TradeOrderState.UNKNOWN or bool(ack.ambiguous):
            return self._reconcile_leg_row(transport, updated_row)
        return _leg_row_to_result(updated_row, message=f"AMEND_{resolved_state.value}")

    def _reconcile_leg_row(
        self,
        transport: TradeTransport,
        row: dict[str, Any],
    ) -> LegExecutionResultV1:
        """Invariant 4 & 10: Query exchange truth by client_order_id / exchange_order_id; never resubmit."""
        client_order_id = str(row["client_order_id"])
        targets_existing = str(row["role"]) in ("CANCEL", "CANCEL_PROTECTION", "AMEND")
        if targets_existing:
            query_client_id = row.get("target_client_order_id")
            query_exch_id = row["exchange_order_id"] or row["target_order_id"]
        else:
            query_client_id = client_order_id
            query_exch_id = row["exchange_order_id"]

        try:
            ack = transport.query_order(
                symbol=str(row["symbol"]),
                client_order_id=query_client_id,
                exchange_order_id=query_exch_id,
                is_algo=bool(row["is_algo"]),
            )
        except Exception as exc:
            still_unknown = self.store.update_leg_state(
                client_order_id=client_order_id,
                state=TradeOrderState.UNKNOWN,
                error_code=f"RECONCILE_{type(exc).__name__}",
                ambiguous=True,
                reason="RECONCILE_QUERY_FAILED",
                detail={"exception": type(exc).__name__, "message": str(exc)},
                now_ms=self._now_ms(),
            )
            return _leg_row_to_result(still_unknown, message="RECONCILE_QUERY_FAILED")

        req_qty = _dec_or_zero(row["requested_qty"])
        resolved_state = _resolve_ack_state(ack, req_qty)
        exec_qty = canonical_decimal_str(ack.executed_qty, "executed_qty") or "0"
        avg_price = canonical_decimal_str(ack.avg_price, "avg_price", allow_none=True)
        still_ambiguous = bool(ack.ambiguous) or resolved_state == TradeOrderState.UNKNOWN

        updated = self.store.update_leg_state(
            client_order_id=client_order_id,
            state=resolved_state,
            exchange_order_id=ack.exchange_order_id or row["exchange_order_id"],
            executed_qty=exec_qty,
            avg_price=avg_price,
            error_code=ack.error_code,
            ambiguous=still_ambiguous,
            reason="RECONCILE_QUERY_RESOLVED",
            detail={"status": str(ack.status), "ambiguous": still_ambiguous},
            now_ms=self._now_ms(),
        )
        return _leg_row_to_result(updated, message=f"RECONCILED_{resolved_state.value}")

    def _execute_entry_and_protection(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        plan: OrderPlanV1,
        confirmation: TradeConfirmationV1,
        rules: SymbolTradingRulesV1 | None,
        position: PositionContextV1 | None,
    ) -> ExecutionResultV1:
        entry_legs = [leg for leg in plan.legs if leg.role in ("ENTRY", "ADD")]
        prot_legs = tuple(leg for leg in plan.legs if leg.role in ("TP", "SL"))
        if len(entry_legs) != 1:
            raise TradeExecutionError("TRADE_PLAN_INVALID", "entry plan must have exactly one ENTRY/ADD leg")
        entry_leg = entry_legs[0]

        entry_res = self._submit_and_reconcile_leg(transport=transport, intent=intent, leg=entry_leg)
        leg_results: list[LegExecutionResultV1] = [entry_res]

        if entry_res.state in (TradeOrderState.REJECTED, TradeOrderState.CANCELED, TradeOrderState.EXPIRED):
            return ExecutionResultV1(
                intent_id=intent.intent_id,
                revision=intent.revision,
                state=entry_res.state,
                mode=self.mode,
                leg_results=tuple(leg_results),
                partial_failure=False,
                reconcile_required=False,
                journal_link_id=None,
                message=f"ENTRY_{entry_res.state.value}; protective legs not submitted",
                plan_sha256=plan.plan_sha256,
                confirmation_id=confirmation.confirmation_id,
            )

        if entry_res.state == TradeOrderState.UNKNOWN:
            return ExecutionResultV1(
                intent_id=intent.intent_id,
                revision=intent.revision,
                state=TradeOrderState.UNKNOWN,
                mode=self.mode,
                leg_results=tuple(leg_results),
                partial_failure=False,
                reconcile_required=True,
                journal_link_id=None,
                message="ENTRY_UNKNOWN_RECONCILE_REQUIRED; protective legs deferred",
                plan_sha256=plan.plan_sha256,
                confirmation_id=confirmation.confirmation_id,
            )

        # Invariant 5: ACKNOWLEDGED is strictly distinct from FILLED.
        filled_qty = _dec_or_zero(entry_res.executed_qty)
        if entry_res.state == TradeOrderState.ACKNOWLEDGED or filled_qty <= ZERO:
            return ExecutionResultV1(
                intent_id=intent.intent_id,
                revision=intent.revision,
                state=TradeOrderState.ACKNOWLEDGED,
                mode=self.mode,
                leg_results=tuple(leg_results),
                partial_failure=False,
                reconcile_required=bool(prot_legs),
                journal_link_id=None,
                message=(
                    "ENTRY_ACKNOWLEDGED_UNFILLED; protective legs awaiting confirmed fill"
                    if prot_legs
                    else "ENTRY_ACKNOWLEDGED_UNFILLED"
                ),
                plan_sha256=plan.plan_sha256,
                confirmation_id=confirmation.confirmation_id,
            )

        # Invariant 7: Size protective TP/SL orders against ACTUAL confirmed position quantity.
        partial_failure = False
        reconcile_required = entry_res.state == TradeOrderState.PARTIALLY_FILLED
        failed_prot_roles: list[str] = []

        if prot_legs:
            confirmed_pos_qty = filled_qty
            if intent.action == TradeAction.ADD_POSITION and position is not None and position.position_qty > ZERO:
                confirmed_pos_qty = position.position_qty + filled_qty

            if rules is not None:
                sized_prot_legs = size_protective_legs_for_filled_qty(prot_legs, confirmed_pos_qty, rules)
            else:
                planned_base = (
                    position.position_qty + entry_leg.quantity
                    if intent.action == TradeAction.ADD_POSITION
                    and position is not None
                    and position.position_qty > ZERO
                    else entry_leg.quantity
                )
                sized_prot_legs = _resize_protection_without_rules(prot_legs, confirmed_pos_qty, planned_base)

            if not sized_prot_legs:
                # Filled quantity was too small to meet min_qty for protection: report truthfully!
                partial_failure = True
                reconcile_required = True
                failed_prot_roles.append("PROTECTION_BELOW_MIN_QTY")
            else:
                for p_leg in sized_prot_legs:
                    p_res = self._submit_and_reconcile_leg(transport=transport, intent=intent, leg=p_leg)
                    leg_results.append(p_res)
                    if p_res.state not in _ACTIVE_PROTECTION_STATES:
                        partial_failure = True
                        reconcile_required = True
                        failed_prot_roles.append(f"{p_leg.label or p_leg.role}:{p_res.state.value}")

        results_tuple = tuple(leg_results)
        journal_link_id = _compute_journal_link_id(intent.intent_id, intent.revision, results_tuple)

        # Invariant 8: Report non-atomic entry + protection partial failures truthfully.
        if partial_failure:
            msg = (
                f"PARTIAL_FAILURE: entry {entry_res.state.value} (executed_qty={entry_res.executed_qty}) "
                f"but protective leg(s) failed ({', '.join(failed_prot_roles)}); NOT fully protected"
            )
        elif prot_legs:
            msg = (
                f"ENTRY_{entry_res.state.value} (executed_qty={entry_res.executed_qty}) "
                f"with protective legs acknowledged for confirmed quantity"
            )
        else:
            msg = f"ENTRY_{entry_res.state.value} (executed_qty={entry_res.executed_qty})"

        return ExecutionResultV1(
            intent_id=intent.intent_id,
            revision=intent.revision,
            state=entry_res.state,
            mode=self.mode,
            leg_results=results_tuple,
            partial_failure=partial_failure,
            reconcile_required=reconcile_required,
            journal_link_id=journal_link_id,
            message=msg,
            plan_sha256=plan.plan_sha256,
            confirmation_id=confirmation.confirmation_id,
        )

    def _execute_reduce_or_close(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        plan: OrderPlanV1,
        confirmation: TradeConfirmationV1,
        rules: SymbolTradingRulesV1 | None,
        position: PositionContextV1 | None,
    ) -> ExecutionResultV1:
        """Invariant 6: enforce reduce_only / capped quantity; cannot reverse or enlarge position."""
        leg_results: list[LegExecutionResultV1] = []
        for leg in plan.legs:
            if not leg.reduce_only:
                raise TradeExecutionError("REDUCE_ONLY_REQUIRED", f"leg {leg.leg_index} missing reduce_only=True")

            effective_leg = leg
            if position is not None:
                if position.position_qty <= ZERO or position.position_side is None:
                    raise TradeExecutionError("NO_OPEN_POSITION_TO_REDUCE", intent.symbol)
                required_side = closing_side_for_position(position.position_side)
                if leg.side != required_side:
                    raise TradeExecutionError(
                        "REDUCE_SIDE_WOULD_ENLARGE_POSITION",
                        f"position={position.position_side} leg_side={leg.side}",
                    )
                capped = min(leg.quantity, position.position_qty)
                if rules is not None:
                    capped = normalize_quantity(capped, rules.step_size)
                if capped <= ZERO:
                    raise TradeExecutionError("REDUCE_QTY_BELOW_MIN", intent.symbol)
                effective_leg = replace(leg, quantity=capped, reduce_only=True)

            res = self._submit_and_reconcile_leg(transport=transport, intent=intent, leg=effective_leg)
            leg_results.append(res)

        results_tuple = tuple(leg_results)
        primary = results_tuple[0]
        reconcile_required = any(r.state in (TradeOrderState.UNKNOWN, TradeOrderState.SUBMITTING) for r in results_tuple)
        journal_link_id = _compute_journal_link_id(intent.intent_id, intent.revision, results_tuple)
        return ExecutionResultV1(
            intent_id=intent.intent_id,
            revision=intent.revision,
            state=primary.state,
            mode=self.mode,
            leg_results=results_tuple,
            partial_failure=False,
            reconcile_required=reconcile_required,
            journal_link_id=journal_link_id,
            message=f"{intent.action.value}_{primary.state.value}",
            plan_sha256=plan.plan_sha256,
            confirmation_id=confirmation.confirmation_id,
        )

    def _execute_amend(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        plan: OrderPlanV1,
        confirmation: TradeConfirmationV1,
    ) -> ExecutionResultV1:
        res = self._amend_and_reconcile_leg(transport=transport, intent=intent, leg=plan.legs[0])
        results_tuple = (res,)
        return ExecutionResultV1(
            intent_id=intent.intent_id,
            revision=intent.revision,
            state=res.state,
            mode=self.mode,
            leg_results=results_tuple,
            partial_failure=False,
            reconcile_required=res.state == TradeOrderState.UNKNOWN,
            journal_link_id=_compute_journal_link_id(intent.intent_id, intent.revision, results_tuple),
            message=f"AMEND_ORDER_{res.state.value}",
            plan_sha256=plan.plan_sha256,
            confirmation_id=confirmation.confirmation_id,
        )

    def _execute_cancel(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        plan: OrderPlanV1,
        confirmation: TradeConfirmationV1,
    ) -> ExecutionResultV1:
        res = self._cancel_and_reconcile_leg(transport=transport, intent=intent, leg=plan.legs[0])
        results_tuple = (res,)
        return ExecutionResultV1(
            intent_id=intent.intent_id,
            revision=intent.revision,
            state=res.state,
            mode=self.mode,
            leg_results=results_tuple,
            partial_failure=False,
            reconcile_required=res.state == TradeOrderState.UNKNOWN,
            journal_link_id=None,
            message=f"CANCEL_ORDER_{res.state.value}",
            plan_sha256=plan.plan_sha256,
            confirmation_id=confirmation.confirmation_id,
        )

    def _execute_set_tp_sl(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        plan: OrderPlanV1,
        confirmation: TradeConfirmationV1,
        rules: SymbolTradingRulesV1 | None,
        position: PositionContextV1 | None,
    ) -> ExecutionResultV1:
        prot_legs = tuple(leg for leg in plan.legs if leg.role in ("TP", "SL"))
        if position is not None and position.position_qty > ZERO:
            if rules is not None:
                prot_legs = size_protective_legs_for_filled_qty(prot_legs, position.position_qty, rules)
            else:
                max_planned = max((leg.quantity for leg in prot_legs), default=ZERO)
                if position.position_qty < max_planned:
                    prot_legs = _resize_protection_without_rules(prot_legs, position.position_qty, max_planned)

        leg_results: list[LegExecutionResultV1] = []
        for leg in prot_legs:
            leg_results.append(self._submit_and_reconcile_leg(transport=transport, intent=intent, leg=leg))

        results_tuple = tuple(leg_results)
        ok_count = sum(1 for r in results_tuple if r.state in _ACTIVE_PROTECTION_STATES)
        fail_count = len(results_tuple) - ok_count
        partial_failure = ok_count > 0 and fail_count > 0
        reconcile_required = any(r.state == TradeOrderState.UNKNOWN for r in results_tuple) or partial_failure
        if ok_count == len(results_tuple) and ok_count > 0:
            overall_state = TradeOrderState.ACKNOWLEDGED
            msg = "SET_TP_SL_ACKNOWLEDGED"
        elif any(r.state == TradeOrderState.UNKNOWN for r in results_tuple):
            overall_state = TradeOrderState.UNKNOWN
            msg = "SET_TP_SL_PARTIAL_OR_UNKNOWN"
        else:
            overall_state = TradeOrderState.REJECTED
            msg = "SET_TP_SL_FAILED" if not partial_failure else "SET_TP_SL_PARTIAL_FAILURE"

        return ExecutionResultV1(
            intent_id=intent.intent_id,
            revision=intent.revision,
            state=overall_state,
            mode=self.mode,
            leg_results=results_tuple,
            partial_failure=partial_failure,
            reconcile_required=reconcile_required,
            journal_link_id=None,
            message=msg,
            plan_sha256=plan.plan_sha256,
            confirmation_id=confirmation.confirmation_id,
        )

    def _execute_replace_tp_sl(
        self,
        *,
        transport: TradeTransport,
        intent: TradeIntentV1,
        plan: OrderPlanV1,
        confirmation: TradeConfirmationV1,
        rules: SymbolTradingRulesV1 | None,
        position: PositionContextV1 | None,
        supports_overlap_replace: bool,
        allow_unguarded_cancel_first: bool,
    ) -> ExecutionResultV1:
        """Invariant 9: submit & confirm replacement protection BEFORE canceling old protection.

        Never silently removes existing stops; explicitly reports any unguarded window when
        overlap replacement is unsupported and cancel-first is explicitly permitted.
        """
        new_prot_legs = tuple(leg for leg in plan.legs if leg.role in ("TP", "SL"))
        cancel_legs = tuple(leg for leg in plan.legs if leg.role == "CANCEL_PROTECTION")
        if not new_prot_legs:
            raise TradeExecutionError("REPLACE_PROTECTION_EMPTY", "cannot remove existing stops without replacement")

        if position is not None and position.position_qty > ZERO:
            if rules is not None:
                new_prot_legs = size_protective_legs_for_filled_qty(new_prot_legs, position.position_qty, rules)
            else:
                max_planned = max((leg.quantity for leg in new_prot_legs), default=ZERO)
                if position.position_qty < max_planned:
                    new_prot_legs = _resize_protection_without_rules(new_prot_legs, position.position_qty, max_planned)

        if not new_prot_legs:
            return ExecutionResultV1(
                intent_id=intent.intent_id,
                revision=intent.revision,
                state=TradeOrderState.REJECTED,
                mode=self.mode,
                leg_results=(),
                partial_failure=False,
                reconcile_required=True,
                journal_link_id=None,
                message="REPLACE_PROTECTION_BELOW_MIN_QTY_OLD_PROTECTION_PRESERVED",
                plan_sha256=plan.plan_sha256,
                confirmation_id=confirmation.confirmation_id,
                unguarded_window=False,
            )

        leg_results: list[LegExecutionResultV1] = []

        if not supports_overlap_replace:
            if not allow_unguarded_cancel_first:
                return ExecutionResultV1(
                    intent_id=intent.intent_id,
                    revision=intent.revision,
                    state=TradeOrderState.REJECTED,
                    mode=self.mode,
                    leg_results=(),
                    partial_failure=False,
                    reconcile_required=False,
                    journal_link_id=None,
                    message="REPLACE_OVERLAP_UNSUPPORTED_OLD_PROTECTION_PRESERVED",
                    plan_sha256=plan.plan_sha256,
                    confirmation_id=confirmation.confirmation_id,
                    unguarded_window=False,
                )

            # Cancel-first explicitly allowed: ALWAYS report unguarded_window=True truthfully.
            cancel_results: list[LegExecutionResultV1] = []
            for c_leg in cancel_legs:
                c_res = self._cancel_and_reconcile_leg(transport=transport, intent=intent, leg=c_leg)
                cancel_results.append(c_res)
                leg_results.append(c_res)

            new_results: list[LegExecutionResultV1] = []
            for p_leg in new_prot_legs:
                p_res = self._submit_and_reconcile_leg(transport=transport, intent=intent, leg=p_leg)
                new_results.append(p_res)
                leg_results.append(p_res)

            all_new_active = bool(new_results) and all(r.state in _ACTIVE_PROTECTION_STATES for r in new_results)
            any_unknown = any(r.state == TradeOrderState.UNKNOWN for r in leg_results)
            if all_new_active:
                return ExecutionResultV1(
                    intent_id=intent.intent_id,
                    revision=intent.revision,
                    state=TradeOrderState.ACKNOWLEDGED,
                    mode=self.mode,
                    leg_results=tuple(leg_results),
                    partial_failure=False,
                    reconcile_required=any_unknown,
                    journal_link_id=None,
                    message="REPLACE_TP_SL_COMPLETED_WITH_UNGUARDED_WINDOW",
                    plan_sha256=plan.plan_sha256,
                    confirmation_id=confirmation.confirmation_id,
                    unguarded_window=True,
                )
            return ExecutionResultV1(
                intent_id=intent.intent_id,
                revision=intent.revision,
                state=TradeOrderState.UNKNOWN if any_unknown else TradeOrderState.REJECTED,
                mode=self.mode,
                leg_results=tuple(leg_results),
                partial_failure=True,
                reconcile_required=True,
                journal_link_id=None,
                message="UNGUARDED_WINDOW_POSITION_UNGUARDED: old stops canceled but replacement failed",
                plan_sha256=plan.plan_sha256,
                confirmation_id=confirmation.confirmation_id,
                unguarded_window=True,
            )

        # Safe default: submit and confirm ALL replacement protective legs BEFORE canceling any old protection.
        new_results = []
        for p_leg in new_prot_legs:
            p_res = self._submit_and_reconcile_leg(transport=transport, intent=intent, leg=p_leg)
            new_results.append(p_res)
            leg_results.append(p_res)

        all_new_active = bool(new_results) and all(r.state in _ACTIVE_PROTECTION_STATES for r in new_results)
        if not all_new_active:
            # Never cancel old stops if replacement protection is not confirmed active!
            some_new_active = any(r.state in _ACTIVE_PROTECTION_STATES for r in new_results)
            any_unknown = any(r.state == TradeOrderState.UNKNOWN for r in new_results)
            return ExecutionResultV1(
                intent_id=intent.intent_id,
                revision=intent.revision,
                state=TradeOrderState.UNKNOWN if any_unknown else TradeOrderState.REJECTED,
                mode=self.mode,
                leg_results=tuple(leg_results),
                partial_failure=some_new_active,
                reconcile_required=some_new_active or any_unknown,
                journal_link_id=None,
                message="REPLACE_TP_SL_FAILED_OLD_PROTECTION_PRESERVED: old protection was NOT canceled",
                plan_sha256=plan.plan_sha256,
                confirmation_id=confirmation.confirmation_id,
                unguarded_window=False,
            )

        # Replacement confirmed active -> now cancel old protection orders.
        cancel_failures: list[str] = []
        for c_leg in cancel_legs:
            c_res = self._cancel_and_reconcile_leg(transport=transport, intent=intent, leg=c_leg)
            leg_results.append(c_res)
            if c_res.state not in (TradeOrderState.CANCELED, TradeOrderState.EXPIRED, TradeOrderState.FILLED):
                cancel_failures.append(f"{c_leg.target_order_id}:{c_res.state.value}")

        results_tuple = tuple(leg_results)
        if cancel_failures:
            return ExecutionResultV1(
                intent_id=intent.intent_id,
                revision=intent.revision,
                state=TradeOrderState.ACKNOWLEDGED,
                mode=self.mode,
                leg_results=results_tuple,
                partial_failure=True,
                reconcile_required=True,
                journal_link_id=None,
                message=(
                    "REPLACE_TP_SL_NEW_ACTIVE_OLD_CANCEL_INCOMPLETE: "
                    f"{', '.join(cancel_failures)}"
                ),
                plan_sha256=plan.plan_sha256,
                confirmation_id=confirmation.confirmation_id,
                unguarded_window=False,
            )

        return ExecutionResultV1(
            intent_id=intent.intent_id,
            revision=intent.revision,
            state=TradeOrderState.ACKNOWLEDGED,
            mode=self.mode,
            leg_results=results_tuple,
            partial_failure=False,
            reconcile_required=False,
            journal_link_id=None,
            message="REPLACE_TP_SL_CONFIRMED_BEFORE_OLD_CANCELED",
            plan_sha256=plan.plan_sha256,
            confirmation_id=confirmation.confirmation_id,
            unguarded_window=False,
        )

    def _build_result_from_store(
        self,
        *,
        intent: TradeIntentV1,
        plan: OrderPlanV1 | None,
        confirmation_id: str | None,
        duplicate_confirmation: bool = False,
        message: str = "",
    ) -> ExecutionResultV1:
        rows = self.store.list_legs_for_intent(intent.intent_id, intent.revision)
        leg_results = tuple(_leg_row_to_result(row) for row in rows)
        reconcile_required = any(
            leg.state in (TradeOrderState.SUBMITTING, TradeOrderState.UNKNOWN) for leg in leg_results
        )

        primary_legs = [leg for leg in leg_results if leg.role in ("ENTRY", "ADD", "REDUCE", "CLOSE", "AMEND", "CANCEL")]
        prot_legs = [leg for leg in leg_results if leg.role in ("TP", "SL")]
        plan_has_prot = plan is not None and any(leg.role in ("TP", "SL") for leg in plan.legs)

        partial_failure = False
        effective_message = message
        if primary_legs:
            overall_state = primary_legs[0].state
            if overall_state == TradeOrderState.PARTIALLY_FILLED:
                reconcile_required = True
            if overall_state == TradeOrderState.ACKNOWLEDGED and plan_has_prot and not prot_legs:
                reconcile_required = True
            if overall_state in (TradeOrderState.PARTIALLY_FILLED, TradeOrderState.FILLED) and plan_has_prot:
                planned_indices = {leg.leg_index for leg in plan.legs if leg.role in ("TP", "SL")}
                closed = (intent.action == TradeAction.OPEN_POSITION and overall_state == TradeOrderState.FILLED
                          and sum((_dec_or_zero(leg.executed_qty) for leg in prot_legs), ZERO)
                          == _dec_or_zero(primary_legs[0].executed_qty))
                if not closed and (planned_indices != {leg.leg_index for leg in prot_legs}
                                   or any(p.state not in _ACTIVE_PROTECTION_STATES for p in prot_legs)):
                    partial_failure = True
                    reconcile_required = True
                    if not prot_legs:
                        effective_message = (
                            f"{message or 'RECONCILED'}: entry {overall_state.value} "
                            "but planned protective legs not yet submitted; NOT fully protected"
                        )
        elif leg_results:
            if any(leg.state == TradeOrderState.UNKNOWN for leg in leg_results):
                overall_state = TradeOrderState.UNKNOWN
            elif all(leg.state in _ACTIVE_PROTECTION_STATES for leg in leg_results):
                overall_state = TradeOrderState.ACKNOWLEDGED
            elif all(leg.state == TradeOrderState.CANCELED for leg in leg_results):
                overall_state = TradeOrderState.CANCELED
            elif any(leg.state in _ACTIVE_PROTECTION_STATES for leg in leg_results):
                overall_state = TradeOrderState.ACKNOWLEDGED
                partial_failure = True
                reconcile_required = True
            else:
                overall_state = leg_results[0].state
        else:
            rec = self.store.get_intent_record(intent.intent_id, intent.revision)
            overall_state = rec[1] if rec is not None else TradeOrderState.UNKNOWN

        journal_link_id = _compute_journal_link_id(intent.intent_id, intent.revision, leg_results)
        return ExecutionResultV1(
            intent_id=intent.intent_id,
            revision=intent.revision,
            state=overall_state,
            mode=self.mode,
            leg_results=leg_results,
            partial_failure=partial_failure,
            reconcile_required=reconcile_required,
            journal_link_id=journal_link_id,
            message=effective_message or f"RECONCILED_{overall_state.value}",
            plan_sha256=plan.plan_sha256 if plan is not None else None,
            confirmation_id=confirmation_id,
            duplicate_confirmation=duplicate_confirmation,
        )

    def reconcile_intent(
        self, intent_id: str, revision: int, *, submit_deferred_protection: bool = False,
    ) -> ExecutionResultV1:
        """Query recorded legs and optionally submit deferred, preconfirmed simulation protection."""
        transport = self._assert_execution_mode_allowed()
        if submit_deferred_protection and self.mode != TradeMode.SIMULATION:
            raise TradeExecutionError("TRADE_DEFERRED_PROTECTION_SIMULATION_ONLY")
        intent_rec = self.store.get_intent_record(intent_id, revision)
        if intent_rec is None:
            raise TradeExecutionError("TRADE_INTENT_NOT_FOUND", f"{intent_id}:{revision}")
        intent, _, _ = intent_rec
        plan = self.store.get_plan(intent_id, revision)
        conf = self.store.get_confirmation(intent_id, revision)

        rows = self.store.list_legs_for_intent(intent_id, revision)
        for row in rows:
            st = TradeOrderState(row["state"])
            if st in (
                TradeOrderState.SUBMITTING,
                TradeOrderState.UNKNOWN,
                TradeOrderState.ACKNOWLEDGED,
                TradeOrderState.PARTIALLY_FILLED,
            ):
                self._reconcile_leg_row(transport, row)

        if (submit_deferred_protection and plan is not None and conf is not None
                and intent.action in (TradeAction.OPEN_POSITION, TradeAction.ADD_POSITION)):
            observed = {row["leg_index"]: row for row in self.store.list_legs_for_intent(intent_id, revision)}
            entry = next((row for row in observed.values() if row["role"] in ("ENTRY", "ADD")), None)
            if (entry is not None and entry["state"] == TradeOrderState.FILLED
                    and Decimal(entry["executed_qty"]) == Decimal(entry["requested_qty"])):
                for leg in plan.legs:
                    if leg.role in ("TP", "SL") and leg.leg_index not in observed:
                        self._submit_and_reconcile_leg(transport=transport, intent=intent, leg=leg)

        result = self._build_result_from_store(
            intent=intent,
            plan=plan,
            confirmation_id=conf["confirmation_id"] if conf is not None else None,
            message="INTENT_RECONCILED",
        )
        now_ms = self._now_ms()
        self.store.update_intent_state(
            intent.intent_id,
            intent.revision,
            result.state,
            reason="INTENT_RECONCILED",
            detail={"reconcile_required": result.reconcile_required, "partial_failure": result.partial_failure},
            now_ms=now_ms,
            mode=self.mode,
        )
        self.store.save_execution_result(result, now_ms=now_ms)
        return result

    def recover_unresolved(self) -> list[ExecutionResultV1]:
        """Invariant 10: Inspect persisted SUBMITTING / UNKNOWN rows on restart and reconcile only.

        Never recreates or resubmits orders.
        """
        transport = self._assert_execution_mode_allowed()
        unresolved = self.store.list_unresolved_legs(
            states=(TradeOrderState.SUBMITTING, TradeOrderState.UNKNOWN)
        )
        affected_intents: dict[tuple[str, int], None] = {}
        for row in unresolved:
            self._reconcile_leg_row(transport, row)
            affected_intents[(str(row["intent_id"]), int(row["revision"]))] = None

        results: list[ExecutionResultV1] = []
        for intent_id, revision in affected_intents:
            intent_rec = self.store.get_intent_record(intent_id, revision)
            if intent_rec is None:
                continue
            intent, _, _ = intent_rec
            plan = self.store.get_plan(intent_id, revision)
            conf = self.store.get_confirmation(intent_id, revision)
            result = self._build_result_from_store(
                intent=intent,
                plan=plan,
                confirmation_id=conf["confirmation_id"] if conf is not None else None,
                message="RESTART_RECOVERY_RECONCILED",
            )
            now_ms = self._now_ms()
            self.store.update_intent_state(
                intent_id,
                revision,
                result.state,
                reason="RESTART_RECOVERY_RECONCILED",
                detail={"reconcile_required": result.reconcile_required},
                now_ms=now_ms,
                mode=self.mode,
            )
            self.store.save_execution_result(result, now_ms=now_ms)
            results.append(result)
        return results
