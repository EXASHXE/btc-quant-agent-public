"""Pure-stdlib contracts for V2.1 Offline Dual-Sink Execution & Shadow Telemetry Lab (Spec 3.1).

Hard boundaries:
  - 100% pure Python stdlib (zero third-party imports, zero network/HTTP/signing/exchange code).
  - ``TRADE_MODE=DISABLED`` fail-closed default: ``LiveExecutionSinkContract`` is abstract and
    non-instantiable, raising ``ExecutionDisabledError`` (a ``RuntimeError`` subclass) whenever
    ``TRADE_MODE != ENABLED`` or live submission is attempted.
  - Strict data-domain segregation: ``DEV_REPLAY`` enforces ``available_ms < 1777593600000``;
    ``FORWARD_EXECUTION`` is an interface placeholder that rejects historical DEV/Holdout backfill;
    ``SEALED_HOLDOUT`` has no reader and no index, failing closed unconditionally.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from enum import Enum
from functools import wraps
from typing import Any, Self, TypeVar

# ---------------------------------------------------------------------------
# Exact Decimal & Canonical Constants
# ---------------------------------------------------------------------------

EXEC_DECIMAL_CONTEXT = Context(prec=40, rounding=ROUND_HALF_EVEN)
ZERO = Decimal("0")
ONE = Decimal("1")
BPS_SCALE = Decimal("10000")

DEV_START_MS: int = 1_638_316_800_000  # 2021-12-01T00:00:00Z
DEV_CUTOFF_MS: int = 1_777_593_600_000  # 2026-05-01T00:00:00Z (Sealed Holdout boundary)
NS_PER_MS: int = 1_000_000

MARKOUT_HORIZONS_MS: tuple[int, ...] = (60_000, 300_000, 900_000, 3_600_000)
MARKOUT_MAX_TICK_STALENESS_MS: int = 1_000

CLIENT_ORDER_ID_LENGTH: int = 30
_DECIMAL_STR_RE = re.compile(r"^[+-]?[0-9]{1,40}(?:\.[0-9]{1,40})?$")

F = TypeVar("F", bound=Callable[..., Any])


def exact_decimal(fn: F) -> F:
    """Execute ``fn`` inside the canonical 40-digit Decimal context."""

    @wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with localcontext(EXEC_DECIMAL_CONTEXT):
            return fn(*args, **kwargs)

    return wrapped  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Fail-Closed Exception Hierarchy
# ---------------------------------------------------------------------------


class ExecLabError(ValueError):
    """Base error for invalid offline execution lab inputs or contracts."""


class ExecutionDisabledError(RuntimeError):
    """Fail-closed guard raised whenever LIVE execution is attempted while disabled."""


class DomainAccessError(PermissionError):
    """Fail-closed guard raised on Sealed Holdout or illegal cross-domain data access."""


class StateMachineViolationError(ExecLabError):
    """Raised on illegal account/order transition or EXEC-01..EXEC-10 invariant breach."""


class LedgerConservationError(ExecLabError):
    """Raised when cash/position/fee/NAV accounting conservation is violated."""


class FilterResolutionError(ExecLabError):
    """Raised when exchange filter fixtures are missing, malformed, or incompatible."""


# ---------------------------------------------------------------------------
# Exact Decimal & Canonical Serialization Helpers
# ---------------------------------------------------------------------------


def parse_decimal(value: Decimal | int | str, *, name: str = "value") -> Decimal:
    """Parse an exact finite Decimal from ``Decimal``, ``int``, or decimal string.

    Floats and booleans are rejected to prevent silent binary floating-point drift.
    """
    if isinstance(value, bool):
        raise ExecLabError(f"{name} cannot be bool")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ExecLabError(f"{name} cannot be empty string")
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise ExecLabError(f"Invalid Decimal string for {name}: {value!r}") from exc
    else:
        raise ExecLabError(f"Expected exact Decimal/int/str for {name}, got {type(value).__name__}")
    if not result.is_finite():
        raise ExecLabError(f"Non-finite Decimal for {name}: {value!r}")
    return result


def decimal_to_str(value: Decimal) -> str:
    """Serialize a finite Decimal deterministically without scientific notation."""
    d = parse_decimal(value, name="decimal")
    if d == ZERO:
        return "0"
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def canonical_jsonable(value: Any) -> Any:
    """Convert dataclasses, Enums, Decimals, and containers into JSON-safe exact forms."""
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: canonical_jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k in sorted(value.keys(), key=str):
            if not isinstance(k, str):
                raise ExecLabError(f"JSON mapping key must be str, got {type(k).__name__}")
            out[k] = canonical_jsonable(value[k])
        return out
    if isinstance(value, (list, tuple)):
        return [canonical_jsonable(item) for item in value]
    if isinstance(value, Decimal):
        return decimal_to_str(value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    raise ExecLabError(f"Unsupported canonical JSON value type: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Encode ``value`` into compact, deterministic, sorted-key UTF-8 JSON."""
    return json.dumps(
        canonical_jsonable(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def sha256_canonical(value: Any) -> str:
    """Compute SHA-256 hex digest over ``canonical_json(value)``."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def validate_utc_ms(ts_ms: int, *, name: str = "timestamp_ms") -> int:
    """Validate non-negative integer UTC epoch milliseconds."""
    if type(ts_ms) is not int or ts_ms < 0 or ts_ms >= 2**63:
        raise ExecLabError(f"Invalid UTC ms for {name}: {ts_ms!r}")
    return ts_ms


def validate_utc_ns(ts_ns: int, *, name: str = "timestamp_ns") -> int:
    """Validate non-negative integer UTC epoch nanoseconds."""
    if type(ts_ns) is not int or ts_ns < 0:
        raise ExecLabError(f"Invalid UTC ns for {name}: {ts_ns!r}")
    return ts_ns


# ---------------------------------------------------------------------------
# Canonical Enums (Spec 3.1, 3.4, 3.5)
# ---------------------------------------------------------------------------


class TradeMode(str, Enum):
    DISABLED = "DISABLED"
    ENABLED = "ENABLED"


class ExecutionSinkKind(str, Enum):
    OFFLINE_REPLAY = "OFFLINE_REPLAY"
    SYNTHETIC_LIVE = "SYNTHETIC_LIVE"
    SHADOW_SIM = "SHADOW_SIM"
    LIVE = "LIVE"


OFFLINE_INSTANTIABLE_SINKS: frozenset[ExecutionSinkKind] = frozenset(
    {
        ExecutionSinkKind.OFFLINE_REPLAY,
        ExecutionSinkKind.SYNTHETIC_LIVE,
        ExecutionSinkKind.SHADOW_SIM,
    }
)


class DataDomain(str, Enum):
    DEV_REPLAY = "DEV_REPLAY"
    SYNTHETIC_EXECUTION = "SYNTHETIC_EXECUTION"
    FORWARD_EXECUTION = "FORWARD_EXECUTION"
    SEALED_HOLDOUT = "SEALED_HOLDOUT"


class IntentKind(str, Enum):
    ENTRY = "ENTRY"
    EXIT = "EXIT"
    PROTECTIVE_STOP = "PROTECTIVE_STOP"
    EMERGENCY_REDUCE = "EMERGENCY_REDUCE"
    FLATTEN = "FLATTEN"


REDUCE_ONLY_INTENT_KINDS: frozenset[IntentKind] = frozenset(
    {
        IntentKind.EXIT,
        IntentKind.PROTECTIVE_STOP,
        IntentKind.EMERGENCY_REDUCE,
        IntentKind.FLATTEN,
    }
)


class OrderType(str, Enum):
    LIMIT_POST_ONLY = "LIMIT_POST_ONLY"
    LIMIT = "LIMIT"
    MARKET = "MARKET"
    STOP_MARKET = "STOP_MARKET"
    STOP_LIMIT = "STOP_LIMIT"


class TimeInForce(str, Enum):
    GTX = "GTX"
    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"


class TermBasis(str, Enum):
    VERIFIED_EXCHANGE_SPEC = "VERIFIED_EXCHANGE_SPEC"
    PROXY_ASSUMPTION = "PROXY_ASSUMPTION"
    SENSITIVITY_FIXTURE = "SENSITIVITY_FIXTURE"


class AdmissionStatus(str, Enum):
    ADMITTED = "ADMITTED"
    REJECTED = "REJECTED"


class RejectCode(str, Enum):
    # Spec 3.5 exact ordered filter & sizing reject chain
    FILTER_UNAVAILABLE = "FILTER_UNAVAILABLE"
    INVALID_STOP = "INVALID_STOP"
    BELOW_MIN_QTY = "BELOW_MIN_QTY"
    BELOW_MIN_NOTIONAL = "BELOW_MIN_NOTIONAL"
    RISK_BREACH = "RISK_BREACH"
    LEVERAGE_BREACH = "LEVERAGE_BREACH"
    MARGIN_REJECT = "MARGIN_REJECT"
    LOT_DISTORTION_REJECT = "LOT_DISTORTION_REJECT"
    # Spec 3.4 state-machine & safety blocks
    STATE_BLOCKED = "STATE_BLOCKED"
    PROTECTION_UNCONFIRMED = "PROTECTION_UNCONFIRMED"
    REDUCE_ONLY_VIOLATION = "REDUCE_ONLY_VIOLATION"
    EXECUTION_DISABLED = "EXECUTION_DISABLED"


class AccountState(str, Enum):
    DISABLED = "DISABLED"
    BOOTSTRAP = "BOOTSTRAP"
    RECONCILING = "RECONCILING"
    READY = "READY"
    ACTIVE = "ACTIVE"
    DEGRADED = "DEGRADED"
    REDUCE_ONLY = "REDUCE_ONLY"
    HALTED = "HALTED"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class OrderState(str, Enum):
    CREATED = "CREATED"
    VALIDATED = "VALIDATED"
    RESERVED = "RESERVED"
    SUBMIT_UNKNOWN = "SUBMIT_UNKNOWN"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIAL = "PARTIAL"
    FILLED = "FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


TERMINAL_ORDER_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.FILLED,
        OrderState.CANCELED,
        OrderState.REJECTED,
        OrderState.EXPIRED,
    }
)

ACTIVE_RESERVATION_ORDER_STATES: frozenset[OrderState] = frozenset(
    {
        OrderState.RESERVED,
        OrderState.SUBMIT_UNKNOWN,
        OrderState.ACKNOWLEDGED,
        OrderState.PARTIAL,
        OrderState.CANCEL_PENDING,
    }
)


class LiquidityRole(str, Enum):
    MAKER = "MAKER"
    TAKER = "TAKER"
    UNKNOWN = "UNKNOWN"


class ReconciliationSeverity(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"
    FATAL = "FATAL"


class ReconciliationAction(str, Enum):
    NONE = "NONE"
    ENTER_REDUCE_ONLY = "ENTER_REDUCE_ONLY"
    ENTER_RECOVERY_REQUIRED = "ENTER_RECOVERY_REQUIRED"
    HALT = "HALT"
    RESUME_READY = "RESUME_READY"


class RiskLockKind(str, Enum):
    """Persisted risk restriction locks decoupled from account reconciliation status."""

    DAILY_LOSS_LIMIT = "DAILY_LOSS_LIMIT"
    SUSTAINED_MTM_CAP_BREACH = "SUSTAINED_MTM_CAP_BREACH"
    MANUAL_REDUCE_ONLY = "MANUAL_REDUCE_ONLY"


# ---------------------------------------------------------------------------
# TRADE_MODE & DataDomain Fail-Closed Guards (Spec 3.1, EXEC-10)
# ---------------------------------------------------------------------------


def resolve_trade_mode(trade_mode: TradeMode | str | None = None) -> TradeMode:
    """Resolve ``TRADE_MODE`` fail-closed (anything other than exact ``ENABLED`` -> ``DISABLED``)."""
    raw = os.environ.get("TRADE_MODE", "DISABLED") if trade_mode is None else trade_mode
    if isinstance(raw, TradeMode):
        return raw
    if isinstance(raw, str) and raw.strip().upper() == TradeMode.ENABLED.value:
        return TradeMode.ENABLED
    return TradeMode.DISABLED


def require_trade_mode_enabled(trade_mode: TradeMode | str | None = None) -> None:
    """Fail closed with ``ExecutionDisabledError`` whenever ``TRADE_MODE != ENABLED``."""
    resolved = resolve_trade_mode(trade_mode)
    if resolved != TradeMode.ENABLED:
        raise ExecutionDisabledError(
            f"EXEC-10: Live execution refused (TRADE_MODE={resolved.value}; must be ENABLED)"
        )


def validate_data_domain(
    domain: DataDomain | str,
    *,
    available_ms: int | None = None,
    is_historical_backfill: bool = False,
    forward_floor_ms: int | None = None,
) -> DataDomain:
    """Enforce strict Spec 3.1 data-domain segregation and Sealed Holdout isolation."""
    resolved = domain if isinstance(domain, DataDomain) else DataDomain(domain)
    if resolved == DataDomain.SEALED_HOLDOUT:
        raise DomainAccessError(
            "SEALED_HOLDOUT has no reader and no index; access is denied unconditionally"
        )
    if resolved == DataDomain.DEV_REPLAY:
        if available_ms is None:
            raise DomainAccessError("DEV_REPLAY requires explicit available_ms < 1777593600000")
        validate_utc_ms(available_ms, name="available_ms")
        if available_ms >= DEV_CUTOFF_MS:
            raise DomainAccessError(
                f"DEV_REPLAY timestamp {available_ms} reaches or exceeds Holdout cutoff "
                f"{DEV_CUTOFF_MS} (2026-05-01T00:00:00Z)"
            )
        if available_ms < DEV_START_MS:
            raise DomainAccessError(
                f"DEV_REPLAY timestamp {available_ms} precedes DEV_START_MS ({DEV_START_MS})"
            )
        return resolved
    if resolved == DataDomain.FORWARD_EXECUTION:
        if is_historical_backfill:
            raise DomainAccessError(
                "FORWARD_EXECUTION rejects any historical DEV or Sealed Holdout backfill"
            )
        if available_ms is not None:
            validate_utc_ms(available_ms, name="available_ms")
            floor_ms = (
                DEV_CUTOFF_MS if forward_floor_ms is None else max(DEV_CUTOFF_MS, forward_floor_ms)
            )
            if available_ms < floor_ms:
                raise DomainAccessError(
                    f"FORWARD_EXECUTION rejects historical timestamp {available_ms} < {floor_ms}"
                )
        return resolved
    if resolved == DataDomain.SYNTHETIC_EXECUTION:
        if available_ms is not None:
            validate_utc_ms(available_ms, name="available_ms")
        return resolved
    raise DomainAccessError(f"Unknown DataDomain: {domain!r}")


# ---------------------------------------------------------------------------
# Deterministic Identity Builders (EXEC-01 & Spec 3.1)
# ---------------------------------------------------------------------------


def make_client_order_id(
    strategy_hash: str,
    signal_id: str,
    sink: ExecutionSinkKind | str,
    intent_kind: IntentKind | str,
    child_seq: int,
) -> str:
    """EXEC-01: Deterministic ``SHA256(strategy_hash, signal_id, sink, intent_kind, child_seq)[:30]``."""
    if not strategy_hash or not signal_id:
        raise ExecLabError("strategy_hash and signal_id must be non-empty")
    if type(child_seq) is not int or child_seq < 0:
        raise ExecLabError(f"child_seq must be non-negative int, got {child_seq!r}")
    sink_val = sink.value if isinstance(sink, ExecutionSinkKind) else str(sink)
    kind_val = intent_kind.value if isinstance(intent_kind, IntentKind) else str(intent_kind)
    payload = f"{strategy_hash}|{signal_id}|{sink_val}|{kind_val}|{child_seq}".encode()
    return hashlib.sha256(payload).hexdigest()[:CLIENT_ORDER_ID_LENGTH]


def make_pair_id(strategy_hash: str, signal_id: str, origin_ms: int, symbol: str) -> str:
    """Deterministic paired identifier shared by SyntheticLive and Shadow plans."""
    validate_utc_ms(origin_ms, name="origin_ms")
    if not strategy_hash or not signal_id or not symbol:
        raise ExecLabError("strategy_hash, signal_id, and symbol must be non-empty")
    payload = f"pair|{strategy_hash}|{signal_id}|{origin_ms}|{symbol}".encode()
    return f"pair_{hashlib.sha256(payload).hexdigest()[:24]}"


def make_intent_id(
    pair_id: str,
    sink: ExecutionSinkKind | str,
    intent_kind: IntentKind | str,
    seq: int = 0,
) -> str:
    """Deterministic per-sink intent identifier linked to ``pair_id``."""
    if not pair_id:
        raise ExecLabError("pair_id must be non-empty")
    if type(seq) is not int or seq < 0:
        raise ExecLabError(f"seq must be non-negative int, got {seq!r}")
    sink_val = sink.value if isinstance(sink, ExecutionSinkKind) else str(sink)
    kind_val = intent_kind.value if isinstance(intent_kind, IntentKind) else str(intent_kind)
    payload = f"intent|{pair_id}|{sink_val}|{kind_val}|{seq}".encode()
    return f"int_{hashlib.sha256(payload).hexdigest()[:24]}"


# ---------------------------------------------------------------------------
# SignalIntent & Atomic Dual-Sink Pairing (Spec 3.1)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SignalIntent:
    """Single strategy signal atomically paired into SyntheticLive and Shadow execution plans."""

    strategy_hash: str
    signal_id: str
    symbol: str
    side: int
    origin_ms: int
    decision_reference_px: Decimal
    requested_risk_usdt: Decimal
    target_qty: Decimal
    stop_px: Decimal
    exit_policy_id: str
    sizing_policy_hash: str
    feature_asof_ms: int | None = None
    decision_ns: int | None = None
    intent_kind: IntentKind = IntentKind.ENTRY
    order_type: OrderType = OrderType.LIMIT_POST_ONLY
    tif: TimeInForce = TimeInForce.GTX
    reduce_only: bool = False
    data_domain: DataDomain = DataDomain.SYNTHETIC_EXECUTION
    parent_intent_id: str | None = None
    decision_bid: Decimal | None = None
    decision_ask: Decimal | None = None
    decision_mid: Decimal | None = None
    decision_mark: Decimal | None = None
    sleeve: str = "A"
    ttl_ms: int | None = 30_000

    def __post_init__(self) -> None:
        if not self.strategy_hash or not self.signal_id or not self.symbol:
            raise ExecLabError("strategy_hash, signal_id, and symbol must be non-empty")
        if self.side not in (-1, 1):
            raise ExecLabError(f"side must be +1 or -1, got {self.side!r}")
        validate_utc_ms(self.origin_ms, name="origin_ms")
        asof = self.origin_ms if self.feature_asof_ms is None else self.feature_asof_ms
        validate_utc_ms(asof, name="feature_asof_ms")
        if asof > self.origin_ms:
            raise ExecLabError(
                f"Causal violation: feature_asof_ms ({asof}) > origin_ms ({self.origin_ms})"
            )
        object.__setattr__(self, "feature_asof_ms", asof)
        dec_ns = self.origin_ms * NS_PER_MS if self.decision_ns is None else self.decision_ns
        validate_utc_ns(dec_ns, name="decision_ns")
        object.__setattr__(self, "decision_ns", dec_ns)

        ref_px = parse_decimal(self.decision_reference_px, name="decision_reference_px")
        req_risk = parse_decimal(self.requested_risk_usdt, name="requested_risk_usdt")
        tgt_qty = parse_decimal(self.target_qty, name="target_qty")
        stop = parse_decimal(self.stop_px, name="stop_px")
        if ref_px <= ZERO:
            raise ExecLabError("decision_reference_px must be strictly positive")
        if req_risk < ZERO:
            raise ExecLabError("requested_risk_usdt must be non-negative")
        if tgt_qty < ZERO:
            raise ExecLabError("target_qty must be non-negative")
        object.__setattr__(self, "decision_reference_px", ref_px)
        object.__setattr__(self, "requested_risk_usdt", req_risk)
        object.__setattr__(self, "target_qty", tgt_qty)
        object.__setattr__(self, "stop_px", stop)

        for opt_name in ("decision_bid", "decision_ask", "decision_mid", "decision_mark"):
            opt_val = getattr(self, opt_name)
            if opt_val is not None:
                parsed = parse_decimal(opt_val, name=opt_name)
                if parsed <= ZERO:
                    raise ExecLabError(f"{opt_name} must be strictly positive when provided")
                object.__setattr__(self, opt_name, parsed)

        if self.sleeve not in ("A", "B"):
            raise ExecLabError(f"sleeve must be 'A' or 'B', got {self.sleeve!r}")
        if self.ttl_ms is not None and (type(self.ttl_ms) is not int or self.ttl_ms < 0):
            raise ExecLabError(f"ttl_ms must be non-negative int or None, got {self.ttl_ms!r}")
        if not self.exit_policy_id or not self.sizing_policy_hash:
            raise ExecLabError("exit_policy_id and sizing_policy_hash must be non-empty")

        validate_data_domain(self.data_domain, available_ms=asof)


@dataclass(frozen=True, slots=True)
class SinkExecutionPlan:
    """Immutable per-sink plan emitted atomically from one ``SignalIntent``."""

    pair_id: str
    signal_id: str
    intent_id: str
    sink: ExecutionSinkKind
    client_order_id: str
    child_seq: int
    signal: SignalIntent

    def __post_init__(self) -> None:
        if self.sink not in OFFLINE_INSTANTIABLE_SINKS:
            raise ExecutionDisabledError(
                f"EXEC-10: SinkExecutionPlan cannot target non-offline sink {self.sink.value}"
            )


@dataclass(frozen=True, slots=True)
class PairedIntentBundle:
    """Atomic paired execution bundle for ``SYNTHETIC_LIVE`` and ``SHADOW_SIM`` (Spec 3.1)."""

    pair_id: str
    signal_id: str
    signal: SignalIntent
    synthetic_live_plan: SinkExecutionPlan
    shadow_plan: SinkExecutionPlan

    def __post_init__(self) -> None:
        if self.synthetic_live_plan.sink != ExecutionSinkKind.SYNTHETIC_LIVE:
            raise ExecLabError("synthetic_live_plan must target SYNTHETIC_LIVE")
        if self.shadow_plan.sink != ExecutionSinkKind.SHADOW_SIM:
            raise ExecLabError("shadow_plan must target SHADOW_SIM")
        if (
            self.synthetic_live_plan.pair_id != self.pair_id
            or self.shadow_plan.pair_id != self.pair_id
        ):
            raise ExecLabError("Paired plans must share identical pair_id")
        if (
            self.synthetic_live_plan.signal_id != self.signal_id
            or self.shadow_plan.signal_id != self.signal_id
        ):
            raise ExecLabError("Paired plans must share identical signal_id")
        if self.synthetic_live_plan.intent_id == self.shadow_plan.intent_id:
            raise ExecLabError("EXEC-09: Live and Shadow plans must have distinct intent_ids")
        if self.synthetic_live_plan.client_order_id == self.shadow_plan.client_order_id:
            raise ExecLabError("EXEC-09: Live and Shadow plans must have distinct client_order_ids")


def emit_paired_intent_bundle(signal: SignalIntent, *, child_seq: int = 0) -> PairedIntentBundle:
    """Atomically emit paired ``SYNTHETIC_LIVE`` and ``SHADOW_SIM`` plans from one ``SignalIntent``."""
    pair_id = make_pair_id(signal.strategy_hash, signal.signal_id, signal.origin_ms, signal.symbol)
    live_plan = SinkExecutionPlan(
        pair_id=pair_id,
        signal_id=signal.signal_id,
        intent_id=make_intent_id(
            pair_id, ExecutionSinkKind.SYNTHETIC_LIVE, signal.intent_kind, child_seq
        ),
        sink=ExecutionSinkKind.SYNTHETIC_LIVE,
        client_order_id=make_client_order_id(
            signal.strategy_hash,
            signal.signal_id,
            ExecutionSinkKind.SYNTHETIC_LIVE,
            signal.intent_kind,
            child_seq,
        ),
        child_seq=child_seq,
        signal=signal,
    )
    shadow_plan = SinkExecutionPlan(
        pair_id=pair_id,
        signal_id=signal.signal_id,
        intent_id=make_intent_id(
            pair_id, ExecutionSinkKind.SHADOW_SIM, signal.intent_kind, child_seq
        ),
        sink=ExecutionSinkKind.SHADOW_SIM,
        client_order_id=make_client_order_id(
            signal.strategy_hash,
            signal.signal_id,
            ExecutionSinkKind.SHADOW_SIM,
            signal.intent_kind,
            child_seq,
        ),
        child_seq=child_seq,
        signal=signal,
    )
    return PairedIntentBundle(
        pair_id=pair_id,
        signal_id=signal.signal_id,
        signal=signal,
        synthetic_live_plan=live_plan,
        shadow_plan=shadow_plan,
    )


# ---------------------------------------------------------------------------
# Abstract Execution Sink & Non-Instantiable LIVE Contract (EXEC-10)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SinkOrderRequest:
    """Normalized order submission payload passed from state machine to an execution sink."""

    intent_id: str
    pair_id: str
    client_order_id: str
    symbol: str
    side: int
    intent_kind: IntentKind
    order_type: OrderType
    tif: TimeInForce
    qty: Decimal
    price: Decimal | None
    stop_price: Decimal | None
    reduce_only: bool
    post_only: bool
    submit_ns: int
    ttl_ms: int | None = None
    replaces_order_id: str | None = None


@dataclass(frozen=True, slots=True)
class ObservedOrderSnapshot:
    """Observed order record returned by an offline/synthetic sink query during reconciliation."""

    client_order_id: str
    symbol: str
    side: int
    order_state: OrderState
    original_qty: Decimal
    cumulative_filled_qty: Decimal
    remaining_qty: Decimal
    order_px: Decimal | None
    reduce_only: bool
    intent_kind: IntentKind
    exchange_event_ns: int
    order_type: OrderType | None = None
    stop_px: Decimal | None = None

    def __post_init__(self) -> None:
        if not self.client_order_id or not self.symbol:
            raise ExecLabError("ObservedOrderSnapshot client_order_id and symbol must be non-empty")
        if self.side not in (-1, 1):
            raise ExecLabError(f"ObservedOrderSnapshot side must be +/-1, got {self.side!r}")
        validate_utc_ns(self.exchange_event_ns, name="exchange_event_ns")
        for attr in ("original_qty", "cumulative_filled_qty", "remaining_qty"):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))
        if self.order_px is not None:
            object.__setattr__(self, "order_px", parse_decimal(self.order_px, name="order_px"))
        if self.stop_px is not None:
            object.__setattr__(self, "stop_px", parse_decimal(self.stop_px, name="stop_px"))


@dataclass(frozen=True, slots=True)
class ObservedFillRecord:
    """Observed fill record returned by an offline/synthetic sink."""

    fill_id: str
    client_order_id: str
    symbol: str
    side: int
    fill_ns: int
    fill_px: Decimal
    fill_qty: Decimal
    aggressor_side: int
    liquidity_role: LiquidityRole
    fee_amount: Decimal
    fee_asset: str
    fee_usdt: Decimal
    arrival_mid: Decimal
    pre_fill_mid: Decimal | None = None
    bid_px: Decimal | None = None
    ask_px: Decimal | None = None
    bid_depth: Decimal | None = None
    ask_depth: Decimal | None = None
    reference_px: Decimal | None = None
    shadow_fill_px: Decimal | None = None
    exchange_event_ns: int | None = None
    receive_ns: int | None = None

    def __post_init__(self) -> None:
        validate_utc_ns(self.fill_ns, name="fill_ns")
        if self.exchange_event_ns is not None:
            validate_utc_ns(self.exchange_event_ns, name="exchange_event_ns")
        if self.receive_ns is not None:
            validate_utc_ns(self.receive_ns, name="receive_ns")


@dataclass(frozen=True, slots=True)
class ObservedFundingRecord:
    """Observed funding settlement returned by an offline/synthetic sink."""

    settlement_id: str
    symbol: str
    settlement_ns: int
    signed_position_qty: Decimal
    funding_rate: Decimal
    mark_px: Decimal
    mark_available_ns: int
    observed_funding: Decimal


@dataclass(frozen=True, slots=True)
class ObservedAccountSnapshot:
    """Point-in-time simulated account state returned during EXEC-08 recovery/reconciliation."""

    checkpoint_ns: int
    connection_epoch: int
    cash: Decimal
    total_fees_usdt: Decimal
    positions: Mapping[str, Decimal]
    open_orders: tuple[ObservedOrderSnapshot, ...]
    fills: tuple[ObservedFillRecord, ...] = ()
    funding_settlements: tuple[ObservedFundingRecord, ...] = ()
    terminal_orders: tuple[ObservedOrderSnapshot, ...] = ()
    extra_metadata: Mapping[str, Any] = field(default_factory=dict)


class ExecutionSink(ABC):
    """Abstract execution sink interface shared by offline replay, synthetic live, and shadow."""

    sink_kind: ExecutionSinkKind

    @abstractmethod
    def submit_order(self, request: SinkOrderRequest) -> Mapping[str, Any]:
        """Submit an order request and return deterministic sink acknowledgement details."""

    @abstractmethod
    def cancel_order(self, client_order_id: str, *, cancel_ns: int) -> Mapping[str, Any]:
        """Request cancellation of a working order."""

    @abstractmethod
    def query_account_snapshot(self, *, checkpoint_ns: int) -> ObservedAccountSnapshot:
        """Query the sink's authoritative account state for reconciliation."""


class LiveExecutionSinkContract(ExecutionSink, ABC):
    """Non-instantiable LIVE sink interface contract (Spec 3.1 / EXEC-10).

    Contains ZERO HTTP, signing, credential, or exchange client code.
    Fails closed with ``ExecutionDisabledError`` (``RuntimeError``) whenever
    ``TRADE_MODE != ENABLED``, and remains abstract/non-instantiable even if overridden.
    """

    sink_kind: ExecutionSinkKind = ExecutionSinkKind.LIVE

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        require_trade_mode_enabled(kwargs.get("trade_mode"))
        raise ExecutionDisabledError(
            "EXEC-10: LiveExecutionSinkContract is an abstract offline contract only; "
            "live order transport is intentionally unimplemented in V21-EXEC-LAB"
        )

    @abstractmethod
    def _live_transport_contract_only(self) -> None:
        """Abstract sentinel ensuring this contract cannot be instantiated directly."""

    def submit_order(self, request: SinkOrderRequest) -> Mapping[str, Any]:
        require_trade_mode_enabled()
        raise ExecutionDisabledError("EXEC-10: LIVE submit_order is unreachable offline")

    def cancel_order(self, client_order_id: str, *, cancel_ns: int) -> Mapping[str, Any]:
        require_trade_mode_enabled()
        raise ExecutionDisabledError("EXEC-10: LIVE cancel_order is unreachable offline")

    def query_account_snapshot(self, *, checkpoint_ns: int) -> ObservedAccountSnapshot:
        require_trade_mode_enabled()
        raise ExecutionDisabledError("EXEC-10: LIVE query_account_snapshot is unreachable offline")
