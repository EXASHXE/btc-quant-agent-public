"""Stage B live execution supervisor serializing Binance USD-M operations with EXEC-02/08 ledger."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from quant_core.execution_kernel import (
    NS_PER_MS,
    TERMINAL_ORDER_STATES,
    ZERO,
    AccountState,
    IntentKind,
    LiquidityRole,
    ManagedOrder,
    ObservedAccountSnapshot,
    ObservedFillRecord,
    ObservedOrderSnapshot,
    OrderState,
    OrderType,
    RecoveryResult,
    SignalIntent,
    TimeInForce,
    exact_decimal,
)
from quant_transport.binance_usdm_live import (
    BinanceUsdmLiveAdapter,
    VenueOrder,
    VenueSnapshot,
    number,
    venue_id,
)
from quant_transport.clock import TIMING_MODEL
from quant_transport.routes import SourceBlocked, require
from quant_transport.trade_routes import (
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,
    map_trade_state_to_kernel,
)

from .models import Exposure

if TYPE_CHECKING:
    from .runtime import ExecutionWorker


class LiveExecutionSupervisor:
    """Serialize Stage B operations with the worker's durable EXEC-02/08 ledger."""

    def __init__(self, worker: ExecutionWorker, adapter: BinanceUsdmLiveAdapter):
        self.worker = worker
        self.adapter = adapter
        self._exposure: dict[str, Exposure] = {}
        self.audit: list[dict] = []

    @property
    def engine(self):
        return self.worker.engine

    def restore_exposure(self, positions):
        for row in positions:
            self._exposure[row["symbol"]] = Exposure(
                number(row["unprotected_qty"]),
                row["unprotected_since_ms"],
                row["unprotected_duration_ms"],
                row["protection"],
            )

    def exposure(self, symbol: str, at_ms: int | None = None) -> Exposure:
        current = self._exposure.get(symbol, Exposure(ZERO, None, 0, "FLAT"))
        if current.unprotected_since_ms is None:
            return current
        now = self.adapter.local_ms() if at_ms is None else at_ms
        return replace(current, unprotected_duration_ms=max(0, now - current.unprotected_since_ms))

    def _measure(self, symbol, qty, *, since=None):
        now = self.adapter.local_ms()
        prior = self.exposure(symbol, now)
        start = (prior.unprotected_since_ms or since or now) if qty else None
        status = (
            "UNPROTECTED"
            if qty
            else ("EXCHANGE_PROTECTED" if self.engine.positions.get(symbol) else "FLAT")
        )
        self._exposure[symbol] = Exposure(
            qty, start, max(0, now - start) if start else prior.unprotected_duration_ms, status
        )
        last = self.engine.ledger.reconciliation_events
        self.audit.append(
            {
                "reconcile_id": last[-1].reconcile_id if last else None,
                "symbol": symbol,
                "at_ms": now,
                "state": self.engine.account_state.value,
                **self._exposure[symbol].as_dict(),
            }
        )

    def _block(self):
        engine = self.engine
        engine.unresolved_reconciliation = True
        engine.connection_known = False
        if engine.account_state == AccountState.DISABLED:
            engine._transition_account(AccountState.BOOTSTRAP, reason="STAGE_B_BOOTSTRAP")
        if engine.account_state not in (AccountState.HALTED, AccountState.RECOVERY_REQUIRED):
            engine._transition_account(
                AccountState.RECOVERY_REQUIRED, reason="LIVE_RECONCILE_REQUIRED"
            )

    @staticmethod
    def _matches(local: ManagedOrder, row: VenueOrder):
        kind = "LIMIT" if local.order_type == OrderType.LIMIT_POST_ONLY else local.order_type.value
        require(
            row.symbol == local.symbol
            and row.side == ("BUY" if local.side > 0 else "SELL")
            and row.reduce_only == local.reduce_only
            and row.order_type == kind
            and row.is_algo == (local.intent_kind == IntentKind.PROTECTIVE_STOP)
            and row.quantity == local.original_qty
            and (kind != "LIMIT" or (local.order_px == row.price and local.tif.value == row.tif))
            and (not row.is_algo or local.stop_px == row.stop),
            "VENUE_ORDER_MISMATCH",
        )

    def _observed(self, snap: VenueSnapshot, queried: dict) -> ObservedAccountSnapshot:
        engine = self.engine
        open_map = {o.ack.client_order_id: o for o in snap.orders}
        require(open_map.keys() <= engine.orders.keys(), "UNRECOGNIZED_OPEN_ORDER")
        open_rows, terminal, by_id = [], [], {}
        for cid, local in engine.orders.items():
            if local.state in TERMINAL_ORDER_STATES or local.submit_ns is None:
                require(cid not in open_map, "UNEXPECTED_OPEN_ORDER")
                continue
            row = open_map.get(cid)
            if cid in queried:
                found = queried[cid]
                if found is None:
                    require(row is None, "CONFLICTING_ORDER_QUERY")
                    continue
                require(
                    not row or row.ack.exchange_order_id == found.ack.exchange_order_id,
                    "CONFLICTING_ORDER_QUERY",
                )
                row = row or found
            if not row:
                row = self.adapter.lookup(
                    local.symbol, cid, is_algo=local.intent_kind == IntentKind.PROTECTIVE_STOP
                )
            require(row is not None, "UNCONFIRMED_ORDER")
            self._matches(local, row)
            if row.is_algo and row.ack.error_code in ("ALGO_TRIGGERING", "ALGO_TRIGGERED"):
                raise SourceBlocked(row.ack.error_code)
            state = OrderState(map_trade_state_to_kernel(row.ack.status).value)
            require(
                row.updated_ms <= self.adapter.now_ms() + TIMING_MODEL.edge_skew_ms,
                "INVALID_ORDER_TIME",
            )
            active = cid in open_map
            require(active == (state not in TERMINAL_ORDER_STATES), "OPEN_ORDER_NOT_VERIFIED")
            if not row.is_algo or row.child_order_id:
                key = (row.symbol, row.child_order_id or row.ack.exchange_order_id)
                require(key not in by_id, "DUPLICATE_VENUE_ID")
                by_id[key] = cid
            # Ordinary USD-M orders have no SL field. Keep the separately journaled
            # authorization there. Only conditional orders can establish coverage.
            observed = ObservedOrderSnapshot(
                cid,
                row.symbol,
                local.side,
                state,
                row.quantity,
                row.ack.executed_qty,
                row.quantity - row.ack.executed_qty,
                row.price,
                row.reduce_only,
                local.intent_kind,
                row.updated_ms * NS_PER_MS,
                local.order_type,
                row.stop if row.is_algo else local.stop_px,
            )
            (open_rows if active else terminal).append(observed)

        fills = []
        fees = ZERO
        seen = set()
        for trade in snap.trades:
            symbol = trade["symbol"]
            fid = f"{symbol}:{venue_id(trade.get('id'))}"
            require(fid not in seen and trade.get("commissionAsset") == "USDT", "INVALID_TRADE")
            seen.add(fid)
            fee = number(trade.get("commission"))
            fees += fee
            if fid in engine.ledger.seen_fill_ids:
                continue
            cid = by_id.get((symbol, venue_id(trade.get("orderId"))))
            require(
                cid
                and trade.get("side") in ("BUY", "SELL")
                and type(trade.get("maker")) is bool
                and type(trade.get("time")) is int
                and 0 < trade["time"] <= self.adapter.now_ms(),
                "UNATTRIBUTED_TRADE",
            )
            side = 1 if trade["side"] == "BUY" else -1
            maker = trade["maker"]
            fills.append(
                ObservedFillRecord(
                    fid,
                    cid,
                    symbol,
                    side,
                    trade["time"] * NS_PER_MS,
                    number(trade.get("price"), positive=True),
                    number(trade.get("qty"), positive=True),
                    -side if maker else side,
                    LiquidityRole.MAKER if maker else LiquidityRole.TAKER,
                    fee,
                    "USDT",
                    fee,
                    engine.orders[cid].reference_px,
                )
            )
        require(engine.ledger.seen_fill_ids <= seen, "INCOMPLETE_TRADE_HISTORY")
        for row in (*open_rows, *terminal):
            cid = row.client_order_id
            booked = engine.orders[cid].cumulative_filled_qty
            delta = sum(f.fill_qty for f in fills if f.client_order_id == cid)
            require(booked + delta == row.cumulative_filled_qty, "INCOMPLETE_TRADE_HISTORY")
        funding = []
        for item in snap.income:
            if item.get("incomeType") != "FUNDING_FEE":
                require(
                    item.get("incomeType") in ("COMMISSION", "REALIZED_PNL"), "UNRECONCILED_INCOME"
                )
                continue
            # Income alone does not establish the causal funding mark/rate.
            resolver = self.worker.config.funding_record
            require(resolver is not None, "FUNDING_CONTEXT_REQUIRED")
            sid = venue_id(item.get("tranId"))
            record = resolver(sid)
            require(
                record.settlement_id == sid
                and record.symbol == item.get("symbol")
                and item.get("asset") == "USDT"
                and type(item.get("time")) is int
                and record.settlement_ns == item["time"] * NS_PER_MS
                and record.observed_funding == number(item.get("income")),
                "FUNDING_MISMATCH",
            )
            funding.append(record)
        for cid, row in queried.items():
            if row is None:
                local = engine.orders[cid]
                require(
                    local.state == OrderState.SUBMIT_UNKNOWN
                    and snap.positions == {s: p for s, p in engine.positions.items() if p}
                    and snap.cash == engine.cash
                    and not fills,
                    "UNCONFIRMED_ABSENCE",
                )
                engine.on_order_reject(cid, event_ns=self.worker._now_ns(), reason="NO_SUCH_ORDER")
        return ObservedAccountSnapshot(
            snap.captured_ms * NS_PER_MS,
            engine.connection_epoch + 1,
            snap.cash,
            fees,
            snap.positions,
            tuple(open_rows),
            tuple(fills),
            tuple(funding),
            tuple(terminal),
        )

    def _scan(self, allow_recovery=False):
        engine = self.engine
        self._block()
        queried = {}
        for cid in engine.submit_unknown_order_ids():
            local = engine.orders[cid]
            queried[cid] = self.adapter.lookup(
                local.symbol,
                cid,
                is_algo=local.intent_kind == IntentKind.PROTECTIVE_STOP,
                submitted_ms=local.submit_ns // NS_PER_MS,
            )
        previous = engine.ledger.reconciliation_events
        open_ms_by_sym: dict[str, int] = {}
        for sym, pos in engine.positions.items():
            if pos != ZERO:
                entry_times = [
                    o.submit_ns // NS_PER_MS
                    for o in engine.orders.values()
                    if o.symbol == sym and o.intent_kind == IntentKind.ENTRY and o.submit_ns > 0
                ]
                if entry_times:
                    open_ms_by_sym[sym] = min(entry_times)
        capture_kw: dict[str, Any] = {
            "previous_ms": previous[-1].checkpoint_ns // NS_PER_MS if previous else 0
        }
        if open_ms_by_sym:
            capture_kw["position_open_ms_by_symbol"] = open_ms_by_sym
        snap = self.adapter.capture(**capture_kw)
        engine.last_marks.update(snap.marks)
        # Record exchange exposure even when the trade stream lags the position snapshot.
        for symbol, pos in snap.positions.items():
            if not any(
                o.covers(symbol, pos, engine.position_stop_px.get(symbol)) for o in snap.orders
            ):
                fills = [
                    r["time"]
                    for r in snap.trades
                    if r.get("symbol") == symbol
                    and type(r.get("time")) is int
                    and 0 < r["time"] <= snap.captured_ms
                    and f"{symbol}:{venue_id(r.get('id'))}" not in engine.ledger.seen_fill_ids
                ]
                covered = max(
                    (
                        o.coverage(symbol, pos, engine.position_stop_px.get(symbol))
                        for o in snap.orders
                    ),
                    default=ZERO,
                )
                self._measure(symbol, abs(pos) - covered, since=min(fills, default=None))
        observed = self._observed(snap, queried)
        require(
            self.adapter.now_ms() - snap.captured_ms <= TIMING_MODEL.fast_freshness_ms,
            "STALE_RECONCILIATION_SNAPSHOT",
        )
        # A terminal entry with a residual must not release its unfilled reservation
        # before that residual is independently covered. Defer only that terminal ACK.
        deferred = {
            row.client_order_id
            for row in observed.terminal_orders
            if row.intent_kind == IntentKind.ENTRY
            and row.cumulative_filled_qty
            and row.order_state in (OrderState.CANCELED, OrderState.EXPIRED)
            and snap.positions.get(row.symbol)
            and not any(
                stop.covers(row.symbol, snap.positions[row.symbol], row.stop_px)
                for stop in snap.orders
            )
        }
        if deferred:
            observed = replace(
                observed,
                terminal_orders=tuple(
                    row for row in observed.terminal_orders if row.client_order_id not in deferred
                ),
            )
        pending = {cid for cid, o in engine.orders.items() if o.state == OrderState.CANCEL_PENDING}
        result = engine.bootstrap_and_reconcile(
            checkpoint_ns=observed.checkpoint_ns, observed_snapshot=observed
        )
        for cid in deferred | pending:
            if engine.orders[cid].state == OrderState.PARTIAL:
                engine.request_cancel(cid, cancel_request_ns=self.worker._now_ns())
        # The only planned difference is the held terminal ACK. The snapshot
        # proved connectivity, and the kernel still admits reductions only.
        if (
            deferred
            and engine.account_state == AccountState.REDUCE_ONLY
            and not result.reconciliation_event.position_diff_qty
            and set(engine.last_reconcile_order_mismatches)
            == {f"{cid}:missing_on_exchange" for cid in deferred}
        ):
            engine.connection_known = True
        if (
            any(o.state == OrderState.CANCEL_PENDING for o in engine.orders.values())
            and result.zero_diff
        ):
            self._block()
            result = replace(result, zero_diff=False, final_account_state=engine.account_state)
        for symbol in self.adapter.caps.symbols:
            pos = snap.positions.get(symbol, ZERO)
            bound = engine.position_stop_px.get(symbol)
            covered = max((o.coverage(symbol, pos, bound) for o in snap.orders), default=ZERO)
            gap = max(ZERO, abs(pos) - covered)
            since = min(
                (f.fill_ns // NS_PER_MS for f in observed.fills if f.symbol == symbol), default=None
            )
            self._measure(symbol, gap, since=since)
        self.worker._persist_snapshot(allow_recovery=allow_recovery)
        return result

    def _send(self, signal: SignalIntent, *, child_seq=0, replaces=None):
        engine = self.engine
        now_ns = self.adapter.now_ms() * NS_PER_MS
        limit = signal.order_type in (OrderType.LIMIT_POST_ONLY, OrderType.LIMIT)
        admission = engine.admit_and_reserve_order(
            signal=signal,
            filter_spec=self.worker.filters.get(signal.symbol),
            now_ns=now_ns,
            child_seq=child_seq,
            replaces_order_id=replaces,
            order_px=signal.decision_reference_px if limit else None,
        )
        cid = admission.client_order_id
        require(admission.admitted and cid, "ORDER_ADMISSION_DENIED")
        local = engine.orders[cid]
        stop = local.intent_kind == IntentKind.PROTECTIVE_STOP
        request = TradeOrderRequestV1(
            cid,
            local.symbol,
            "BUY" if local.side > 0 else "SELL",
            "BOTH",
            "LIMIT" if limit else local.order_type.value,
            local.original_qty,
            local.order_px if limit else None,
            local.stop_px if stop else None,
            local.reduce_only,
            local.tif.value if limit else None,
            stop,
        )
        engine.mark_submitted(cid, submit_ns=now_ns)
        self.worker._persist_snapshot()  # A process death after this point is query-only.
        try:
            ack = self.adapter.submit(request)
        except SourceBlocked as exc:
            # Preflight failed before a POST. Lost POST replies always return ambiguous ACKs.
            engine.on_order_reject(cid, event_ns=now_ns, reason=exc.code)
            self.worker._persist_snapshot()
            raise
        if ack.ambiguous:
            engine.on_submit_unknown(cid, event_ns=now_ns, reason=ack.error_code or "AMBIGUOUS")
        elif ack.status == TradeOrderState.REJECTED:
            engine.on_order_reject(cid, event_ns=now_ns, reason=ack.error_code or "REJECTED")
        elif stop:
            # Do not let the kernel count an ACK as a stop until independently observed.
            try:
                row = next(
                    (o for o in self.adapter.open_orders() if o.ack.client_order_id == cid), None
                )
                require(
                    row and row.covers(local.symbol, engine.positions[local.symbol], local.stop_px),
                    "UNVERIFIED_PROTECTION",
                )
                self._matches(local, row)
                require(row.ack.exchange_order_id == ack.exchange_order_id, "VENUE_ORDER_MISMATCH")
            except SourceBlocked:
                engine.on_submit_unknown(cid, event_ns=now_ns, reason="UNVERIFIED_PROTECTION")
                ack = TradeOrderAckV1(
                    TradeOrderState.UNKNOWN,
                    None,
                    cid,
                    error_code="UNVERIFIED_PROTECTION",
                    ambiguous=True,
                )
            else:
                engine.on_order_ack(
                    cid, ack_ns=self.worker._now_ns(), exchange_event_ns=row.updated_ms * NS_PER_MS
                )
                self._measure(local.symbol, ZERO)
        else:
            engine.on_order_ack(cid, ack_ns=now_ns, exchange_event_ns=now_ns)
        self.worker._persist_snapshot()
        return ack

    def _protect(self, symbol, replaces=None, *, stop_px: Decimal | None = None):
        engine = self.engine
        pos = engine.positions[symbol]
        parents = [
            o
            for o in engine.orders.values()
            if o.symbol == symbol and o.intent_kind == IntentKind.ENTRY and o.cumulative_filled_qty
        ]
        require(parents and symbol in engine.position_stop_px, "UNKNOWN_PROTECTION_BOUND")
        parent = parents[-1]
        if stop_px is not None:
            target_stop = number(stop_px, positive=True)
        elif replaces is not None and engine.orders[replaces].stop_px is not None:
            target_stop = engine.orders[replaces].stop_px
        else:
            target_stop = engine.position_stop_px[symbol]
        seq = 1 + max(
            (o.child_seq for o in engine.orders.values() if o.symbol == symbol), default=0
        )
        signal = SignalIntent(
            strategy_hash=engine.ledger.get_intent(parent.intent_id).strategy_hash,
            signal_id=parent.signal_id,
            symbol=symbol,
            side=-1 if pos > 0 else 1,
            origin_ms=self.adapter.now_ms(),
            decision_reference_px=engine.last_marks[symbol],
            requested_risk_usdt=ZERO,
            target_qty=abs(pos),
            stop_px=target_stop,
            exit_policy_id="PROTECTIVE_SL",
            sizing_policy_hash="stage_b",
            intent_kind=IntentKind.PROTECTIVE_STOP,
            order_type=OrderType.STOP_MARKET,
            tif=TimeInForce.GTC,
            reduce_only=True,
            parent_intent_id=parent.intent_id,
        )
        ack = self._send(signal, child_seq=seq, replaces=replaces)
        if ack.status == TradeOrderState.REJECTED and self.exposure(symbol).unprotected_qty:
            if ack.error_code in ("WOULD_IMMEDIATELY_TRIGGER", "INSUFFICIENT_MARGIN"):
                ack = self._send(
                    replace(
                        signal, intent_kind=IntentKind.EMERGENCY_REDUCE, order_type=OrderType.MARKET
                    ),
                    child_seq=seq + 1,
                )
            if ack.status == TradeOrderState.REJECTED:
                engine.on_unconfirmable_residual(
                    symbol=symbol, residual_qty=abs(pos), event_ns=self.worker._now_ns()
                )
                self.worker._persist_snapshot()
        elif ack.status == TradeOrderState.ACKNOWLEDGED and replaces:
            self._cancel(replaces)
        return ack

    @exact_decimal
    def _recover(self, *, allow_recovery=False):
        try:
            result = self._scan(allow_recovery)
            engine = self.engine
            # One bounded protection attempt per symbol per recovery. Never loop on a lost ACK.
            for symbol in sorted(self.adapter.caps.symbols):
                if (
                    self.exposure(symbol).unprotected_qty
                    and engine.connection_known
                    and engine.account_state == AccountState.REDUCE_ONLY
                    and not engine.has_submit_unknown_orders()
                    and not any(
                        o.symbol == symbol
                        and o.intent_kind == IntentKind.EMERGENCY_REDUCE
                        and o.state not in TERMINAL_ORDER_STATES
                        for o in engine.orders.values()
                    )
                ):
                    active = engine.active_protection_by_symbol.get(symbol, [])
                    ack = self._protect(symbol, active[-1] if active else None)
                    require(not ack.ambiguous, "UNVERIFIED_PROTECTION")
                    result = self._scan()
            return result
        except Exception:
            self._block()
            if not self.worker.persistence_uncertain:
                self.worker._persist_snapshot()
            raise

    def reconcile(self) -> RecoveryResult:
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            return self._recover()

    @exact_decimal
    def submit(self, signal: SignalIntent) -> TradeOrderAckV1:
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            require(
                self.engine.account_state in (AccountState.READY, AccountState.ACTIVE),
                "NEW_RISK_BLOCKED",
            )
            require(
                signal.intent_kind in (IntentKind.ENTRY, IntentKind.EXIT)
                and signal.order_type
                in (OrderType.LIMIT, OrderType.LIMIT_POST_ONLY, OrderType.MARKET)
                and signal.reduce_only == (signal.intent_kind == IntentKind.EXIT)
                and (
                    signal.order_type != OrderType.LIMIT_POST_ONLY or signal.tif == TimeInForce.GTX
                )
                and signal.symbol in self.adapter.caps.symbols,
                "INVALID_SIGNAL",
            )
            require(
                self._recover().zero_diff
                and self.engine.account_state == AccountState.READY
                and not self.exposure(signal.symbol).unprotected_qty,
                "NEW_RISK_BLOCKED",
            )
            require(
                signal.reduce_only
                or (
                    not self.engine.positions.get(signal.symbol)
                    and not any(
                        o.symbol == signal.symbol
                        and not o.reduce_only
                        and o.state not in TERMINAL_ORDER_STATES
                        for o in self.engine.orders.values()
                    )
                ),
                "POSITION_ALREADY_OPEN",
            )
            ack = self._send(signal)
            if ack.executed_qty or ack.status in (
                TradeOrderState.CANCELED,
                TradeOrderState.EXPIRED,
            ):
                self._recover()
            return ack

    def _cancel(self, cid):
        local = self.engine.orders[cid]
        require(local.state in (OrderState.ACKNOWLEDGED, OrderState.PARTIAL), "CANCEL_NOT_ALLOWED")
        self.engine.request_cancel(cid, cancel_request_ns=self.worker._now_ns())
        self.worker._persist_snapshot()
        return self.adapter.cancel(
            local.symbol, cid, is_algo=local.intent_kind == IntentKind.PROTECTIVE_STOP
        )

    def cancel(self, cid):
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            require(
                self.engine.orders[cid].intent_kind != IntentKind.PROTECTIVE_STOP,
                "REPLACEMENT_REQUIRED",
            )
            ack = self._cancel(cid)
            if ack.ambiguous:
                self._block()
                self.worker._persist_snapshot()
            else:
                self._recover()
            return ack

    def replace_stop(self, cid, new_stop_px: Decimal | None = None):
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            old = self.engine.orders[cid]
            require(
                old.intent_kind == IntentKind.PROTECTIVE_STOP
                and old.state == OrderState.ACKNOWLEDGED
                and self._recover().zero_diff,
                "NO_ACTIVE_STOP",
            )
            pos = self.engine.positions.get(old.symbol, ZERO)
            require(pos != ZERO, "NO_ACTIVE_STOP")
            if new_stop_px is not None:
                target_stop = number(new_stop_px, positive=True)
                bound = old.stop_px
                require(
                    bound is not None
                    and (target_stop >= bound if pos > ZERO else target_stop <= bound),
                    "UNVERIFIED_REPLACEMENT",
                )
            else:
                target_stop = old.stop_px
            ack = self._protect(old.symbol, cid, stop_px=target_stop)
            if not ack.ambiguous:
                self._recover()
            return ack

    def kill_switch(self) -> dict[str, Any]:
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            self.engine._trigger_halt(
                reason="MANUAL_KILL_SWITCH", now_ns=self.worker._now_ns(), detail="OWNER_ARMED"
            )
            self.worker._persist_snapshot()
            attempted: list[str] = []
            canceled: list[str] = []
            failed: dict[str, str] = {}
            for cid, order in list(self.engine.orders.items()):
                if order.intent_kind == IntentKind.ENTRY and order.state in (
                    OrderState.ACKNOWLEDGED,
                    OrderState.PARTIAL,
                ):
                    attempted.append(cid)
                    try:
                        ack = self._cancel(cid)
                    except SourceBlocked as exc:
                        failed[cid] = exc.code
                    except Exception as exc:
                        if self.worker.persistence_uncertain:
                            raise
                        failed[cid] = type(exc).__name__
                    else:
                        if ack.status == TradeOrderState.CANCELED:
                            canceled.append(cid)
                        else:
                            failed[cid] = ack.error_code or ack.status.value
            return {
                "halted": True,
                "attempted": tuple(attempted),
                "canceled": tuple(canceled),
                "failed": failed,
            }

    def disarm(self, *, owner_confirmed=False):
        with self.worker._lock:
            self.worker._assert_not_quarantined()
            require(owner_confirmed is True, "OWNER_DISARM_REQUIRED")
            self.worker._clear_manual_halt(self.worker._now_ns(), "OWNER_DISARM", "STAGE_B")
            if (
                self.engine.account_state == AccountState.HALTED
                and not self.engine.sticky_halt_reasons
            ):
                self.engine._transition_account(AccountState.DISABLED, reason="OWNER_DISARM")
            return self._recover()
