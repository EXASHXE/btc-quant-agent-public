"""Common envelope and strict financial wire representations."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr

from quant_core.trade_planner import format_decimal


def wire(value):
    if isinstance(value, Decimal):
        return format_decimal(value)
    if isinstance(value, float):
        raise TypeError("FLOAT_ON_FINANCIAL_WIRE")
    if isinstance(value, dict):
        return {k: wire(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [wire(v) for v in value]
    return value


def amount(value):
    if value is None:
        return None
    d = Decimal(str(value))
    if not d.is_finite() or isinstance(value, (float, bool)):
        raise ValueError("INVALID_AMOUNT")
    return format_decimal(d)


def envelope(source, as_of_ms=None, *, now_ms=None, ttl_ms=None, status=None, **data):
    if status is None:
        status = (
            "UNAVAILABLE"
            if as_of_ms is None or (now_ms is not None and as_of_ms > now_ms)
            else "STALE"
            if ttl_ms is not None and now_ms - as_of_ms > ttl_ms
            else "AVAILABLE"
        )
    return wire(
        dict(
            schema_version="INFRA20_V1",
            as_of_ms=as_of_ms,
            freshness_status=status,
            provenance={"stores": source},
            **data,
        )
    )


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Rules(StrictModel):
    tick_size: StrictStr
    step_size: StrictStr
    min_qty: StrictStr
    max_qty: StrictStr
    min_notional: StrictStr = "5"
    min_price: StrictStr = "0"
    max_price: StrictStr = "0"
    taker_fee_rate: StrictStr = "0.0005"
    maker_fee_rate: StrictStr = "0.0002"


class Target(StrictModel):
    price: StrictStr
    fraction: StrictStr


class Preview(StrictModel):
    intent_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    revision: int = Field(default=1, ge=1)
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,20}USDT$")
    side: Literal["BUY", "SELL"]
    action: Literal["OPEN_POSITION", "ADD_POSITION"] = "OPEN_POSITION"
    order_type: Literal["MARKET", "LIMIT"]
    quantity: StrictStr | None = None
    limit_price: StrictStr | None = None
    reference_price: StrictStr | None = None
    sl_price: StrictStr
    tp_targets: list[Target] = Field(max_length=10)
    rules: Rules
    risk_pct: StrictStr | None = None
    leverage: StrictStr | None = None
    maintenance_margin_rate: StrictStr | None = None
    use_account: bool = False
