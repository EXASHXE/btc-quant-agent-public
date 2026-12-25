"""Pure-stdlib venue adapter protocol and deterministic offline SimulatedTakerVenue."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

from ..execution_kernel import (
    BPS_SCALE,
    NS_PER_MS,
    ONE,
    TERMINAL_ORDER_STATES,
    ZERO,
    EffectiveFilterSpec,
    ExecutionSafetyEngine,
    IntentKind,
    LiquidityRole,
    ObservedAccountSnapshot,
    ObservedFillRecord,
    ObservedFundingRecord,
    ObservedOrderSnapshot,
    OrderState,
    SinkOrderRequest,
    exact_decimal,
    parse_decimal,
    resolve_effective_filter,
)
from ..strategy_contracts import require_exact_int
from .models import DEFAULT_REBALANCE_IMPACT_BPS, VenueOrderResult, _parse_symbol_extrema


@runtime_checkable
class RebalanceVenueAdapter(Protocol):
    """Minimal venue interface for PortfolioRebalancer order submission and cancellation."""

    def submit_order(
        self,
        request: SinkOrderRequest,
        *,
        ref_px: Decimal,
        filter_spec: EffectiveFilterSpec,
        now_ms: int,
    ) -> VenueOrderResult: ...

    def cancel_order(
        self,
        client_order_id: str,
        *,
        symbol: str,
        is_algo: bool,
        now_ms: int,
    ) -> bool: ...


class SimulatedTakerVenue:
    """Independent deterministic offline taker + Algo-SL venue tracking its own book for EXEC-08."""

    def __init__(
        self,
        *,
        initial_cash: Decimal,
        impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
        connection_epoch: int = 1,
    ) -> None:
        self.initial_cash = parse_decimal(initial_cash, name="initial_cash")
        self.impact_bps = parse_decimal(impact_bps, name="impact_bps")
        if self.impact_bps < ZERO:
            raise ValueError("impact_bps must be non-negative")
        self.connection_epoch = int(connection_epoch)
        self.cash: Decimal = self.initial_cash
        self.total_fees_usdt: Decimal = ZERO
        self.total_funding_usdt: Decimal = ZERO
        self.positions: dict[str, Decimal] = {}
        self.open_orders: dict[str, ObservedOrderSnapshot] = {}
        self.fills: list[ObservedFillRecord] = []
        self.funding_settlements: list[ObservedFundingRecord] = []
        self._fill_seq: int = 0

    @exact_decimal
    def submit_order(
        self,
        request: SinkOrderRequest,
        *,
        ref_px: Decimal,
        filter_spec: EffectiveFilterSpec,
        now_ms: int,
    ) -> VenueOrderResult:
        ev_ns = request.submit_ns + 100
        if request.intent_kind == IntentKind.PROTECTIVE_STOP:
            snap = ObservedOrderSnapshot(
                client_order_id=request.client_order_id,
                symbol=request.symbol,
                side=request.side,
                order_state=OrderState.ACKNOWLEDGED,
                original_qty=request.qty,
                cumulative_filled_qty=ZERO,
                remaining_qty=request.qty,
                order_px=request.price,
                reduce_only=request.reduce_only,
                intent_kind=request.intent_kind,
                exchange_event_ns=ev_ns,
                order_type=request.order_type,
                stop_px=request.stop_price,
            )
            self.open_orders[request.client_order_id] = snap
            return VenueOrderResult(
                accepted=True,
                order_state=OrderState.ACKNOWLEDGED,
                fills=(),
                exchange_event_ns=ev_ns,
            )

        # Market taker execution for ENTRY / EXIT / FLATTEN / EMERGENCY_REDUCE
        self._fill_seq += 1
        fill_px = ref_px * (ONE + Decimal(request.side) * self.impact_bps / BPS_SCALE)
        fee_usdt = request.qty * fill_px * filter_spec.taker_fee_bps / BPS_SCALE
        fill_ns = request.submit_ns + 200
        fill_id = f"vfill:{request.client_order_id}:{now_ms}:{self._fill_seq}"
        rec = ObservedFillRecord(
            fill_id=fill_id,
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side,
            fill_ns=fill_ns,
            fill_px=fill_px,
            fill_qty=request.qty,
            aggressor_side=request.side,
            liquidity_role=LiquidityRole.TAKER,
            fee_amount=fee_usdt,
            fee_asset="USDT",
            fee_usdt=fee_usdt,
            arrival_mid=ref_px,
            reference_px=ref_px,
            exchange_event_ns=fill_ns,
            receive_ns=fill_ns,
        )
        signed_delta = Decimal(request.side) * request.qty
        new_pos = self.positions.get(request.symbol, ZERO) + signed_delta
        if new_pos == ZERO:
            self.positions.pop(request.symbol, None)
        else:
            self.positions[request.symbol] = new_pos
        self.cash -= signed_delta * fill_px + fee_usdt
        self.total_fees_usdt += fee_usdt
        self.fills.append(rec)
        return VenueOrderResult(
            accepted=True,
            order_state=OrderState.ACKNOWLEDGED,
            fills=(rec,),
            exchange_event_ns=ev_ns,
        )

    def cancel_order(
        self,
        client_order_id: str,
        *,
        symbol: str,
        is_algo: bool,
        now_ms: int,
    ) -> bool:
        del symbol, is_algo, now_ms
        self.open_orders.pop(client_order_id, None)
        return True

    @exact_decimal
    def check_stop_triggers(
        self,
        symbol_extrema: Mapping[str, Any],
        *,
        now_ms: int,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
    ) -> tuple[ObservedFillRecord, ...]:
        """Trigger and fill any active PROTECTIVE_STOP crossed by symbol bar [low, high] extrema."""
        require_exact_int(now_ms, "now_ms", minimum=1)
        parsed = _parse_symbol_extrema(symbol_extrema)
        resolver = filter_resolver or resolve_effective_filter
        triggered: list[ObservedFillRecord] = []
        for cid in sorted(self.open_orders):
            order = self.open_orders.get(cid)
            if order is None:
                continue
            if (
                order.intent_kind != IntentKind.PROTECTIVE_STOP
                or order.order_state not in (OrderState.ACKNOWLEDGED, OrderState.PARTIAL)
                or order.stop_px is None
                or order.remaining_qty <= ZERO
            ):
                continue
            extrema = parsed.get(order.symbol)
            if extrema is None:
                continue
            bar_low, bar_high = extrema
            stop_px = order.stop_px
            crossed = (order.side == -1 and bar_low <= stop_px) or (
                order.side == 1 and bar_high >= stop_px
            )
            if not crossed:
                continue
            cur_pos = self.positions.get(order.symbol, ZERO)
            if cur_pos == ZERO:
                self.open_orders.pop(cid, None)
                continue
            expected_side = -1 if cur_pos > ZERO else 1
            if order.side != expected_side:
                continue
            fill_qty = min(order.remaining_qty, abs(cur_pos))
            if fill_qty <= ZERO:
                continue

            if order.side == -1:
                base_px = min(stop_px, bar_high)
                fill_px = base_px * (ONE - self.impact_bps / BPS_SCALE)
            else:
                base_px = max(stop_px, bar_low)
                fill_px = base_px * (ONE + self.impact_bps / BPS_SCALE)
            eff = resolver(order.symbol, now_ms)
            taker_bps = eff.taker_fee_bps if eff is not None else Decimal("4.0")
            fee_usdt = fill_qty * fill_px * taker_bps / BPS_SCALE

            self._fill_seq += 1
            fill_ns = max(now_ms * NS_PER_MS, order.exchange_event_ns + 1) + self._fill_seq
            fill_id = f"slfill:{cid}:{now_ms}:{self._fill_seq}"
            rec = ObservedFillRecord(
                fill_id=fill_id,
                client_order_id=cid,
                symbol=order.symbol,
                side=order.side,
                fill_ns=fill_ns,
                fill_px=fill_px,
                fill_qty=fill_qty,
                aggressor_side=order.side,
                liquidity_role=LiquidityRole.TAKER,
                fee_amount=fee_usdt,
                fee_asset="USDT",
                fee_usdt=fee_usdt,
                arrival_mid=stop_px,
                reference_px=stop_px,
                exchange_event_ns=fill_ns,
                receive_ns=fill_ns,
            )
            signed_delta = Decimal(order.side) * fill_qty
            new_pos = cur_pos + signed_delta
            if new_pos == ZERO:
                self.positions.pop(order.symbol, None)
            else:
                self.positions[order.symbol] = new_pos
            self.cash -= signed_delta * fill_px + fee_usdt
            self.total_fees_usdt += fee_usdt
            self.fills.append(rec)
            new_rem = order.remaining_qty - fill_qty
            if new_rem <= ZERO:
                self.open_orders.pop(cid, None)
            else:
                self.open_orders[cid] = ObservedOrderSnapshot(
                    client_order_id=order.client_order_id,
                    symbol=order.symbol,
                    side=order.side,
                    order_state=OrderState.PARTIAL,
                    original_qty=order.original_qty,
                    cumulative_filled_qty=order.cumulative_filled_qty + fill_qty,
                    remaining_qty=new_rem,
                    order_px=order.order_px,
                    reduce_only=order.reduce_only,
                    intent_kind=order.intent_kind,
                    exchange_event_ns=fill_ns,
                    order_type=order.order_type,
                    stop_px=order.stop_px,
                )
            triggered.append(rec)
        return tuple(triggered)

    @exact_decimal
    def apply_funding(self, record: ObservedFundingRecord) -> None:
        if any(f.settlement_id == record.settlement_id for f in self.funding_settlements):
            return
        self.cash += record.observed_funding
        self.total_funding_usdt += record.observed_funding
        self.funding_settlements.append(record)

    def query_account_snapshot(self, *, checkpoint_ns: int) -> ObservedAccountSnapshot:
        return ObservedAccountSnapshot(
            checkpoint_ns=checkpoint_ns,
            connection_epoch=self.connection_epoch,
            cash=self.cash,
            total_fees_usdt=self.total_fees_usdt,
            positions={s: q for s, q in sorted(self.positions.items()) if q != ZERO},
            open_orders=tuple(
                self.open_orders[cid] for cid in sorted(self.open_orders)
            ),
            fills=tuple(self.fills),
            funding_settlements=tuple(self.funding_settlements),
        )

    def sync_from_engine(self, engine: ExecutionSafetyEngine) -> None:
        """Align independent venue view with a restored engine's committed state."""
        self.cash = engine.cash
        self.total_fees_usdt = engine.total_fees_usdt
        self.total_funding_usdt = engine.total_funding_usdt
        self.connection_epoch = max(self.connection_epoch, engine.connection_epoch)
        self.positions = {s: q for s, q in engine.positions.items() if q != ZERO}
        self.open_orders.clear()
        for cid, order in sorted(engine.orders.items()):
            if order.state in TERMINAL_ORDER_STATES:
                continue
            self.open_orders[cid] = ObservedOrderSnapshot(
                client_order_id=cid,
                symbol=order.symbol,
                side=order.side,
                order_state=order.state,
                original_qty=order.original_qty,
                cumulative_filled_qty=order.cumulative_filled_qty,
                remaining_qty=order.remaining_qty,
                order_px=order.order_px,
                reduce_only=order.reduce_only,
                intent_kind=order.intent_kind,
                exchange_event_ns=order.ack_ns or order.submit_ns or 0,
                order_type=order.order_type,
                stop_px=order.stop_px,
            )
