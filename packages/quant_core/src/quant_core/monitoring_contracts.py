"""Versioned JSON contracts shared by the local event bus and its consumers."""

from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal, Protocol
import re

from quant_transport.routes import is_symbol

from .model import digest

EventType = Literal["WATCH", "EXECUTABLE", "REGIME_SHIFT", "LIQUIDITY_SHIFT"]
MarketStatus = Literal["NO_SETUP", "WATCH", "EXECUTABLE", "INVALID"]
AccountStatus = Literal["UNAVAILABLE_LOCKED", "FRESH", "STALE"]
EVENT_TYPES = ("WATCH", "EXECUTABLE", "REGIME_SHIFT", "LIQUIDITY_SHIFT")
MARKET_STATUSES = ("NO_SETUP", "WATCH", "EXECUTABLE", "INVALID")
ACCOUNT_STATUSES = ("UNAVAILABLE_LOCKED", "FRESH", "STALE")
CONTEXT_STATUSES = ("OK", "PARTIAL", "UNAVAILABLE")
CANDIDATE_SCHEMA = "QUANT_CANDIDATE_EVENT_V1"
ACCOUNT_SCHEMA = "QUANT_ACCOUNT_CONTEXT_V1"
SHA256_PATTERN = r"[a-f0-9]{64}"
UTC_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z"
REGIME_PATTERN = r"1D_(UP|DOWN|RANGE|TRANSITION)\|4H_(UP|DOWN|RANGE|TRANSITION)"
DECIMAL_PATTERN = r"-?[0-9]{1,30}(?:\.[0-9]{1,30})?"
CODE_PATTERN = r"[A-Z][A-Z0-9_]{0,95}"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def utc_timestamp(ms: int) -> str:
    if type(ms) is not int or not 0 < ms <= 253_402_300_799_999:
        raise ValueError("INVALID_UTC_MILLISECONDS")
    return (EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def utc_milliseconds(value: str) -> int:
    _pattern(value, UTC_PATTERN, "UTC_TIMESTAMP")
    elapsed = datetime.fromisoformat(value) - EPOCH
    ms = elapsed // timedelta(milliseconds=1)
    if utc_timestamp(ms) != value:
        raise ValueError("INVALID_UTC_TIMESTAMP")
    return ms


def _pattern(value, pattern, field, *, nullable=False):
    if nullable and value is None:
        return
    if type(value) is not str or re.fullmatch(pattern, value) is None:
        raise ValueError(f"INVALID_{field}")


def _from_object(cls, value):
    if type(value) is not dict or value.keys() != {field.name for field in fields(cls)}:
        raise ValueError(f"INVALID_{cls.__name__.upper()}_FIELDS")
    return cls(**value)


@dataclass(frozen=True, slots=True)
class RadarSnapshotV1:
    context_sha256: str
    source_sha256: str
    context_status: Literal["OK", "PARTIAL", "UNAVAILABLE"]
    regime: str | None
    flow_end_utc: str | None
    liquidity_sweep: Literal["LONG", "SHORT", "NONE"] | None

    def __post_init__(self):
        _pattern(self.context_sha256, SHA256_PATTERN, "CONTEXT_SHA256")
        _pattern(self.source_sha256, SHA256_PATTERN, "RADAR_SOURCE_SHA256")
        if self.context_status not in CONTEXT_STATUSES:
            raise ValueError("INVALID_CONTEXT_STATUS")
        _pattern(self.regime, REGIME_PATTERN, "REGIME", nullable=True)
        if self.liquidity_sweep not in (None, "NONE", "LONG", "SHORT"):
            raise ValueError("INVALID_LIQUIDITY_SWEEP")
        if (self.flow_end_utc is None) != (self.liquidity_sweep is None):
            raise ValueError("INVALID_FLOW_BINDING")
        if self.flow_end_utc is not None:
            utc_milliseconds(self.flow_end_utc)


@dataclass(frozen=True, slots=True)
class MarketSnapshotV1:
    source_published_utc: str
    bar_cutoff_utc: str
    bid_price: str | None
    ask_price: str | None
    mark_price: str | None

    def __post_init__(self):
        if utc_milliseconds(self.bar_cutoff_utc) > utc_milliseconds(self.source_published_utc):
            raise ValueError("INVALID_MARKET_CLOCK")
        if (self.bid_price is None) != (self.ask_price is None):
            raise ValueError("INVALID_QUOTE_PAIR")
        for field in ("bid_price", "ask_price", "mark_price"):
            value = getattr(self, field)
            _pattern(value, DECIMAL_PATTERN, field.upper(), nullable=True)
            if value is not None and Decimal(value) <= 0:
                raise ValueError("INVALID_MARKET_PRICE")
        if self.bid_price is not None and Decimal(self.bid_price) > Decimal(self.ask_price):
            raise ValueError("INVALID_QUOTE_SPREAD")


@dataclass(frozen=True, slots=True)
class CandidateEventV1:
    schema: Literal["QUANT_CANDIDATE_EVENT_V1"]
    event_id: str
    symbol: str
    tick_utc: str
    event_type: EventType
    source_card_id: str
    source_publication_sha256: str
    source_lane: Literal["PERSONAL_PUBLIC_MARKET_GENUINE", "SYNTHETIC_QA_ONLY"]
    evaluated_utc: str
    strategy: str
    episode_id: str | None
    market_status: MarketStatus
    cooldown_key: str
    previous_signal: str | None
    market: MarketSnapshotV1
    radar: RadarSnapshotV1

    def __post_init__(self):
        if self.schema != CANDIDATE_SCHEMA or not is_symbol(self.symbol):
            raise ValueError("INVALID_CANDIDATE_SCHEMA_OR_SYMBOL")
        for field in ("event_id", "source_card_id", "source_publication_sha256", "cooldown_key"):
            _pattern(getattr(self, field), SHA256_PATTERN, field.upper())
        _pattern(self.episode_id, SHA256_PATTERN, "EPISODE_ID", nullable=True)
        _pattern(self.strategy, CODE_PATTERN, "STRATEGY")
        tick = utc_milliseconds(self.tick_utc)
        evaluated = utc_milliseconds(self.evaluated_utc)
        if (self.source_lane not in ("PERSONAL_PUBLIC_MARKET_GENUINE", "SYNTHETIC_QA_ONLY")
                or self.event_type not in EVENT_TYPES or self.market_status not in MARKET_STATUSES
                or type(self.market) is not MarketSnapshotV1 or type(self.radar) is not RadarSnapshotV1):
            raise ValueError("INVALID_CANDIDATE_MARKET")
        cutoff = utc_milliseconds(self.market.bar_cutoff_utc)
        published = utc_milliseconds(self.market.source_published_utc)
        if not tick <= cutoff <= published <= evaluated:
            raise ValueError("INVALID_CANDIDATE_MARKET_CLOCK")
        if self.radar.flow_end_utc is not None and utc_milliseconds(self.radar.flow_end_utc) > evaluated:
            raise ValueError("FUTURE_RADAR_FLOW")
        if self.event_type in ("WATCH", "EXECUTABLE"):
            if self.market_status != self.event_type or self.episode_id is None or self.previous_signal is not None:
                raise ValueError("INVALID_SETUP_EVENT")
            meaning = (self.episode_id,)
        elif self.event_type == "REGIME_SHIFT":
            _pattern(self.previous_signal, REGIME_PATTERN, "PREVIOUS_REGIME")
            if self.radar.regime is None or self.previous_signal == self.radar.regime:
                raise ValueError("INVALID_REGIME_SHIFT")
            meaning = (self.previous_signal, self.radar.regime)
        else:
            if (self.previous_signal not in ("NONE", "LONG", "SHORT")
                    or self.radar.liquidity_sweep not in ("LONG", "SHORT")
                    or self.previous_signal == self.radar.liquidity_sweep):
                raise ValueError("INVALID_LIQUIDITY_SHIFT")
            meaning = (self.previous_signal, self.radar.liquidity_sweep)
        if self.cooldown_key != digest([CANDIDATE_SCHEMA, self.symbol, self.strategy, self.event_type, meaning]):
            raise ValueError("INVALID_COOLDOWN_KEY")
        if self.event_id != digest([self.cooldown_key, self.tick_utc, self.source_card_id,
                                    self.source_publication_sha256]):
            raise ValueError("INVALID_EVENT_ID")

    def to_json_object(self) -> dict:
        return asdict(self)


def validate_candidate_event_v1(value: object) -> CandidateEventV1:
    """Validate the JSON shape, causal timestamps and deterministic identifiers."""
    if type(value) is not dict or not {"radar", "market"} <= value.keys():
        raise ValueError("INVALID_CANDIDATE_FIELDS")
    return _from_object(CandidateEventV1, {
        **value, "radar": _from_object(RadarSnapshotV1, value["radar"]),
        "market": _from_object(MarketSnapshotV1, value["market"]),
    })


@dataclass(frozen=True, slots=True)
class AccountContextV1:
    schema: Literal["QUANT_ACCOUNT_CONTEXT_V1"]
    status: AccountStatus
    as_of_utc: str | None
    gross_exposure_usdt: str | None
    net_exposure_usdt: str | None
    effective_leverage: str | None
    initial_margin_usdt: str | None
    available_margin_usdt: str | None

    def __post_init__(self):
        if self.schema != ACCOUNT_SCHEMA or self.status not in ACCOUNT_STATUSES:
            raise ValueError("INVALID_ACCOUNT_SCHEMA_OR_STATUS")
        metrics = (self.gross_exposure_usdt, self.net_exposure_usdt, self.effective_leverage,
                   self.initial_margin_usdt, self.available_margin_usdt)
        if self.status == "UNAVAILABLE_LOCKED":
            if any(value is not None for value in (self.as_of_utc, *metrics)):
                raise ValueError("ACCOUNT_LOCKED_FIELDS")
            return
        utc_milliseconds(self.as_of_utc)
        for value in metrics:
            _pattern(value, DECIMAL_PATTERN, "ACCOUNT_DECIMAL")
        gross, net, leverage, initial, available = map(Decimal, metrics)
        if not gross >= net.copy_abs() or min(leverage, initial, available) < 0:
            raise ValueError("ACCOUNT_AGGREGATE_RANGE")

    def to_json_object(self) -> dict:
        return asdict(self)


def validate_account_context_v1(value: object) -> AccountContextV1:
    return _from_object(AccountContextV1, value)


class AccountContextProvider(Protocol):
    def read(self) -> AccountContextV1: ...


class LockedAccountContextProvider:
    def read(self) -> AccountContextV1:
        return AccountContextV1(ACCOUNT_SCHEMA, "UNAVAILABLE_LOCKED", None, None, None, None, None, None)


def _string(pattern):
    return {"type": "string", "pattern": f"^(?:{pattern})$"}


def _nullable(schema):
    return {"anyOf": [schema, {"type": "null"}]}


def _object(properties):
    return {"type": "object", "additionalProperties": False, "required": list(properties),
            "properties": properties}


_SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"
_SHA = _string(SHA256_PATTERN)
_UTC = {**_string(UTC_PATTERN), "format": "date-time"}
_REGIME = _string(REGIME_PATTERN)
_ACCOUNT_METRICS = ("gross_exposure_usdt", "net_exposure_usdt", "effective_leverage",
                    "initial_margin_usdt", "available_margin_usdt")
CANDIDATE_EVENT_V1_JSON_SCHEMA = {
    "$schema": _SCHEMA_DRAFT,
    **_object({
        "schema": {"const": CANDIDATE_SCHEMA}, "event_id": _SHA,
        "symbol": _string(r"[A-Z0-9]{2,20}USDT"), "tick_utc": _UTC,
        "event_type": {"enum": list(EVENT_TYPES)},
        "source_card_id": _SHA, "source_publication_sha256": _SHA,
        "source_lane": {"enum": ["PERSONAL_PUBLIC_MARKET_GENUINE", "SYNTHETIC_QA_ONLY"]},
        "evaluated_utc": _UTC, "strategy": _string(CODE_PATTERN), "episode_id": _nullable(_SHA),
        "market_status": {"enum": list(MARKET_STATUSES)}, "cooldown_key": _SHA,
        "previous_signal": _nullable({"anyOf": [_REGIME, {"enum": ["NONE", "LONG", "SHORT"]}]}),
        "market": _object({
            "source_published_utc": _UTC, "bar_cutoff_utc": _UTC,
            **{name: _nullable(_string(DECIMAL_PATTERN)) for name in ("bid_price", "ask_price", "mark_price")},
        }),
        "radar": _object({
            "context_sha256": _SHA, "source_sha256": _SHA, "context_status": {"enum": list(CONTEXT_STATUSES)},
            "regime": _nullable(_REGIME), "flow_end_utc": _nullable(_UTC),
            "liquidity_sweep": {"enum": [None, "NONE", "LONG", "SHORT"]},
        }),
    }),
}
ACCOUNT_CONTEXT_V1_JSON_SCHEMA = {
    "$schema": _SCHEMA_DRAFT,
    **_object({
        "schema": {"const": ACCOUNT_SCHEMA}, "status": {"enum": list(ACCOUNT_STATUSES)},
        "as_of_utc": _nullable(_UTC),
        **{name: _nullable(_string(DECIMAL_PATTERN)) for name in _ACCOUNT_METRICS},
    }),
    "if": {"properties": {"status": {"const": "UNAVAILABLE_LOCKED"}}},
    "then": {"properties": {name: {"type": "null"} for name in ("as_of_utc", *_ACCOUNT_METRICS)}},
    "else": {"properties": {"as_of_utc": _UTC, **{name: _string(DECIMAL_PATTERN) for name in _ACCOUNT_METRICS}}},
}
