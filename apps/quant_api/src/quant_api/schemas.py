"""Common envelope and strict financial wire representations."""

from decimal import Decimal
from typing import Any, Literal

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


class ExitPolicyInput(StrictModel):
    policy_kind: str = Field(pattern=r"^[A-Z][A-Z0-9_]{1,63}$")
    has_fixed_tp: bool = False
    hard_stop_required: bool = True
    max_hold_bars: int | None = Field(default=None, ge=1, le=100_000)
    summary: StrictStr | None = Field(default=None, max_length=240)


class Preview(StrictModel):
    intent_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    revision: int = Field(default=1, ge=1)
    symbol: str = Field(pattern=r"^[A-Z0-9]{2,20}USDT$")
    side: Literal["BUY", "SELL"]
    action: Literal["OPEN_POSITION", "ADD_POSITION"] = "OPEN_POSITION"
    order_type: Literal["MARKET", "LIMIT", "POST_ONLY_TTL"]
    quantity: StrictStr | None = None
    limit_price: StrictStr | None = None
    reference_price: StrictStr | None = None
    sl_price: StrictStr
    tp_targets: list[Target] = Field(default_factory=list, max_length=10)
    rules: Rules
    risk_pct: StrictStr | None = None
    leverage: StrictStr | None = None
    maintenance_margin_rate: StrictStr | None = None
    use_account: bool = False
    exit_policy: ExitPolicyInput | None = None
    strategy_id: str | None = Field(default=None, pattern=r"^(?:P|[A-Za-z][A-Za-z0-9_]{2,63})$")
    ttl_ms: int | None = Field(default=None, ge=1, le=86_400_000)
    fallback_to_taker: bool = False


class NotificationReceiptRequest(StrictModel):
    dedupe_key: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    revision: int = Field(ge=1)
    state: Literal["DEVICE_RECEIPT", "HUMAN_ACTION"]
    evidence_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")


class AIRunRequest(StrictModel):
    prompt: StrictStr = Field(min_length=1, max_length=2000)
    episode_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    symbol: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,20}USDT$")
    stream: bool = True


class PersonalMemoryRequest(StrictModel):
    memory_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    category: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,23}$")
    lesson: StrictStr = Field(min_length=1, max_length=600)
    symbol: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,20}USDT$")
    tags: list[StrictStr] = Field(default_factory=list, max_length=12)
    error_pattern: StrictStr = Field(default="", max_length=300)
    linked_episode_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    linked_journal_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    origin: Literal["OWNER_APPROVED", "REVIEW_CORRECTED"] = "OWNER_APPROVED"
    expires_ms: int | None = Field(default=None, ge=1)
    owner_approved: bool = True


CommandType = Literal[
    "STRATEGY_SET_MODE",
    "STRATEGY_SET_ALLOCATIONS",
    "CONFIRM",
    "TWEAK",
    "CANCEL",
    "SNOOZE",
    "FLATTEN_REDUCE_ONLY",
    "ARM_KILL_SWITCH",
    "DISARM_KILL_SWITCH",
    "TRIGGER_RECONCILE",
]

HIGH_IMPACT_COMMANDS: frozenset[str] = frozenset(
    {
        "STRATEGY_SET_ALLOCATIONS",
        "CONFIRM",
        "FLATTEN_REDUCE_ONLY",
        "ARM_KILL_SWITCH",
        "DISARM_KILL_SWITCH",
    }
)


class CommandRequest(StrictModel):
    """Versioned idempotent command request for POST /v1/commands."""

    command_version: Literal["INFRA20_CMD_V1"] = "INFRA20_CMD_V1"
    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    command_type: CommandType
    target_mode: Literal["INACTIVE", "SHADOW", "ACTIVE", "PAUSE_NEW_ENTRIES", "FLATTEN_AND_PAUSE"] | None = None
    allocations: dict[StrictStr, StrictStr] | None = None
    expected_version: int | None = Field(default=None, ge=0)
    confirm: bool = False
    reason: StrictStr = Field(default="", max_length=240)
    intent_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    episode_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    revision: int = Field(default=1, ge=1)
    plan_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    client_order_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:/-]{1,36}$")
    symbol: str | None = Field(default=None, pattern=r"^[A-Z0-9]{2,20}USDT$")
    side: Literal["BUY", "SELL"] | None = None
    order_type: Literal["MARKET", "LIMIT", "POST_ONLY_TTL"] = "POST_ONLY_TTL"
    quantity: StrictStr | None = None
    entry_price: StrictStr | None = None
    stop_price: StrictStr | None = None
    current_price: StrictStr | None = None
    leverage: StrictStr = "3"
    margin_mode: Literal["ISOLATED", "CROSS"] = "ISOLATED"
    strategy_id: str | None = Field(default=None, pattern=r"^(?:P|[A-Za-z][A-Za-z0-9_]{2,63})$")
    observation_mode: Literal["ELIGIBLE", "SHADOW_OBSERVATION"] = "ELIGIBLE"
    governance_ceiling: Literal["ELIGIBLE", "SHADOW_ONLY"] = "ELIGIBLE"
    requested_risk_fraction: StrictStr = "0.005"
    ttl_ms: int | None = Field(default=30_000, ge=1, le=86_400_000)
    fallback_to_taker: bool = False
    snooze_until_ms: int | None = Field(default=None, ge=1)
    simulate_fill: bool = True
    shadow_fill_price: StrictStr | None = None
    extra: dict[str, Any] = Field(default_factory=dict)
