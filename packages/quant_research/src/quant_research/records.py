"""Immutable normalized research rows and causal slices."""

from collections.abc import Mapping
from dataclasses import dataclass, fields
from decimal import Decimal
from types import MappingProxyType

from ._common import (
    FRAMES,
    RESEARCH_SYMBOLS,
    ResearchError,
    decimal,
    timestamp,
)

ARCHIVE_FINAL_BAR = "ARCHIVE_FINAL_BAR"
ARCHIVE_SETTLEMENT_EVENT = "ARCHIVE_SETTLEMENT_EVENT"
MODELED_CONSERVATIVE_LAG = "MODELED_CONSERVATIVE_LAG"
RECORDED_EVENT_TIME = "RECORDED_EVENT_TIME"


class LookaheadError(ResearchError):
    """An observation was requested or supplied before its availability."""


def validate_symbol(symbol):
    if symbol not in RESEARCH_SYMBOLS:
        raise ResearchError("Unsupported USD-M symbol")


@dataclass(frozen=True, slots=True)
class Kline:
    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal | None = None
    trade_count: int | None = None
    taker_buy_volume: Decimal | None = None
    taker_buy_quote_volume: Decimal | None = None
    availability_basis: str = ARCHIVE_FINAL_BAR

    def __post_init__(self):
        validate_symbol(self.symbol)
        for value in (self.open_ms, self.close_ms, self.available_ms):
            timestamp(value)
        width = FRAMES.get(self.frame)
        if (
            width is None
            or self.open_ms % width
            or self.close_ms != self.open_ms + width
            or self.available_ms != self.close_ms
            or self.availability_basis != ARCHIVE_FINAL_BAR
        ):
            raise ResearchError("Kline timestamps must describe one complete aligned interval")
        for name in (
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "taker_buy_volume",
            "taker_buy_quote_volume",
        ):
            value = getattr(self, name)
            if value is not None or name in {"open", "high", "low", "close", "volume"}:
                object.__setattr__(self, name, decimal(value))
        if (
            not 0
            < self.low
            <= min(self.open, self.close)
            <= max(self.open, self.close)
            <= self.high
            or any(
                x is not None and x < 0
                for x in (
                    self.volume,
                    self.quote_volume,
                    self.taker_buy_volume,
                    self.taker_buy_quote_volume,
                )
            )
            or self.trade_count is not None
            and (type(self.trade_count) is not int or self.trade_count < 0)
        ):
            raise ResearchError("Invalid OHLCV or trade count")

    @property
    def event_ms(self):
        return self.close_ms

    @property
    def archive_close_ms(self):
        return self.close_ms - 1


@dataclass(frozen=True, slots=True)
class Funding:
    symbol: str
    funding_time_ms: int
    available_ms: int
    rate: Decimal
    mark_price: Decimal | None = None
    interval_hours: int | None = None
    availability_basis: str = ARCHIVE_SETTLEMENT_EVENT

    def __post_init__(self):
        validate_symbol(self.symbol)
        timestamp(self.funding_time_ms)
        timestamp(self.available_ms)
        if (
            self.available_ms != self.funding_time_ms
            or self.availability_basis != ARCHIVE_SETTLEMENT_EVENT
        ):
            raise ResearchError("Funding uses the archived settlement event time")
        if self.interval_hours is not None and (
            type(self.interval_hours) is not int or not 1 <= self.interval_hours <= 24
        ):
            raise ResearchError("Invalid archived funding interval in hours")
        object.__setattr__(self, "rate", decimal(self.rate))
        if self.mark_price is not None:
            object.__setattr__(self, "mark_price", decimal(self.mark_price))
            if self.mark_price <= 0:
                raise ResearchError("Funding mark price must be positive")

    @property
    def event_ms(self):
        return self.funding_time_ms


@dataclass(frozen=True, slots=True)
class OpenInterest:
    symbol: str
    create_time_ms: int
    available_ms: int
    sum_open_interest: Decimal
    sum_open_interest_value: Decimal | None = None
    availability_basis: str = RECORDED_EVENT_TIME

    def __post_init__(self):
        validate_symbol(self.symbol)
        timestamp(self.create_time_ms)
        timestamp(self.available_ms)
        lag = self.available_ms - self.create_time_ms
        if not (
            self.availability_basis == RECORDED_EVENT_TIME
            and lag == 0
            or self.availability_basis == MODELED_CONSERVATIVE_LAG
            and lag >= FRAMES["5m"]
        ):
            raise ResearchError("Invalid OI availability basis or lag")
        for field in ("sum_open_interest", "sum_open_interest_value"):
            value = getattr(self, field)
            if value is not None or field == "sum_open_interest":
                exact = decimal(value)
                if exact < 0:
                    raise ResearchError("Open interest must be nonnegative")
                object.__setattr__(self, field, exact)

    @property
    def event_ms(self):
        return self.create_time_ms


Observation = Kline | Funding | OpenInterest


@dataclass(frozen=True, slots=True)
class MarketSlice:
    symbol: str
    decision_ms: int
    bars: Mapping[str, tuple[Kline, ...]]
    funding: tuple[Funding, ...] = ()
    oi: tuple[OpenInterest, ...] = ()

    def __post_init__(self):
        validate_symbol(self.symbol)
        timestamp(self.decision_ms)
        frozen = {frame: tuple(rows) for frame, rows in self.bars.items()}
        for frame, rows in frozen.items():
            if frame not in FRAMES or any(
                not isinstance(row, Kline) or row.frame != frame for row in rows
            ):
                raise ResearchError("Mismatched kline series")
            self._validate(rows)
        for name, record_type in (("funding", Funding), ("oi", OpenInterest)):
            rows = tuple(getattr(self, name))
            if any(not isinstance(row, record_type) for row in rows):
                raise ResearchError("Mismatched observation series")
            self._validate(rows)
            object.__setattr__(self, name, rows)
        object.__setattr__(self, "bars", MappingProxyType(frozen))

    def require_visible(self, observation: Observation):
        if observation.available_ms > self.decision_ms:
            raise LookaheadError(
                f"Observation at {observation.available_ms} exceeds cutoff {self.decision_ms}"
            )
        if observation.symbol != self.symbol:
            raise ResearchError("Observation symbol differs from market slice")
        return observation

    def _validate(self, rows):
        previous = -1
        for row in rows:
            self.require_visible(row)
            if row.available_ms <= previous:
                raise ResearchError("Observations must be strictly chronological")
            previous = row.available_ms


# These correspond to the SQLite column order; Decimal values are encoded as TEXT.
TABLE_TYPES = {"klines": Kline, "funding": Funding, "oi": OpenInterest}
DECIMAL_FIELDS = {
    "klines": {
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "taker_buy_volume",
        "taker_buy_quote_volume",
    },
    "funding": {"rate", "mark_price"},
    "oi": {"sum_open_interest", "sum_open_interest_value"},
}


def values(record):
    row = (getattr(record, field.name) for field in fields(record))
    return tuple(format(value, "f") if isinstance(value, Decimal) else value for value in row)
