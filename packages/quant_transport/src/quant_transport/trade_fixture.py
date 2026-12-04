"""In-memory SIMULATION exchange. Tests supply all trigger and fill events."""

import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from decimal import Context, Decimal, InvalidOperation, localcontext
from threading import Lock

from .routes import is_symbol
from .trade_routes import order_route
from .trade_transport import TradeMode, TradeOrderAckV1, TradeOrderRequestV1, TradeOrderState

_CLIENT_ID = re.compile(r"[.A-Za-z0-9_:/-]{1,36}")
_ACTIVE = frozenset({TradeOrderState.ACKNOWLEDGED, TradeOrderState.PARTIALLY_FILLED})
_STOP = frozenset({"STOP", "STOP_MARKET"})
_TAKE_PROFIT = frozenset({"TAKE_PROFIT", "TAKE_PROFIT_MARKET"})
_LIMIT = frozenset({"LIMIT", "STOP", "TAKE_PROFIT"})
_ZERO = Decimal(0)
# Positive fixture inputs have at most 18 places on either side of the decimal point.
_ARITHMETIC = Context(prec=80)


def _positive(value: Decimal | str | int | None) -> Decimal:
    if type(value) not in (Decimal, str, int):
        raise ValueError("INVALID_DECIMAL")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("INVALID_DECIMAL") from None
    if not number.is_finite() or not 0 < number < 10**18 or number.as_tuple().exponent < -18:
        raise ValueError("INVALID_DECIMAL")
    return number


def _valid_identity(symbol: str, client_order_id: str | None) -> bool:
    return is_symbol(symbol) and type(client_order_id) is str and bool(_CLIENT_ID.fullmatch(client_order_id))


def _normalize(request: TradeOrderRequestV1) -> TradeOrderRequestV1:
    if not _valid_identity(request.symbol, request.client_order_id):
        raise ValueError("INVALID_ORDER_IDENTITY")
    if request.side not in ("BUY", "SELL") or request.position_side not in ("BOTH", "LONG", "SHORT"):
        raise ValueError("INVALID_ORDER_SIDE")
    if not isinstance(request.order_type, str):
        raise TypeError("INVALID_ORDER_TYPE")
    if type(request.reduce_only) is not bool:
        raise ValueError("INVALID_REDUCE_ONLY")
    if request.is_algo:
        if request.order_type not in _STOP | _TAKE_PROFIT or not request.reduce_only:
            raise ValueError("INVALID_ALGO_PROTECTION")
        stop_price = _positive(request.stop_price)
    else:
        if request.order_type not in ("MARKET", "LIMIT") or request.stop_price is not None:
            raise ValueError("INVALID_ORDINARY_ORDER")
        stop_price = None
    if request.order_type in _LIMIT:
        price = _positive(request.price)
        if request.time_in_force not in (None, "GTC"):
            raise ValueError("INVALID_TIME_IN_FORCE")
        time_in_force = "GTC"
    else:
        if request.price is not None or request.time_in_force is not None:
            raise ValueError("UNEXPECTED_PRICE_OR_TIME_IN_FORCE")
        price = time_in_force = None
    return replace(
        request, quantity=_positive(request.quantity), price=price,
        stop_price=stop_price, time_in_force=time_in_force,
    )


def _rejected(client_order_id: str, code: str) -> TradeOrderAckV1:
    return TradeOrderAckV1(TradeOrderState.REJECTED, None, client_order_id, error_code=code)


@dataclass(slots=True)
class _Order:
    original: TradeOrderRequestV1
    request: TradeOrderRequestV1
    ack: TradeOrderAckV1
    triggered: bool = False
    notional: Decimal = _ZERO


