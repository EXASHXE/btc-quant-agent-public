"""In-memory SIMULATION exchange supporting GTX post-only, TTL expiry, funding, and faults.

100% pure Python stdlib. Tests and quant-execution-worker supply deterministic triggers,
book snapshots, fills, funding settlements, and fault schedules.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from threading import Lock

from .routes import is_symbol
from .trade_routes import (
    LIMIT_TIME_IN_FORCE,
    POST_ONLY_TIF,
    KernelOrderState,
    TradeMode,
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,
    map_trade_state_to_kernel,
    order_route,
)

_CLIENT_ID = re.compile(r"[.A-Za-z0-9_:/-]{1,36}")
_ACTIVE = frozenset({TradeOrderState.ACKNOWLEDGED, TradeOrderState.PARTIALLY_FILLED})
_STOP = frozenset({"STOP", "STOP_MARKET"})
_TAKE_PROFIT = frozenset({"TAKE_PROFIT", "TAKE_PROFIT_MARKET"})
_LIMIT = frozenset({"LIMIT", "STOP", "TAKE_PROFIT"})
_ZERO = Decimal(0)
_BPS_SCALE = Decimal(10_000)
# Positive fixture inputs have at most 18 places on either side of the decimal point.
_ARITHMETIC = Context(prec=80, rounding=ROUND_HALF_EVEN)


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


def _signed_decimal(value: Decimal | str | int) -> Decimal:
    if type(value) not in (Decimal, str, int):
        raise ValueError("INVALID_DECIMAL")
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise ValueError("INVALID_DECIMAL") from None
    if not number.is_finite() or abs(number) >= 10**18:
        raise ValueError("INVALID_DECIMAL")
    return number


def _valid_identity(symbol: str, client_order_id: str | None) -> bool:
    return (
        is_symbol(symbol)
        and type(client_order_id) is str
        and bool(_CLIENT_ID.fullmatch(client_order_id))
    )


def _normalize(request: TradeOrderRequestV1) -> TradeOrderRequestV1:
    if not _valid_identity(request.symbol, request.client_order_id):
        raise ValueError("INVALID_ORDER_IDENTITY")
    if request.side not in ("BUY", "SELL") or request.position_side not in (
        "BOTH",
        "LONG",
        "SHORT",
    ):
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
        allowed_tif = (None, "GTC") if request.is_algo else (None, *LIMIT_TIME_IN_FORCE)
        if request.time_in_force not in allowed_tif:
            raise ValueError("INVALID_TIME_IN_FORCE")
        time_in_force = request.time_in_force or "GTC"
    else:
        if request.price is not None or request.time_in_force is not None:
            raise ValueError("UNEXPECTED_PRICE_OR_TIME_IN_FORCE")
        price = time_in_force = None
    return replace(
        request,
        quantity=_positive(request.quantity),
        price=price,
        stop_price=stop_price,
        time_in_force=time_in_force,
    )


def _rejected(client_order_id: str, code: str) -> TradeOrderAckV1:
    return TradeOrderAckV1(TradeOrderState.REJECTED, None, client_order_id, error_code=code)


@dataclass(frozen=True, slots=True)
class TopOfBook:
    """Deterministic top-of-book quote used for GTX post-only crossing checks."""

    symbol: str
    bid: Decimal
    ask: Decimal
    mark: Decimal
    updated_ms: int = 0


@dataclass(frozen=True, slots=True)
class FixtureFill:
    """Immutable fill record emitted by FixtureExchange."""

    fill_id: str
    client_order_id: str
    exchange_order_id: str
    symbol: str
    side: str
    position_side: str
    quantity: Decimal
    price: Decimal
    liquidity_role: str
    fee_usdt: Decimal
    fill_ms: int


@dataclass(frozen=True, slots=True)
class FixtureFundingSettlement:
    """Immutable funding settlement record emitted by FixtureExchange."""

    settlement_id: str
    symbol: str
    position_side: str
    signed_position_qty: Decimal
    funding_rate: Decimal
    mark_price: Decimal
    cashflow_usdt: Decimal
    settlement_ms: int


@dataclass(slots=True)
class _Order:
    original: TradeOrderRequestV1
    request: TradeOrderRequestV1
    ack: TradeOrderAckV1
    triggered: bool = False
    notional: Decimal = _ZERO
    cancel_pending: bool = False
    expires_ms: int | None = None
    submitted_ms: int = 0


class FixtureExchange:
    """Isolated SIMULATION exchange with GTX post-only, TTL expiry, funding & fault injection."""

    mode = TradeMode.SIMULATION

    def __init__(
        self,
        *,
        timeout_after_accept: Collection[str] = (),
        timeout_before_accept: Collection[str] = (),
        cancel_delay_ids: Collection[str] = (),
        reject_post_only_ids: Collection[str] = (),
        rate_limit_ids: Collection[str] = (),
        initial_cash: Decimal | str | int = Decimal("10000"),
        maker_fee_bps: Decimal | str | int = Decimal("2.0"),
        taker_fee_bps: Decimal | str | int = Decimal("5.0"),
    ) -> None:
        self._orders: dict[str, _Order] = {}
        self._positions: dict[tuple[str, str], Decimal] = {}
        self._books: dict[str, TopOfBook] = {}
        self._fills: list[FixtureFill] = []
        self._funding: dict[str, FixtureFundingSettlement] = {}
        self._timeout_after_accept = set(timeout_after_accept)
        self._timeout_before_accept = set(timeout_before_accept)
        self._cancel_delay_ids = set(cancel_delay_ids)
        self._reject_post_only_ids = set(reject_post_only_ids)
        self._rate_limit_ids = set(rate_limit_ids)
        self._disconnected: bool = False
        self._connection_epoch: int = 1
        self._cash: Decimal = _positive(initial_cash)
        self._maker_fee_bps: Decimal = _signed_decimal(maker_fee_bps)
        self._taker_fee_bps: Decimal = _signed_decimal(taker_fee_bps)
        self._total_fees_usdt: Decimal = _ZERO
        self._total_funding_usdt: Decimal = _ZERO
        self._fill_seq: int = 0
        self._lock = Lock()

    # ------------------------------------------------------------------
    # Book, Fault Injection & Accounting Accessors
    # ------------------------------------------------------------------

    @property
    def cash(self) -> Decimal:
        with self._lock:
            return self._cash

    @property
    def total_fees_usdt(self) -> Decimal:
        with self._lock:
            return self._total_fees_usdt

    @property
    def total_funding_usdt(self) -> Decimal:
        with self._lock:
            return self._total_funding_usdt

    @property
    def connection_epoch(self) -> int:
        with self._lock:
            return self._connection_epoch

    def set_disconnected(self, disconnected: bool) -> int:
        """Inject or recover a simulated venue disconnect; increments epoch on reconnect."""
        with self._lock:
            was_disconnected = self._disconnected
            self._disconnected = bool(disconnected)
            if was_disconnected and not self._disconnected:
                self._connection_epoch += 1
            return self._connection_epoch

    def set_top_of_book(
        self,
        symbol: str,
        bid: Decimal | str | int,
        ask: Decimal | str | int,
        *,
        mark: Decimal | str | int | None = None,
        updated_ms: int = 0,
    ) -> TopOfBook:
        """Set deterministic top-of-book quotes for GTX post-only crossing validation."""
        if not is_symbol(symbol):
            raise ValueError("INVALID_SYMBOL")
        bid_d = _positive(bid)
        ask_d = _positive(ask)
        if bid_d > ask_d:
            raise ValueError("CROSSED_BOOK")
        mark_d = _positive(mark) if mark is not None else (bid_d + ask_d) / Decimal(2)
        tob = TopOfBook(symbol=symbol, bid=bid_d, ask=ask_d, mark=mark_d, updated_ms=updated_ms)
        with self._lock:
            self._books[symbol] = tob
        return tob

    def position(self, symbol: str, position_side: str = "BOTH") -> Decimal:
        """Return the signed fixture position, with shorts represented as negative quantities."""
        with self._lock:
            return self._positions.get((symbol, position_side), _ZERO)

    def positions(self) -> dict[tuple[str, str], Decimal]:
        with self._lock:
            return {k: v for k, v in self._positions.items() if v != _ZERO}

    def fills(self) -> tuple[FixtureFill, ...]:
        with self._lock:
            return tuple(self._fills)

    def funding_settlements(self) -> tuple[FixtureFundingSettlement, ...]:
        with self._lock:
            return tuple(self._funding.values())

    def is_cancel_pending(self, client_order_id: str) -> bool:
        with self._lock:
            order = self._orders.get(client_order_id)
            return bool(order is not None and order.cancel_pending)

    def kernel_state(self, client_order_id: str) -> KernelOrderState | None:
        """Return canonical 11-state KernelOrderState for a tracked order."""
        with self._lock:
            order = self._orders.get(client_order_id)
            if order is None:
                return None
            return map_trade_state_to_kernel(order.ack.status, cancel_pending=order.cancel_pending)

    def open_orders(self) -> tuple[TradeOrderRequestV1, ...]:
        with self._lock:
            return tuple(
                row.request for row in self._orders.values() if row.ack.status in _ACTIVE
            )

    def open_order_records(self) -> list[dict[str, object]]:
        with self._lock:
            out: list[dict[str, object]] = []
            for row in self._orders.values():
                if row.ack.status not in _ACTIVE:
                    continue
                out.append(
                    {
                        "client_order_id": row.request.client_order_id,
                        "exchange_order_id": row.ack.exchange_order_id,
                        "symbol": row.request.symbol,
                        "side": row.request.side,
                        "order_type": row.request.order_type,
                        "time_in_force": row.request.time_in_force,
                        "quantity": row.request.quantity,
                        "executed_qty": row.ack.executed_qty,
                        "remaining_qty": row.request.quantity - row.ack.executed_qty,
                        "price": row.request.price,
                        "stop_price": row.request.stop_price,
                        "reduce_only": row.request.reduce_only,
                        "is_algo": row.request.is_algo,
                        "status": row.ack.status.value,
                        "kernel_state": map_trade_state_to_kernel(
                            row.ack.status, cancel_pending=row.cancel_pending
                        ).value,
                        "cancel_pending": row.cancel_pending,
                        "expires_ms": row.expires_ms,
                    }
                )
            return out

    # ------------------------------------------------------------------
    # Order Lifecycle Operations
    # ------------------------------------------------------------------

    def submit(
        self,
        request: TradeOrderRequestV1,
        *,
        ttl_ms: int | None = None,
        now_ms: int = 0,
    ) -> TradeOrderAckV1:
        order_route("POST", is_algo=request.is_algo)
        client_id = request.client_order_id
        try:
            request = _normalize(request)
        except (TypeError, ValueError) as error:
            return _rejected(client_id, str(error))

        if ttl_ms is not None and (type(ttl_ms) is not int or ttl_ms <= 0):
            return _rejected(client_id, "INVALID_TTL_MS")

        with self._lock, localcontext(_ARITHMETIC):
            if self._disconnected:
                return TradeOrderAckV1(
                    TradeOrderState.UNKNOWN,
                    None,
                    client_id,
                    error_code="DISCONNECTED",
                    ambiguous=True,
                )
            existing = self._orders.get(client_id)
            if existing is not None:
                if request == existing.original:
                    return existing.ack
                return _rejected(client_id, "CLIENT_ORDER_ID_CONFLICT")
            if client_id in self._rate_limit_ids:
                return _rejected(client_id, "RATE_LIMITED")
            if client_id in self._timeout_before_accept:
                # Crash/timeout BEFORE venue accept: order does NOT exist on venue!
                return TradeOrderAckV1(
                    TradeOrderState.UNKNOWN,
                    None,
                    client_id,
                    error_code="SIMULATED_TIMEOUT_BEFORE_ACCEPT",
                    ambiguous=True,
                )
            if not self._valid_position_effect(request):
                return _rejected(client_id, "POSITION_SIDE_CONFLICT")
            if request.reduce_only and request.quantity > self._reducible(request):
                return _rejected(client_id, "REDUCE_ONLY_VIOLATION")

            # GTX Post-Only crossing protection
            if request.time_in_force == POST_ONLY_TIF:
                if client_id in self._reject_post_only_ids:
                    return _rejected(client_id, "POST_ONLY_WOULD_CROSS")
                tob = self._books.get(request.symbol)
                if tob is not None and request.price is not None:
                    would_cross = (
                        (request.side == "BUY" and request.price >= tob.ask)
                        or (request.side == "SELL" and request.price <= tob.bid)
                    )
                    if would_cross:
                        return _rejected(client_id, "POST_ONLY_WOULD_CROSS")

            ack = TradeOrderAckV1(
                TradeOrderState.ACKNOWLEDGED, f"SIM-{len(self._orders) + 1}", client_id
            )
            expires_ms = (now_ms + ttl_ms) if ttl_ms is not None else None
            self._orders[client_id] = _Order(
                request,
                request,
                ack,
                expires_ms=expires_ms,
                submitted_ms=now_ms,
            )
            if client_id in self._timeout_after_accept:
                return TradeOrderAckV1(
                    TradeOrderState.UNKNOWN,
                    None,
                    client_id,
                    error_code="SIMULATED_TIMEOUT",
                    ambiguous=True,
                )
            return ack

    def register_ttl(self, client_order_id: str, expires_ms: int) -> bool:
        """Attach or update a deterministic TTL expiry timestamp on an active order."""
        if type(expires_ms) is not int or expires_ms <= 0:
            raise ValueError("INVALID_TTL_EXPIRY")
        with self._lock:
            order = self._orders.get(client_order_id)
            if order is None or order.ack.status not in _ACTIVE:
                return False
            order.expires_ms = expires_ms
            return True

    def expire_orders(self, now_ms: int) -> list[TradeOrderAckV1]:
        """Expire all active orders whose TTL ``expires_ms <= now_ms``."""
        if type(now_ms) is not int or now_ms < 0:
            raise ValueError("INVALID_NOW_MS")
        expired: list[TradeOrderAckV1] = []
        with self._lock:
            for order in self._orders.values():
                if (
                    order.ack.status in _ACTIVE
                    and order.expires_ms is not None
                    and now_ms >= order.expires_ms
                ):
                    order.cancel_pending = False
                    order.ack = replace(
                        order.ack,
                        status=TradeOrderState.EXPIRED,
                        error_code="TTL_EXPIRED",
                        ambiguous=False,
                    )
                    expired.append(order.ack)
        return expired

    def query(
        self,
        symbol: str,
        client_order_id: str | None = None,
        *,
        is_algo: bool = False,
        exchange_order_id: str | None = None,
    ) -> TradeOrderAckV1:
        order_route("GET", is_algo=is_algo)
        with self._lock:
            if self._disconnected:
                return TradeOrderAckV1(
                    TradeOrderState.UNKNOWN,
                    None,
                    client_order_id or "",
                    error_code="DISCONNECTED",
                    ambiguous=True,
                )
            order = self._lookup(symbol, client_order_id, is_algo, exchange_order_id)
            return (
                order.ack
                if order is not None
                else _rejected(client_order_id or "", "ORDER_NOT_FOUND")
            )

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
        self,
        symbol: str,
        *,
        client_order_id: str | None,
        exchange_order_id: str | None,
        side: str,
        quantity: str,
        price: str,
    ) -> TradeOrderAckV1:
        order_route("PUT", is_algo=False)
        with self._lock, localcontext(_ARITHMETIC):
            order = self._lookup(symbol, client_order_id, False, exchange_order_id)
            if order is None:
                return _rejected(client_order_id or "", "ORDER_NOT_FOUND")
            try:
                request = _normalize(
                    replace(order.request, side=side, quantity=quantity, price=price)
                )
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
        self,
        symbol: str,
        client_order_id: str | None = None,
        *,
        is_algo: bool = False,
        exchange_order_id: str | None = None,
    ) -> TradeOrderAckV1:
        order_route("DELETE", is_algo=is_algo)
        with self._lock:
            if self._disconnected:
                return TradeOrderAckV1(
                    TradeOrderState.UNKNOWN,
                    None,
                    client_order_id or "",
                    error_code="DISCONNECTED",
                    ambiguous=True,
                )
            order = self._lookup(symbol, client_order_id, is_algo, exchange_order_id)
            if order is None:
                return _rejected(client_order_id or "", "ORDER_NOT_FOUND")
            if order.ack.status in _ACTIVE:
                if order.request.client_order_id in self._cancel_delay_ids:
                    order.cancel_pending = True
                    return replace(
                        order.ack,
                        error_code="CANCEL_PENDING",
                        ambiguous=True,
                    )
                order.cancel_pending = False
                order.ack = replace(order.ack, status=TradeOrderState.CANCELED)
            return order.ack

    def finalize_cancel(
        self,
        symbol: str,
        client_order_id: str,
        *,
        is_algo: bool = False,
    ) -> TradeOrderAckV1:
        """Complete a delayed CANCEL_PENDING cancel unless a race fill already finished it."""
        with self._lock:
            order = self._lookup(symbol, client_order_id, is_algo)
            if order is None:
                return _rejected(client_order_id, "ORDER_NOT_FOUND")
            order.cancel_pending = False
            if order.ack.status in _ACTIVE:
                order.ack = replace(
                    order.ack,
                    status=TradeOrderState.CANCELED,
                    error_code=None,
                    ambiguous=False,
                )
            return order.ack

    def trigger(
        self, symbol: str, client_order_id: str, mark_price: Decimal | str | int
    ) -> TradeOrderAckV1:
        """Latch a protective order when a supplied mark reaches its trigger."""
        mark = _positive(mark_price)
        with self._lock:
            order = self._lookup(symbol, client_order_id, True)
            if order is None:
                return _rejected(client_order_id, "ORDER_NOT_FOUND")
            if order.ack.status in _ACTIVE:
                request = order.request
                triggers_above = (request.side == "BUY") == (request.order_type in _STOP)
                crossed = (
                    mark >= request.stop_price if triggers_above else mark <= request.stop_price
                )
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
        fill_ms: int = 0,
        liquidity_role: str | None = None,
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
                notional = executed * price
                order.notional += notional

                role = liquidity_role
                if role is None:
                    role = (
                        "MAKER"
                        if (request.order_type == "LIMIT" and request.time_in_force in ("GTX", "GTC"))
                        else "TAKER"
                    )
                fee_bps = self._maker_fee_bps if role == "MAKER" else self._taker_fee_bps
                fee_usdt = notional * fee_bps / _BPS_SCALE
                signed_cash = (-notional if request.side == "BUY" else notional) - fee_usdt
                self._cash += signed_cash
                self._total_fees_usdt += fee_usdt
                self._fill_seq += 1
                self._fills.append(
                    FixtureFill(
                        fill_id=f"sim_fill_{self._fill_seq:06d}",
                        client_order_id=client_order_id,
                        exchange_order_id=order.ack.exchange_order_id or "",
                        symbol=symbol,
                        side=request.side,
                        position_side=request.position_side,
                        quantity=executed,
                        price=price,
                        liquidity_role=role,
                        fee_usdt=fee_usdt,
                        fill_ms=fill_ms,
                    )
                )

            error_code = None
            if executed == remaining:
                status = TradeOrderState.FILLED
                order.cancel_pending = False
            elif executed == available and request.reduce_only:
                status, error_code = TradeOrderState.CANCELED, "REDUCE_ONLY_REMAINDER_CANCELED"
                order.cancel_pending = False
            else:
                status = TradeOrderState.PARTIALLY_FILLED
            order.ack = replace(
                order.ack,
                status=status,
                executed_qty=executed_qty,
                error_code=error_code,
                avg_price=order.notional / executed_qty if executed_qty else None,
            )
            return order.ack

    def apply_funding(
        self,
        symbol: str,
        funding_rate: Decimal | str | int,
        mark_price: Decimal | str | int,
        *,
        settlement_ms: int,
        settlement_id: str | None = None,
        position_side: str = "BOTH",
    ) -> FixtureFundingSettlement:
        """Apply an idempotent funding settlement against the current fixture position."""
        if not is_symbol(symbol):
            raise ValueError("INVALID_SYMBOL")
        rate = _signed_decimal(funding_rate)
        mark = _positive(mark_price)
        if type(settlement_ms) is not int or settlement_ms < 0:
            raise ValueError("INVALID_SETTLEMENT_MS")
        sid = settlement_id or f"fund:{symbol}:{position_side}:{settlement_ms}"
        with self._lock, localcontext(_ARITHMETIC):
            existing = self._funding.get(sid)
            if existing is not None:
                return existing
            pos = self._positions.get((symbol, position_side), _ZERO)
            # Positive funding rate: longs pay (-), shorts receive (+).
            cashflow = -pos * mark * rate
            self._cash += cashflow
            self._total_funding_usdt += cashflow
            record = FixtureFundingSettlement(
                settlement_id=sid,
                symbol=symbol,
                position_side=position_side,
                signed_position_qty=pos,
                funding_rate=rate,
                mark_price=mark,
                cashflow_usdt=cashflow,
                settlement_ms=settlement_ms,
            )
            self._funding[sid] = record
            return record

    def _lookup(
        self,
        symbol: str,
        client_order_id: str | None,
        is_algo: bool,
        exchange_order_id: str | None = None,
    ) -> _Order | None:
        if client_order_id is None and exchange_order_id is not None:
            order = next(
                (
                    row
                    for row in self._orders.values()
                    if row.ack.exchange_order_id == exchange_order_id
                ),
                None,
            )
        elif _valid_identity(symbol, client_order_id):
            order = self._orders.get(client_order_id)
        else:
            return None
        if (
            order is not None
            and order.request.symbol == symbol
            and order.request.is_algo is is_algo
            and (exchange_order_id is None or order.ack.exchange_order_id == exchange_order_id)
        ):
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
