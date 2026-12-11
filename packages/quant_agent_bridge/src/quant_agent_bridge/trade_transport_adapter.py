"""Connect the coordinator's order protocol to the offline Layer 3 transport."""

from quant_transport.trade_transport import (
    TradeOrderAckV1,
    TradeTransportAdapter,
)
from quant_transport.trade_transport import (
    TradeOrderRequestV1 as TransportOrderRequest,
)

from .trade_contracts import TradeMode, TradeOrderRequestV1


class CoordinatorTradeTransportAdapter:
    """Translate bridge requests and preserve both forms of fixture order identity."""

    def __init__(self, transport: TradeTransportAdapter) -> None:
        self._transport = transport

    @property
    def mode(self) -> TradeMode:
        return TradeMode(self._transport.mode.value)

    def submit_order(self, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        return self._transport.submit(TransportOrderRequest(
            client_order_id=request.client_order_id,
            symbol=request.symbol,
            side=request.side,
            position_side=request.position_side,
            order_type=request.order_type,
            quantity=request.quantity,
            price=request.price,
            stop_price=request.stop_price,
            reduce_only=request.reduce_only,
            time_in_force=request.time_in_force,
            is_algo=request.is_algo,
        ))

    def query_order(
        self, *, symbol: str, client_order_id: str | None = None,
        exchange_order_id: str | None = None, is_algo: bool = False,
    ) -> TradeOrderAckV1:
        return self._transport.query(
            symbol, client_order_id, exchange_order_id=exchange_order_id, is_algo=is_algo,
        )

    def cancel_order(
        self, *, symbol: str, client_order_id: str | None = None,
        exchange_order_id: str | None = None, is_algo: bool = False,
    ) -> TradeOrderAckV1:
        return self._transport.cancel(
            symbol, client_order_id, exchange_order_id=exchange_order_id, is_algo=is_algo,
        )

    def amend_order(
        self, *, symbol: str, client_order_id: str | None = None,
        exchange_order_id: str | None = None, side: str, quantity: str, price: str,
    ) -> TradeOrderAckV1:
        return self._transport.amend_order(
            symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id,
            side=side, quantity=quantity, price=price,
        )
