"""Pure-stdlib USD-M order models, response parsers, parameter builders, and pre-trade risk checks."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal

from ..clock import TIMING_MODEL
from ..routes import is_symbol, require
from ..trade_routes import (
    LIMIT_TIME_IN_FORCE,
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,
)
from .signing import _INVALID, _MONEY, _STALE, _ZERO, _client, _wire, number, venue_id

_ALGO_TRANSIENT_STATES = frozenset({"TRIGGERING", "TRIGGERED"})
_ALGO_TRANSIENT_CODES = frozenset({f"ALGO_{s}" for s in _ALGO_TRANSIENT_STATES})
_STATES = {
    "NEW": TradeOrderState.ACKNOWLEDGED,
    "PARTIALLY_FILLED": TradeOrderState.PARTIALLY_FILLED,
    "FILLED": TradeOrderState.FILLED,
    "CANCELED": TradeOrderState.CANCELED,
    "EXPIRED": TradeOrderState.EXPIRED,
    "EXPIRED_IN_MATCH": TradeOrderState.EXPIRED,
    "REJECTED": TradeOrderState.REJECTED,
}


@dataclass(frozen=True, slots=True)
class LiveRiskCaps:
    principal_usdt: Decimal
    max_order_notional: Decimal
    max_leverage: int
    symbols: frozenset[str]

    def __post_init__(self):
        principal = number(self.principal_usdt, positive=True)
        limit = number(self.max_order_notional, positive=True)
        require(
            type(self.max_leverage) is int
            and 1 <= self.max_leverage <= 5
            and principal <= 500
            and limit <= _MONEY.multiply(principal, Decimal(self.max_leverage))
            and type(self.symbols) is frozenset
            and 0 < len(self.symbols) <= 10
            and all(map(is_symbol, self.symbols)),
            "INVALID_LIVE_RISK_CAPS",
        )
        object.__setattr__(self, "principal_usdt", principal)
        object.__setattr__(self, "max_order_notional", limit)


@dataclass(frozen=True, slots=True)
class VenueOrder:
    ack: TradeOrderAckV1
    symbol: str
    side: str
    order_type: str
    quantity: Decimal
    reduce_only: bool
    price: Decimal | None
    stop: Decimal | None
    tif: str | None
    is_algo: bool
    updated_ms: int
    child_order_id: str | None

    def coverage(self, symbol: str, position: Decimal, bound: Decimal | None) -> Decimal:
        if (
            self.symbol == symbol
            and self.reduce_only
            and self.order_type == "STOP_MARKET"
            and self.side == ("SELL" if position > 0 else "BUY")
            and self.stop is not None
            and bound is not None
            and (self.stop >= bound if position > 0 else self.stop <= bound)
            and self.ack.status in (TradeOrderState.ACKNOWLEDGED, TradeOrderState.PARTIALLY_FILLED)
            and position
        ):
            return self.quantity - self.ack.executed_qty
        return _ZERO

    def covers(self, symbol: str, position: Decimal, bound: Decimal) -> bool:
        return self.coverage(symbol, position, bound) >= abs(position) > 0


@dataclass(frozen=True, slots=True)
class VenueSnapshot:
    captured_ms: int
    cash: Decimal
    positions: dict[str, Decimal]
    marks: dict[str, Decimal]
    orders: tuple[VenueOrder, ...]
    trades: tuple[dict, ...] = field(repr=False)
    income: tuple[dict, ...] = field(repr=False)


def _ack(row, algo, *, symbol=None, client=None):
    require(type(row) is dict, _INVALID)
    cid = _client(row.get("clientAlgoId" if algo else "clientOrderId"))
    require(
        (client is None or client == cid)
        and is_symbol(row.get("symbol"))
        and (symbol is None or symbol == row["symbol"]),
        _INVALID,
    )
    status = row.get("algoStatus" if algo else "status")
    if algo and status in _ALGO_TRANSIENT_STATES:
        executed = number(row.get("actualQty", row.get("executedQty", "0")))
        require(executed >= 0, _INVALID)
        avg = number(row.get("avgPrice", "0"))
        return TradeOrderAckV1(
            TradeOrderState.UNKNOWN,
            venue_id(row.get("algoId")),
            cid,
            executed,
            avg or None,
            error_code=f"ALGO_{status}",
            ambiguous=True,
        )
    if algo and status == "FINISHED":
        # A triggered conditional is not itself a fill. Require actual execution evidence.
        require(row.get("actualOrderId") and row.get("actualQty"), _INVALID)
        status = "FILLED"
        row = {**row, "executedQty": row["actualQty"]}
    require(type(status) is str and status in _STATES, _INVALID)
    executed = number(row.get("executedQty", "0" if algo else None))
    require(
        executed >= 0
        and (status not in ("NEW", "REJECTED") or executed == 0)
        and (status not in ("FILLED", "PARTIALLY_FILLED") or executed > 0),
        _INVALID,
    )
    avg = number(row.get("avgPrice", "0"))
    return TradeOrderAckV1(
        _STATES[status],
        venue_id(row.get("algoId" if algo else "orderId")),
        cid,
        executed,
        avg or None,
    )


def _order(row, algo, *, symbol=None, client=None):
    ack = _ack(row, algo, symbol=symbol, client=client)
    qty = number(row.get("quantity" if algo else "origQty"), positive=True)
    kind = row.get("orderType" if algo else "type")
    reduce = row.get("reduceOnly")
    updated = row.get("updateTime")
    is_transient_algo = algo and ack.error_code in _ALGO_TRANSIENT_CODES
    require(
        row.get("side") in ("BUY", "SELL")
        and row.get("positionSide") == "BOTH"
        and kind in ("LIMIT", "MARKET", "STOP_MARKET", "TAKE_PROFIT_MARKET")
        and type(reduce) is bool
        and type(updated) is int
        and updated > 0
        and ack.executed_qty <= qty
        and (
            is_transient_algo
            or (ack.status == TradeOrderState.FILLED) == (qty == ack.executed_qty)
        ),
        _INVALID,
    )
    price = number(row.get("price"), positive=True) if kind == "LIMIT" else None
    stop = (
        number(row.get("triggerPrice" if algo else "stopPrice"), positive=True)
        if kind in ("STOP_MARKET", "TAKE_PROFIT_MARKET")
        else None
    )
    return VenueOrder(
        ack,
        row["symbol"],
        row["side"],
        kind,
        qty,
        reduce,
        price,
        stop,
        row.get("timeInForce"),
        algo,
        updated,
        venue_id(row["actualOrderId"]) if algo and row.get("actualOrderId") else None,
    )


def build_order_params(
    request: TradeOrderRequestV1,
    validate_symbol: Callable[[str], str],
) -> dict[str, str]:
    require(
        type(request) is TradeOrderRequestV1
        and request.side in ("BUY", "SELL")
        and request.position_side == "BOTH"
        and type(request.reduce_only) is bool
        and type(request.is_algo) is bool,
        "INVALID_ORDER",
    )
    cid = _client(request.client_order_id)
    params = {
        "symbol": validate_symbol(request.symbol),
        "side": request.side,
        "positionSide": "BOTH",
        "type": request.order_type,
        "quantity": _wire(request.quantity),
        "reduceOnly": "true" if request.reduce_only else "false",
    }
    if request.is_algo:
        require(
            request.reduce_only
            and request.order_type in ("STOP_MARKET", "TAKE_PROFIT_MARKET")
            and request.price is None
            and request.time_in_force is None,
            "INVALID_ALGO_PROTECTION",
        )
        params.update(
            algoType="CONDITIONAL", clientAlgoId=cid, triggerPrice=_wire(request.stop_price)
        )
    else:
        require(
            request.order_type in ("MARKET", "LIMIT") and request.stop_price is None,
            "INVALID_ORDER",
        )
        params["newClientOrderId"] = cid
        if request.order_type == "LIMIT":
            require(request.time_in_force in LIMIT_TIME_IN_FORCE, "INVALID_TIME_IN_FORCE")
            params.update(timeInForce=request.time_in_force, price=_wire(request.price))
        else:
            require(
                request.price is None and request.time_in_force is None, "INVALID_MARKET_ORDER"
            )
    return params


def check_order_risk(
    *,
    request: TradeOrderRequestV1,
    caps: LiveRiskCaps,
    account: dict,
    wallet: Decimal,
    positions: dict[str, Decimal],
    marks: dict[str, Decimal],
    last_capture: int,
    unknown: dict[str, int],
    now_ms_fn: Callable[[], int],
    open_orders_fn: Callable[[], tuple[VenueOrder, ...]],
    amend: bool = False,
) -> None:
    stamp = account.get("snapshotTime", now_ms_fn())
    require(
        type(stamp) is int
        and max(last_capture, now_ms_fn() - TIMING_MODEL.fast_freshness_ms)
        <= stamp
        <= now_ms_fn() + TIMING_MODEL.edge_skew_ms,
        _STALE,
    )
    pos = positions.get(request.symbol, _ZERO)
    qty = number(request.quantity, positive=True)
    px = number(request.price or request.stop_price or marks[request.symbol], positive=True)
    require(qty * px <= caps.max_order_notional, "ORDER_NOTIONAL_CAP_EXCEEDED")
    if request.reduce_only:
        require(
            pos and request.side == ("SELL" if pos > 0 else "BUY") and qty <= abs(pos),
            "REDUCE_ONLY_VIOLATION",
        )
        if request.order_type in ("LIMIT", "TAKE_PROFIT_MARKET"):
            require(
                any(o.covers(request.symbol, pos, o.stop) for o in open_orders_fn()),
                "UNVERIFIED_PROTECTION",
            )
    else:
        require(not unknown, "QUERY_BEFORE_RETRY")
        require(not pos or amend, "POSITION_ALREADY_OPEN")
        gross = sum(abs(p) * marks[s] for s, p in positions.items())
        for order in open_orders_fn():
            if order.ack.client_order_id == request.client_order_id:
                require(amend, "QUERY_BEFORE_RETRY")
                continue
            if not order.reduce_only:
                gross += (order.quantity - order.ack.executed_qty) * (
                    order.price or marks[order.symbol]
                )
        require(gross + qty * px <= wallet * caps.max_leverage, "GROSS_CAP_EXCEEDED")


def build_order_identity(
    symbol: str,
    client_order_id: str | None,
    is_algo: bool,
    exchange_order_id: str | None,
    *,
    validate_symbol: Callable[[str], str],
    sent: dict[str, TradeOrderRequestV1],
) -> dict[str, str]:
    validate_symbol(symbol)
    require(type(is_algo) is bool and exchange_order_id is None, "CLIENT_ID_REQUIRED")
    cid = _client(client_order_id)
    known = sent.get(cid)
    require(
        not known or (known.symbol == symbol and known.is_algo == is_algo), "ORDER_ID_MISMATCH"
    )
    return {"clientAlgoId": cid} if is_algo else {"symbol": symbol, "origClientOrderId": cid}