class FixtureExchange:
    """One isolated position book and one idempotency record per client order ID."""

    mode = TradeMode.SIMULATION

    def __init__(self, *, timeout_after_accept: Collection[str] = ()) -> None:
        self._orders: dict[str, _Order] = {}
        self._positions: dict[tuple[str, str], Decimal] = {}
        self._timeout_after_accept = frozenset(timeout_after_accept)
        self._lock = Lock()

    def position(self, symbol: str, position_side: str = "BOTH") -> Decimal:
        """Return the signed fixture position, with shorts represented as negative quantities."""
        with self._lock:
            return self._positions.get((symbol, position_side), _ZERO)

    def submit(self, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        order_route("POST", is_algo=request.is_algo)
        client_id = request.client_order_id
        try:
            request = _normalize(request)
        except (TypeError, ValueError) as error:
            return _rejected(client_id, str(error))

        with self._lock, localcontext(_ARITHMETIC):
            existing = self._orders.get(client_id)
            if existing is not None:
                if request == existing.original:
                    return existing.ack
                return _rejected(client_id, "CLIENT_ORDER_ID_CONFLICT")
            if not self._valid_position_effect(request):
                return _rejected(client_id, "POSITION_SIDE_CONFLICT")
            if request.reduce_only and request.quantity > self._reducible(request):
                return _rejected(client_id, "REDUCE_ONLY_VIOLATION")

            ack = TradeOrderAckV1(TradeOrderState.ACKNOWLEDGED, f"SIM-{len(self._orders) + 1}", client_id)
            self._orders[client_id] = _Order(request, request, ack)
            if client_id in self._timeout_after_accept:
                return TradeOrderAckV1(
                    TradeOrderState.UNKNOWN, None, client_id, error_code="SIMULATED_TIMEOUT", ambiguous=True,
                )
            return ack

    def query(
        self, symbol: str, client_order_id: str | None = None, *,
        is_algo: bool = False, exchange_order_id: str | None = None,
    ) -> TradeOrderAckV1:
        order_route("GET", is_algo=is_algo)
        with self._lock:
            order = self._lookup(symbol, client_order_id, is_algo, exchange_order_id)
            return order.ack if order is not None else _rejected(client_order_id or "", "ORDER_NOT_FOUND")

    def amend(self, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        order_route("PUT", is_algo=request.is_algo)
        client_id = request.client_order_id
        try:
            request = _normalize(request)
        except (TypeError, ValueError) as error:
            return _rejected(client_id, str(error))

        with self._lock, localcontext(_ARITHMETIC):
            order = self._lookup(request.symbol, client_id, False)
            if order is None:
                return _rejected(client_id, "ORDER_NOT_FOUND")
            return self._amend(order, request)

    def amend_order(
        self, symbol: str, *, client_order_id: str | None, exchange_order_id: str | None,
        side: str, quantity: str, price: str,
    ) -> TradeOrderAckV1:
        order_route("PUT", is_algo=False)
        with self._lock, localcontext(_ARITHMETIC):
            order = self._lookup(symbol, client_order_id, False, exchange_order_id)
            if order is None:
                return _rejected(client_order_id or "", "ORDER_NOT_FOUND")
            try:
                request = _normalize(replace(order.request, side=side, quantity=quantity, price=price))
            except (TypeError, ValueError) as error:
                return _rejected(order.request.client_order_id, str(error))
            return self._amend(order, request)

    def _amend(self, order: _Order, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        client_id = request.client_order_id
        if order.ack.status not in _ACTIVE or order.request.order_type != "LIMIT":
            return _rejected(client_id, "ORDER_NOT_AMENDABLE")
        if replace(order.request, quantity=request.quantity, price=request.price) != request:
            return _rejected(client_id, "AMEND_FIELDS_FORBIDDEN")
        remaining = request.quantity - order.ack.executed_qty
        if remaining <= 0:
            return _rejected(client_id, "AMEND_QUANTITY_TOO_SMALL")
        if request.reduce_only and remaining > self._reducible(request):
            return _rejected(client_id, "REDUCE_ONLY_VIOLATION")
        order.request = request
        return order.ack

    def cancel(
        self, symbol: str, client_order_id: str | None = None, *,
        is_algo: bool = False, exchange_order_id: str | None = None,
    ) -> TradeOrderAckV1:
        order_route("DELETE", is_algo=is_algo)
        with self._lock:
            order = self._lookup(symbol, client_order_id, is_algo, exchange_order_id)
            if order is None:
                return _rejected(client_order_id or "", "ORDER_NOT_FOUND")
            if order.ack.status in _ACTIVE:
                order.ack = replace(order.ack, status=TradeOrderState.CANCELED)
            return order.ack

    def trigger(self, symbol: str, client_order_id: str, mark_price: Decimal | str | int) -> TradeOrderAckV1:
        """Latch a protective order when a supplied mark reaches its trigger."""
        mark = _positive(mark_price)
        with self._lock:
            order = self._lookup(symbol, client_order_id, True)
            if order is None:
                return _rejected(client_order_id, "ORDER_NOT_FOUND")
            if order.ack.status in _ACTIVE:
                request = order.request
                triggers_above = (request.side == "BUY") == (request.order_type in _STOP)
                crossed = mark >= request.stop_price if triggers_above else mark <= request.stop_price
                order.triggered = order.triggered or crossed
            return order.ack

    def fill(
        self,
        symbol: str,
        client_order_id: str,
        quantity: Decimal | str | int,
        price: Decimal | str | int,
        *,
        is_algo: bool = False,
    ) -> TradeOrderAckV1:
        """Apply a deterministic fixture fill, capping any reduce-only fill to the current position."""
        quantity, price = _positive(quantity), _positive(price)
        with self._lock, localcontext(_ARITHMETIC):
            order = self._lookup(symbol, client_order_id, is_algo)
            if order is None:
                return _rejected(client_order_id, "ORDER_NOT_FOUND")
            if order.ack.status not in _ACTIVE:
                return _rejected(client_order_id, "ORDER_NOT_FILLABLE")
            if is_algo and not order.triggered:
                return _rejected(client_order_id, "ORDER_NOT_TRIGGERED")

            request = order.request
            remaining = request.quantity - order.ack.executed_qty
            if quantity > remaining:
                return _rejected(client_order_id, "FILL_QUANTITY_EXCEEDS_ORDER")
            if request.price is not None and (
                (request.side == "BUY" and price > request.price)
                or (request.side == "SELL" and price < request.price)
            ):
                return _rejected(client_order_id, "FILL_PRICE_OUTSIDE_LIMIT")

            available = self._reducible(request) if request.reduce_only else remaining
            executed = min(quantity, available)
            executed_qty = order.ack.executed_qty + executed
            if executed:
                key = (symbol, request.position_side)
                change = executed if request.side == "BUY" else -executed
                self._positions[key] = self._positions.get(key, _ZERO) + change
                order.notional += executed * price

            error_code = None
            if executed == remaining:
                status = TradeOrderState.FILLED
            elif executed == available and request.reduce_only:
                status, error_code = TradeOrderState.CANCELED, "REDUCE_ONLY_REMAINDER_CANCELED"
            else:
                status = TradeOrderState.PARTIALLY_FILLED
            order.ack = replace(
                order.ack, status=status, executed_qty=executed_qty, error_code=error_code,
                avg_price=order.notional / executed_qty if executed_qty else None,
            )
            return order.ack

    def _lookup(
        self, symbol: str, client_order_id: str | None, is_algo: bool,
        exchange_order_id: str | None = None,
    ) -> _Order | None:
        if client_order_id is None and exchange_order_id is not None:
            order = next((row for row in self._orders.values()
                          if row.ack.exchange_order_id == exchange_order_id), None)
        elif _valid_identity(symbol, client_order_id):
            order = self._orders.get(client_order_id)
        else:
            return None
        if (order is not None and order.request.symbol == symbol and order.request.is_algo is is_algo
                and (exchange_order_id is None or order.ack.exchange_order_id == exchange_order_id)):
            return order
        return None

    def _reducible(self, request: TradeOrderRequestV1) -> Decimal:
        position = self._positions.get((request.symbol, request.position_side), _ZERO)
        return max(_ZERO, position if request.side == "SELL" else -position)

    @staticmethod
    def _valid_position_effect(request: TradeOrderRequestV1) -> bool:
        if request.position_side == "BOTH":
            return True
        increasing_side = "BUY" if request.position_side == "LONG" else "SELL"
        return request.reduce_only == (request.side != increasing_side)
