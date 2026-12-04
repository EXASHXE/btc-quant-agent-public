"""Locked Layer 3 order types and offline transport mode gate."""

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from .routes import SourceBlocked, require

if TYPE_CHECKING:
    from .trade_fixture import FixtureExchange


class TradeMode(StrEnum):
    DISABLED = "DISABLED"
    SIMULATION = "SIMULATION"
    LIVE_OWNER_CONFIRMED = "LIVE_OWNER_CONFIRMED"


class TradeOrderState(StrEnum):
    DRAFT = "DRAFT"
    PREVIEWED = "PREVIEWED"
    CONFIRMED = "CONFIRMED"
    SUBMITTING = "SUBMITTING"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"
    REJECTED = "REJECTED"


@dataclass(frozen=True, slots=True)
class TradeOrderRequestV1:
    client_order_id: str
    symbol: str
    side: str
    position_side: str
    order_type: str
    quantity: Decimal | str | int
    price: Decimal | str | int | None = None
    stop_price: Decimal | str | int | None = None
    reduce_only: bool = False
    time_in_force: str | None = None
    is_algo: bool = False


@dataclass(frozen=True, slots=True)
class TradeOrderAckV1:
    status: TradeOrderState
    exchange_order_id: str | None
    client_order_id: str
    executed_qty: Decimal = Decimal(0)
    avg_price: Decimal | None = None
    error_code: str | None = None
    ambiguous: bool = False


class TradeTransport(Protocol):
    @property
    def mode(self) -> TradeMode: ...

    def submit(self, request: TradeOrderRequestV1) -> TradeOrderAckV1: ...

    def query(self, symbol: str, client_order_id: str, *, is_algo: bool = False) -> TradeOrderAckV1: ...

    def amend(self, request: TradeOrderRequestV1) -> TradeOrderAckV1: ...

    def cancel(self, symbol: str, client_order_id: str, *, is_algo: bool = False) -> TradeOrderAckV1: ...


@dataclass(frozen=True, slots=True)
class TradeCredentials:
    """Explicit Layer 3 credentials. The offline adapter has no credential loader."""

    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)


class TradeTransportAdapter:
    """Dispatch only to an isolated fixture after enforcing the operating mode."""

    def __init__(
        self,
        mode: TradeMode = TradeMode.DISABLED,
        *,
        fixture: "FixtureExchange | None" = None,
        live_opt_in: bool = False,
        trade_credentials: TradeCredentials | None = None,
    ) -> None:
        try:
            self._mode = TradeMode(mode)
        except (TypeError, ValueError):
            raise SourceBlocked("TRADE_MODE_INVALID") from None

        self._fixture: FixtureExchange | None = None
        if self._mode is TradeMode.LIVE_OWNER_CONFIRMED:
            require(live_opt_in is True, "TRADE_LIVE_OPT_IN_REQUIRED")
            require(
                type(trade_credentials) is TradeCredentials
                and all(
                    type(value) is str and value.strip() not in ("", "NOT_CONFIGURED")
                    for value in (trade_credentials.api_key, trade_credentials.api_secret)
                ),
                "TRADE_LIVE_CREDENTIALS_REQUIRED",
            )
            raise SourceBlocked("TRADE_LIVE_UNAVAILABLE")

        if self._mode is TradeMode.SIMULATION:
            from .trade_fixture import FixtureExchange

            require(fixture is None or type(fixture) is FixtureExchange, "TRADE_FIXTURE_REQUIRED")
            self._fixture = fixture if fixture is not None else FixtureExchange()

    @property
    def mode(self) -> TradeMode:
        return self._mode

    def _exchange(self) -> "FixtureExchange":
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
