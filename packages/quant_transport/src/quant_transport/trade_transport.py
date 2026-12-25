"""Locked Layer 3 order types and explicit transport mode gate."""

from typing import TYPE_CHECKING, Protocol

from .routes import SourceBlocked, require
from .trade_routes import (
    TradeCredentials,
    TradeMode,
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,  # noqa: F401 - public transport type
)

if TYPE_CHECKING:
    from .binance_usdm_live import BinanceUsdmLiveAdapter, LiveOpener, LiveRiskCaps
    from .clock import SystemClock
    from .trade_fixture import FixtureExchange


class TradeTransport(Protocol):
    @property
    def mode(self) -> TradeMode: ...

    def submit(self, request: TradeOrderRequestV1) -> TradeOrderAckV1: ...

    def query(self, symbol: str, client_order_id: str, *, is_algo: bool = False) -> TradeOrderAckV1: ...

    def amend(self, request: TradeOrderRequestV1) -> TradeOrderAckV1: ...

    def cancel(self, symbol: str, client_order_id: str, *, is_algo: bool = False) -> TradeOrderAckV1: ...


class TradeTransportAdapter:
    """No dispatch by default. Live construction has no implicit credentials or network."""

    def __init__(
        self,
        mode: TradeMode = TradeMode.DISABLED,
        *,
        fixture: "FixtureExchange | None" = None,
        live_opt_in: bool = False,
        trade_credentials: TradeCredentials | None = None,
        risk_caps: "LiveRiskCaps | None" = None,
        opener: "LiveOpener | None" = None,
        clock: "SystemClock | None" = None,
        recv_window: int = 5000,
    ) -> None:
        try:
            self._mode = TradeMode(mode)
        except (TypeError, ValueError):
            raise SourceBlocked("TRADE_MODE_INVALID") from None

        self._fixture: FixtureExchange | None = None
        self._live: BinanceUsdmLiveAdapter | None = None
        if self._mode is TradeMode.LIVE_OWNER_CONFIRMED:
            from .binance_usdm_live import BinanceUsdmLiveAdapter as _Live

            self._live = _Live(
                mode=self._mode, live_opt_in=live_opt_in, trade_credentials=trade_credentials,
                risk_caps=risk_caps, opener=opener, clock=clock, recv_window=recv_window,
            )

        if self._mode is TradeMode.SIMULATION:
            from .trade_fixture import FixtureExchange as _FixtureExchange

            require(fixture is None or type(fixture) is _FixtureExchange, "TRADE_FIXTURE_REQUIRED")
            self._fixture = fixture if fixture is not None else _FixtureExchange()

    @property
    def mode(self) -> TradeMode:
        return self._mode

    @property
    def live(self) -> "BinanceUsdmLiveAdapter":
        if self._live is None:
            raise SourceBlocked("TRADE_DISABLED")
        return self._live

    def _exchange(self) -> "FixtureExchange | BinanceUsdmLiveAdapter":
        if self._live is not None:
            return self._live
        if self._fixture is None:
            raise SourceBlocked("TRADE_DISABLED")
        return self._fixture

    def submit(self, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        return self._exchange().submit(request)

    def query(
        self, symbol: str, client_order_id: str | None = None, *,
        is_algo: bool = False, exchange_order_id: str | None = None,
    ) -> TradeOrderAckV1:
        return self._exchange().query(
            symbol, client_order_id, is_algo=is_algo, exchange_order_id=exchange_order_id,
        )

    def amend(self, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        return self._exchange().amend(request)

    def cancel(
        self, symbol: str, client_order_id: str | None = None, *,
        is_algo: bool = False, exchange_order_id: str | None = None,
    ) -> TradeOrderAckV1:
        return self._exchange().cancel(
            symbol, client_order_id, is_algo=is_algo, exchange_order_id=exchange_order_id,
        )

    def amend_order(
        self, symbol: str, *, client_order_id: str | None, exchange_order_id: str | None,
        side: str, quantity: str, price: str,
    ) -> TradeOrderAckV1:
        return self._exchange().amend_order(
            symbol, client_order_id=client_order_id, exchange_order_id=exchange_order_id,
            side=side, quantity=quantity, price=price,
        )
