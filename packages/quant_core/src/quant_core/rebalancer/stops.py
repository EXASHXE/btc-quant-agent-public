"""Pure-stdlib entry-anchored non-ratcheting catastrophe-SL policy and EXEC-05 stop sync/recovery."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from ..execution_kernel import (
    ONE,
    TERMINAL_ORDER_STATES,
    ZERO,
    DataDomain,
    EffectiveFilterSpec,
    IntentKind,
    ObservedFillRecord,
    OrderState,
    OrderType,
    SignalIntent,
    TimeInForce,
    exact_decimal,
    quantize_stop_adverse,
)
from ..strategy_contracts import DAY_MS, require_exact_int
from ..strategy_v2 import format_canonical_decimal
from .models import ProtectiveStopAction, RebalanceOrderRecord


class ProtectiveStopMixin:
    """Entry-anchored non-ratcheting catastrophe-SL policy, liq cap, and EXEC-05 sync/recovery."""

    def _pending_cancel_snapshot(self) -> Mapping[str, tuple[str, ...]]:
        return MappingProxyType(
            {s: tuple(cids) for s, cids in sorted(self.pending_cancel_stop_ids.items()) if cids}
        )

    def _record_pending_cancel_stop(self, symbol: str, cid: str) -> None:
        cids = self.pending_cancel_stop_ids.setdefault(symbol, [])
        if cid not in cids:
            cids.append(cid)

    def _clear_pending_cancel_stop(self, symbol: str, cid: str) -> None:
        cids = self.pending_cancel_stop_ids.get(symbol)
        if not cids:
            return
        if cid in cids:
            cids.remove(cid)
        if not cids:
            self.pending_cancel_stop_ids.pop(symbol, None)

    @exact_decimal
    def _update_avg_entry_px(
        self,
        *,
        symbol: str,
        prev_pos: Decimal,
        fill_side: int,
        fill_qty: Decimal,
        fill_px: Decimal,
    ) -> None:
        """Maintain exact per-symbol weighted-average entry price across opens, adds, reduces, flips."""
        signed_delta = Decimal(fill_side) * fill_qty
        new_pos = prev_pos + signed_delta
        if new_pos == ZERO:
            self._avg_entry_px.pop(symbol, None)
            return
        if prev_pos == ZERO or (prev_pos > ZERO) != (new_pos > ZERO):
            self._avg_entry_px[symbol] = fill_px
            return
        if abs(new_pos) > abs(prev_pos):
            base_avg = self._avg_entry_px.get(symbol)
            if base_avg is None or base_avg <= ZERO:
                base_avg = fill_px
            self._avg_entry_px[symbol] = (abs(prev_pos) * base_avg + fill_qty * fill_px) / abs(new_pos)
            return
        # Same-direction reduce preserves weighted-average entry price.
        if symbol not in self._avg_entry_px or self._avg_entry_px[symbol] <= ZERO:
            self._avg_entry_px[symbol] = fill_px

    @exact_decimal
    def _reconcile_avg_entry_px_from_engine(self) -> None:
        """Reconcile per-symbol weighted-average entry price from engine fill ledger & open positions."""
        reconstructed_pos: dict[str, Decimal] = {}
        reconstructed_avg: dict[str, Decimal] = {}
        for ev in self.engine.ledger.fill_events:
            ord_obj = self.engine.orders.get(ev.client_order_id)
            if ord_obj is None:
                continue
            sym = ord_obj.symbol
            prev_pos = reconstructed_pos.get(sym, ZERO)
            signed_delta = Decimal(ord_obj.side) * ev.fill_qty
            new_pos = prev_pos + signed_delta
            reconstructed_pos[sym] = new_pos
            if new_pos == ZERO:
                reconstructed_avg.pop(sym, None)
            elif prev_pos == ZERO or (prev_pos > ZERO) != (new_pos > ZERO):
                reconstructed_avg[sym] = ev.fill_px
            elif abs(new_pos) > abs(prev_pos):
                base = reconstructed_avg.get(sym, ev.fill_px)
                reconstructed_avg[sym] = (abs(prev_pos) * base + ev.fill_qty * ev.fill_px) / abs(
                    new_pos
                )
        for sym in list(self._avg_entry_px.keys()):
            if self.engine.positions.get(sym, ZERO) == ZERO:
                self._avg_entry_px.pop(sym, None)
        for sym, pos in self.engine.positions.items():
            if pos == ZERO:
                continue
            if sym not in self._avg_entry_px or self._avg_entry_px[sym] <= ZERO:
                if sym in reconstructed_avg and reconstructed_avg[sym] > ZERO:
                    self._avg_entry_px[sym] = reconstructed_avg[sym]
                else:
                    fallback = self.latest_marks.get(sym) or self.engine.last_marks.get(sym)
                    if fallback is not None and fallback > ZERO:
                        self._avg_entry_px[sym] = fallback

    def _retry_pending_cancel_stops(
        self,
        *,
        now_ms: int,
        stop_actions: list[ProtectiveStopAction],
    ) -> None:
        """Retry canceling any previously refused/pending-cancel old protective stops (F4)."""
        for sym in sorted(self.pending_cancel_stop_ids):
            for cid in list(self.pending_cancel_stop_ids.get(sym, ())):
                ord_obj = self.engine.orders.get(cid)
                if ord_obj is None or ord_obj.state in TERMINAL_ORDER_STATES:
                    self._clear_pending_cancel_stop(sym, cid)
                    continue
                canceled = self._cancel_order_clean(cid, now_ms=now_ms)
                if canceled:
                    self._clear_pending_cancel_stop(sym, cid)
                    stop_actions.append(
                        ProtectiveStopAction(
                            symbol=sym,
                            action="CANCELED",
                            new_client_order_id=None,
                            old_client_order_id=cid,
                            stop_px=None,
                            qty=ZERO,
                            uncovered_qty_after=self.engine.uncovered_protection_qty(sym),
                            detail="PENDING_CANCEL_RECONCILED",
                        )
                    )

    @exact_decimal
    def _liquidation_cap_stop(
        self,
        *,
        side: int,
        avg_entry_px: Decimal,
        leverage: Decimal,
        eff: EffectiveFilterSpec,
    ) -> Decimal:
        """Compute weighted-average-entry liquidation safety stop bound."""
        spec = self.manifest.catastrophe_stop
        eff_lev = max(ONE, leverage)
        cap_dist = min(spec.max_distance_pct, (ONE / eff_lev) * spec.liquidation_safety_fraction)
        raw_cap = avg_entry_px * (ONE - cap_dist) if side == 1 else avg_entry_px * (ONE + cap_dist)
        return quantize_stop_adverse(raw_cap, eff.tick_size, side=side)

    def _stop_violates_liquidation_cap(
        self,
        *,
        side: int,
        stop_px: Decimal,
        avg_entry_px: Decimal,
        leverage: Decimal,
        eff: EffectiveFilterSpec,
    ) -> tuple[bool, Decimal]:
        cap_stop = self._liquidation_cap_stop(
            side=side,
            avg_entry_px=avg_entry_px,
            leverage=leverage,
            eff=eff,
        )
        violates = (stop_px < cap_stop) if side == 1 else (stop_px > cap_stop)
        return violates, cap_stop

    @exact_decimal
    def check_stop_triggers(
        self,
        symbol_extrema: Mapping[str, Any],
        *,
        now_ms: int,
    ) -> tuple[ObservedFillRecord, ...]:
        """Process protective stop trigger fills when bar extrema cross an active stop (F1)."""
        require_exact_int(now_ms, "now_ms", minimum=1)
        trigger_fn = getattr(self.venue, "check_stop_triggers", None)
        if not callable(trigger_fn):
            return ()
        triggered: tuple[ObservedFillRecord, ...] = tuple(
            trigger_fn(symbol_extrema, now_ms=now_ms, filter_resolver=self.filter_resolver)
        )
        if not triggered:
            return ()
        utc_day = now_ms // DAY_MS
        daily = self.daily_stats.get(utc_day)
        for fill in triggered:
            prev_pos = self.engine.positions.get(fill.symbol, ZERO)
            recv_ns = self._ns(now_ms)
            self.engine.on_fill(fill, receive_ns=recv_ns, processing_ns=recv_ns)
            self._update_avg_entry_px(
                symbol=fill.symbol,
                prev_pos=prev_pos,
                fill_side=fill.side,
                fill_qty=fill.fill_qty,
                fill_px=fill.fill_px,
            )
            if self.engine.positions.get(fill.symbol, ZERO) == ZERO:
                self._active_stop_px.pop(fill.symbol, None)
                self._avg_entry_px.pop(fill.symbol, None)
                for cid in list(self.engine.active_protection_by_symbol.get(fill.symbol, ())):
                    ord_obj = self.engine.orders.get(cid)
                    if ord_obj is not None and ord_obj.state not in TERMINAL_ORDER_STATES:
                        if not self._cancel_order_clean(cid, now_ms=now_ms):
                            self._record_pending_cancel_stop(fill.symbol, cid)
                        else:
                            self._clear_pending_cancel_stop(fill.symbol, cid)
            if daily is not None:
                daily.fees_usdt += fill.fee_usdt
                daily.turnover_usdt += fill.fill_qty * fill.fill_px
                daily.orders_executed += 1
        return triggered

    def _active_stop_order_id(self, symbol: str) -> str | None:
        active = self.engine.active_protection_by_symbol.get(symbol, [])
        for cid in reversed(active):
            ord_obj = self.engine.orders.get(cid)
            if ord_obj is not None and ord_obj.state in (OrderState.ACKNOWLEDGED, OrderState.PARTIAL):
                return cid
        return None

    @exact_decimal
    def _compute_target_stop(
        self,
        *,
        symbol: str,
        side: int,
        ref_px: Decimal,
        eff: EffectiveFilterSpec,
        atr_24h: Decimal | None,
        leverage: Decimal,
        decision_stop: Decimal | None,
        existing_stop: Decimal | None,
        projected_avg_entry_px: Decimal | None = None,
    ) -> Decimal:
        """Compute non-ratcheting, P0-02 non-loosening, tick-quantized emergency stop (F1).

        (a) Fresh open from flat or after flip: anchor to CatastropheStopSpecV2 at entry ref_px
            (optionally tightened by a valid decision_stop on fresh open only).
        (b) Same-direction open position (resize or hold): preserve existing confirmed stop
            without ratcheting on favorable price moves; tighten strictly to weighted-average-entry
            liquidation safety cap ONLY if existing stop violates that cap.
        """
        cur_pos = self.engine.positions.get(symbol, ZERO)
        same_dir_open = cur_pos != ZERO and (
            (cur_pos > ZERO and side == 1) or (cur_pos < ZERO and side == -1)
        )

        if same_dir_open:
            anchors: list[Decimal] = []
            if existing_stop is not None and existing_stop > ZERO:
                anchors.append(existing_stop)
            eng_auth = self.engine.position_stop_px.get(symbol)
            if eng_auth is not None and eng_auth > ZERO:
                anchors.append(eng_auth)
            tracked = self._active_stop_px.get(symbol)
            if tracked is not None and tracked > ZERO:
                anchors.append(tracked)
            if anchors:
                anchor_stop = max(anchors) if side == 1 else min(anchors)
                avg_entry = projected_avg_entry_px or self._avg_entry_px.get(symbol) or ref_px
                violates, cap_stop = self._stop_violates_liquidation_cap(
                    side=side,
                    stop_px=anchor_stop,
                    avg_entry_px=avg_entry,
                    leverage=max(ONE, leverage),
                    eff=eff,
                )
                if violates:
                    return max(anchor_stop, cap_stop) if side == 1 else min(anchor_stop, cap_stop)
                return anchor_stop

        raw_spec_stop = self.manifest.catastrophe_stop.compute_stop_price(
            side=side,
            reference_px=ref_px,
            atr_24h=atr_24h,
            leverage=max(ONE, leverage),
        )
        candidate = quantize_stop_adverse(raw_spec_stop, eff.tick_size, side=side)
        if decision_stop is not None:
            q_dec = quantize_stop_adverse(decision_stop, eff.tick_size, side=side)
            if (ref_px - q_dec) * side > ZERO:
                candidate = max(candidate, q_dec) if side == 1 else min(candidate, q_dec)

        if same_dir_open:
            eng_auth = self.engine.position_stop_px.get(symbol)
            if eng_auth is not None and eng_auth > ZERO:
                candidate = max(candidate, eng_auth) if side == 1 else min(candidate, eng_auth)
        return candidate

    def _cancel_order_clean(self, cid: str, *, now_ms: int) -> bool:
        order = self.engine.orders.get(cid)
        if order is None or order.state in TERMINAL_ORDER_STATES:
            return True
        req_ns = self._ns(now_ms)
        self.engine.request_cancel(cid, cancel_request_ns=req_ns)
        canceled = self.venue.cancel_order(
            cid,
            symbol=order.symbol,
            is_algo=(order.intent_kind == IntentKind.PROTECTIVE_STOP),
            now_ms=now_ms,
        )
        if canceled:
            ack_ns = self._ns(now_ms)
            self.engine.on_cancel_ack(cid, cancel_ack_ns=ack_ns, exchange_event_ns=ack_ns)
            return True
        return False

    def _submit_protective_stop_attempt(
        self,
        *,
        symbol: str,
        exit_side: int,
        abs_pos: Decimal,
        ref_px: Decimal,
        eff: EffectiveFilterSpec,
        effective_stop: Decimal,
        old_cid: str | None,
        marks: Mapping[str, Decimal],
        now_ms: int,
        signal_tag: str,
        parent_intent_id: str | None,
    ) -> tuple[bool, bool, str | None, str]:
        """Single protective stop admit+submit attempt. Returns (confirmed, retryable, cid, detail)."""
        seq = self._next_seq()
        now_ns = self._ns(now_ms)
        sl_signal = SignalIntent(
            strategy_hash=self.manifest.spec_sha256,
            signal_id=f"{signal_tag}:{symbol}:sl:{seq}",
            symbol=symbol,
            side=exit_side,
            origin_ms=now_ms,
            feature_asof_ms=now_ms,
            decision_reference_px=ref_px,
            decision_mark=marks.get(symbol, ref_px),
            decision_mid=ref_px,
            requested_risk_usdt=ZERO,
            target_qty=abs_pos,
            stop_px=effective_stop,
            exit_policy_id="CATASTROPHE_ALGO_SL_V4",
            sizing_policy_hash=self.manifest.spec_sha256,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            order_type=OrderType.STOP_MARKET,
            tif=TimeInForce.GTC,
            reduce_only=True,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            parent_intent_id=parent_intent_id,
            ttl_ms=None,
        )
        adm = self.engine.admit_and_reserve_order(
            signal=sl_signal,
            filter_spec=eff,
            now_ns=now_ns,
            child_seq=seq,
            replaces_order_id=old_cid,
            marks=marks,
            quantize_stop=False,
        )
        if not adm.admitted or adm.client_order_id is None or adm.order_request is None:
            return False, False, None, adm.detail

        new_cid = adm.client_order_id
        self.engine.mark_submitted(new_cid, submit_ns=self._ns(now_ms))
        res = self.venue.submit_order(
            adm.order_request,
            ref_px=ref_px,
            filter_spec=eff,
            now_ms=now_ms,
        )
        if not res.accepted or res.order_state == OrderState.REJECTED:
            self.engine.on_order_reject(
                new_cid,
                event_ns=self._ns(now_ms),
                reason=res.reject_reason or "STOP_REJECTED",
            )
            return False, True, new_cid, res.reject_reason or "STOP_REJECTED"

        if res.order_state == OrderState.SUBMIT_UNKNOWN:
            self.engine.on_submit_unknown(
                new_cid,
                event_ns=self._ns(now_ms),
                reason=res.reject_reason or "STOP_SUBMIT_UNKNOWN",
            )
            return False, False, new_cid, res.reject_reason or "STOP_SUBMIT_UNKNOWN"

        ack_ns = self._ns(now_ms)
        self.engine.on_order_ack(
            new_cid,
            ack_ns=ack_ns,
            exchange_event_ns=res.exchange_event_ns or ack_ns,
        )
        self._active_stop_px[symbol] = effective_stop
        return True, False, new_cid, "CONFIRMED_ATOMIC_SL"

    def _sync_protective_stop(
        self,
        *,
        symbol: str,
        ref_px: Decimal,
        eff: EffectiveFilterSpec,
        stop_px: Decimal,
        marks: Mapping[str, Decimal],
        now_ms: int,
        signal_tag: str,
        stop_actions: list[ProtectiveStopAction],
        parent_intent_id: str | None = None,
        executed_orders: list[RebalanceOrderRecord] | None = None,
        faults: list[dict[str, Any]] | None = None,
        allow_recovery: bool = True,
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Enforce EXEC-05 atomic protective stop placement/replacement + F4 bounded recovery."""
        pos = self.engine.positions.get(symbol, ZERO)
        old_cid = self._active_stop_order_id(symbol)
        if pos == ZERO:
            if old_cid is not None:
                canceled = self._cancel_order_clean(old_cid, now_ms=now_ms)
                self._active_stop_px.pop(symbol, None)
                if canceled:
                    self._clear_pending_cancel_stop(symbol, old_cid)
                else:
                    self._record_pending_cancel_stop(symbol, old_cid)
                stop_actions.append(
                    ProtectiveStopAction(
                        symbol=symbol,
                        action="CANCELED" if canceled else "CANCEL_PENDING",
                        new_client_order_id=None,
                        old_client_order_id=old_cid,
                        stop_px=None,
                        qty=ZERO,
                        uncovered_qty_after=ZERO,
                        detail="POSITION_FLAT" if canceled else "POSITION_FLAT_CANCEL_UNCONFIRMED",
                    )
                )
            else:
                self._active_stop_px.pop(symbol, None)
            return ZERO, ZERO, ZERO

        abs_pos = abs(pos)
        exit_side = -1 if pos > ZERO else 1
        old_ord = self.engine.orders.get(old_cid) if old_cid is not None else None

        # Non-loosening verification against old active stop.
        effective_stop = stop_px
        if old_ord is not None and old_ord.stop_px is not None and (
            (pos > ZERO and effective_stop < old_ord.stop_px)
            or (pos < ZERO and effective_stop > old_ord.stop_px)
        ):
            effective_stop = old_ord.stop_px

        # If existing confirmed stop already matches exact qty and stop_px (no loosening/resize), retain it.
        if (
            old_ord is not None
            and old_ord.remaining_qty == abs_pos
            and old_ord.stop_px == effective_stop
            and self.engine.uncovered_protection_qty(symbol) == ZERO
        ):
            self._active_stop_px[symbol] = effective_stop
            stop_actions.append(
                ProtectiveStopAction(
                    symbol=symbol,
                    action="RETAINED",
                    new_client_order_id=None,
                    old_client_order_id=old_cid,
                    stop_px=effective_stop,
                    qty=abs_pos,
                    uncovered_qty_after=ZERO,
                    detail="EXISTING_STOP_CURRENT",
                )
            )
            return ZERO, ZERO, ZERO

        def _classify_reject_action(uncovered_now: Decimal) -> str:
            if old_cid is None:
                return "INITIAL_STOP_REJECTED"
            if uncovered_now > ZERO:
                return "REPLACEMENT_REJECTED_OLD_INSUFFICIENT"
            return "REPLACEMENT_REJECTED_OLD_SUFFICIENT"

        def _finalize_confirmed(new_cid: str) -> None:
            if old_cid is not None:
                canceled = self._cancel_order_clean(old_cid, now_ms=now_ms)
                if canceled:
                    self._clear_pending_cancel_stop(symbol, old_cid)
                    action_name = "REPLACED"
                    detail_msg = "CONFIRMED_ATOMIC_SL"
                else:
                    self._record_pending_cancel_stop(symbol, old_cid)
                    action_name = "REPLACED_OLD_CANCEL_PENDING"
                    detail_msg = "OLD_STOP_CANCEL_REFUSED_DUAL_STOP_PENDING"
                    if faults is not None:
                        faults.append(
                            {
                                "severity": "WARNING",
                                "code": "OLD_STOP_CANCEL_PENDING",
                                "symbol": symbol,
                                "new_client_order_id": new_cid,
                                "old_client_order_id": old_cid,
                                "detail": detail_msg,
                            }
                        )
            else:
                action_name = "PLACED"
                detail_msg = "CONFIRMED_ATOMIC_SL"
            stop_actions.append(
                ProtectiveStopAction(
                    symbol=symbol,
                    action=action_name,
                    new_client_order_id=new_cid,
                    old_client_order_id=old_cid,
                    stop_px=effective_stop,
                    qty=abs_pos,
                    uncovered_qty_after=self.engine.uncovered_protection_qty(symbol),
                    detail=detail_msg,
                )
            )

        # Place new confirmed protective stop BEFORE canceling old active stop (EXEC-05 no-naked-gap).
        confirmed, retryable, new_cid, detail = self._submit_protective_stop_attempt(
            symbol=symbol,
            exit_side=exit_side,
            abs_pos=abs_pos,
            ref_px=ref_px,
            eff=eff,
            effective_stop=effective_stop,
            old_cid=old_cid,
            marks=marks,
            now_ms=now_ms,
            signal_tag=signal_tag,
            parent_intent_id=parent_intent_id,
        )
        if confirmed and new_cid is not None:
            _finalize_confirmed(new_cid)
            return ZERO, ZERO, ZERO

        # CRITICAL EXEC-05: Old active stop is NEVER canceled when replacement fails.
        uncovered = self.engine.uncovered_protection_qty(symbol)
        stop_actions.append(
            ProtectiveStopAction(
                symbol=symbol,
                action=_classify_reject_action(uncovered),
                new_client_order_id=new_cid,
                old_client_order_id=old_cid,
                stop_px=effective_stop,
                qty=abs_pos,
                uncovered_qty_after=uncovered,
                detail=detail,
            )
        )

        if uncovered <= ZERO or not allow_recovery:
            return ZERO, ZERO, ZERO

        # F4 Bounded Recovery Step 1: retry protective stop placement ONCE if retryable.
        if retryable:
            confirmed_r, _retryable_r, retry_cid, retry_detail = self._submit_protective_stop_attempt(
                symbol=symbol,
                exit_side=exit_side,
                abs_pos=abs_pos,
                ref_px=ref_px,
                eff=eff,
                effective_stop=effective_stop,
                old_cid=old_cid,
                marks=marks,
                now_ms=now_ms,
                signal_tag=f"{signal_tag}:retry",
                parent_intent_id=parent_intent_id,
            )
            if confirmed_r and retry_cid is not None:
                _finalize_confirmed(retry_cid)
                return ZERO, ZERO, ZERO
            uncovered = self.engine.uncovered_protection_qty(symbol)
            stop_actions.append(
                ProtectiveStopAction(
                    symbol=symbol,
                    action=_classify_reject_action(uncovered),
                    new_client_order_id=retry_cid,
                    old_client_order_id=old_cid,
                    stop_px=effective_stop,
                    qty=abs_pos,
                    uncovered_qty_after=uncovered,
                    detail=f"RETRY_FAILED:{retry_detail}",
                )
            )

        # F4 Bounded Recovery Step 2: submit immediate EMERGENCY_REDUCE (reduce_only=True) for uncovered_qty.
        extra_fee = ZERO
        extra_slip = ZERO
        extra_turn = ZERO
        uncovered = self.engine.uncovered_protection_qty(symbol)
        if uncovered > ZERO:
            cur_pos = self.engine.positions.get(symbol, ZERO)
            reduce_qty = min(uncovered, abs(cur_pos))
            if reduce_qty > ZERO:
                reduce_side = -1 if cur_pos > ZERO else 1
                exec_sink = executed_orders if executed_orders is not None else []
                _ok_em, fee_e, slip_e, turn_e, _em_intent = self._execute_order(
                    phase="EMERGENCY_REDUCE",
                    symbol=symbol,
                    side=reduce_side,
                    intent_kind=IntentKind.EMERGENCY_REDUCE,
                    qty=reduce_qty,
                    ref_px=ref_px,
                    stop_px=ZERO,
                    eff=eff,
                    marks=marks,
                    now_ms=now_ms,
                    signal_tag=f"{signal_tag}:emreduce",
                    executed_orders=exec_sink,
                )
                extra_fee += fee_e
                extra_slip += slip_e
                extra_turn += turn_e

        uncovered_after = self.engine.uncovered_protection_qty(symbol)
        rem_pos = self.engine.positions.get(symbol, ZERO)
        if uncovered_after == ZERO:
            if rem_pos == ZERO:
                self._active_stop_px.pop(symbol, None)
                self._avg_entry_px.pop(symbol, None)
                if old_cid is not None:
                    canceled = self._cancel_order_clean(old_cid, now_ms=now_ms)
                    if canceled:
                        self._clear_pending_cancel_stop(symbol, old_cid)
                    else:
                        self._record_pending_cancel_stop(symbol, old_cid)
            stop_actions.append(
                ProtectiveStopAction(
                    symbol=symbol,
                    action="EMERGENCY_REDUCED",
                    new_client_order_id=None,
                    old_client_order_id=old_cid,
                    stop_px=old_ord.stop_px if (rem_pos != ZERO and old_ord is not None) else None,
                    qty=abs(rem_pos),
                    uncovered_qty_after=ZERO,
                    detail="UNCOVERED_QTY_CLOSED_BY_EMERGENCY_REDUCE",
                )
            )
            return extra_fee, extra_slip, extra_turn

        # F4 Step 3: Emergency reduction failed or left uncovered qty -> HALTED with UNCOVERED_PROTECTION_FAULT.
        halt_detail = f"{symbol}:uncovered_qty={format_canonical_decimal(uncovered_after)}"
        self.engine._trigger_halt(
            reason="UNCOVERED_PROTECTION_FAULT",
            now_ns=self._ns(now_ms),
            detail=halt_detail,
        )
        if faults is not None:
            faults.append(
                {
                    "severity": "CRITICAL",
                    "code": "UNCOVERED_PROTECTION_FAULT",
                    "symbol": symbol,
                    "uncovered_qty": format_canonical_decimal(uncovered_after),
                    "account_state": self.engine.account_state.value,
                    "detail": halt_detail,
                }
            )
        stop_actions.append(
            ProtectiveStopAction(
                symbol=symbol,
                action="HALTED_UNCOVERED_PROTECTION",
                new_client_order_id=None,
                old_client_order_id=old_cid,
                stop_px=effective_stop,
                qty=abs(rem_pos),
                uncovered_qty_after=uncovered_after,
                detail="UNCOVERED_PROTECTION_FAULT",
            )
        )
        return extra_fee, extra_slip, extra_turn
