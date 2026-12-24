"""Offline safety state machine, EXEC-01..EXEC-10 invariants, recovery & kill switches (Spec 3.4).

100% pure Python stdlib (zero third-party imports, zero network/exchange transport code).
Implements:
  - Account state machine: ``DISABLED -> BOOTSTRAP -> RECONCILING -> READY -> ACTIVE``
    plus transitions to ``DEGRADED``, ``REDUCE_ONLY``, ``HALTED``, ``RECOVERY_REQUIRED``.
  - Order state machine: ``CREATED -> VALIDATED -> RESERVED -> SUBMIT_UNKNOWN ->
    ACKNOWLEDGED -> {PARTIAL, FILLED, CANCEL_PENDING, CANCELED, REJECTED, EXPIRED}``.
  - All 10 invariants (``EXEC-01`` .. ``EXEC-10``).
  - Exact 7-step Astra restart recovery sequence (``EXEC-08``) with JSONL ledger replay.
  - All 6 offline kill switches + non-auto-clearing UTC midnight rollover halt protection.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from .contracts import (
    ACTIVE_RESERVATION_ORDER_STATES,
    NS_PER_MS,
    ONE,
    REDUCE_ONLY_INTENT_KINDS,
    TERMINAL_ORDER_STATES,
    ZERO,
    AccountState,
    AdmissionStatus,
    ExecLabError,
    ExecutionDisabledError,
    ExecutionSinkKind,
    IntentKind,
    ObservedAccountSnapshot,
    ObservedFillRecord,
    ObservedFundingRecord,
    ObservedOrderSnapshot,
    OrderState,
    OrderType,
    ReconciliationAction,
    ReconciliationSeverity,
    RejectCode,
    RiskLockKind,
    SignalIntent,
    SinkOrderRequest,
    StateMachineViolationError,
    TermBasis,
    TimeInForce,
    TradeMode,
    canonical_jsonable,
    decimal_to_str,
    exact_decimal,
    make_client_order_id,
    make_intent_id,
    make_pair_id,
    parse_decimal,
    require_trade_mode_enabled,
    sha256_canonical,
    validate_utc_ns,
)
from .filters import (
    DEFAULT_COMBINED_AB_GROSS_CAP,
    DEFAULT_INITIAL_MARGIN_RATE,
    DEFAULT_MAX_GROSS_LEVERAGE,
    DEFAULT_MAX_LOT_DISTORTION,
    DEFAULT_SLEEVE_A_GROSS_CAP,
    EffectiveFilterSpec,
    SizingConstraints,
    SizingEvaluation,
    evaluate_order_sizing,
)
from .ledger import (
    ExecutionEventLedger,
    FillEvent,
    FundingEvent,
    IntentEvent,
    LedgerAccountingSnapshot,
    OrderEvent,
    ReconciliationEvent,
    RiskStateEvent,
    compute_realized_slippage_bps,
)

# ---------------------------------------------------------------------------
# Explicit State Transition Tables (Spec 3.4)
# ---------------------------------------------------------------------------

ALLOWED_ACCOUNT_TRANSITIONS: dict[AccountState, frozenset[AccountState]] = {
    AccountState.DISABLED: frozenset({AccountState.BOOTSTRAP, AccountState.HALTED}),
    AccountState.BOOTSTRAP: frozenset(
        {
            AccountState.RECONCILING,
            AccountState.RECOVERY_REQUIRED,
            AccountState.HALTED,
            AccountState.DISABLED,
        }
    ),
    AccountState.RECONCILING: frozenset(
        {
            AccountState.READY,
            AccountState.DEGRADED,
            AccountState.REDUCE_ONLY,
            AccountState.RECOVERY_REQUIRED,
            AccountState.HALTED,
        }
    ),
    AccountState.READY: frozenset(
        {
            AccountState.ACTIVE,
            AccountState.DEGRADED,
            AccountState.REDUCE_ONLY,
            AccountState.RECOVERY_REQUIRED,
            AccountState.RECONCILING,
            AccountState.HALTED,
            AccountState.DISABLED,
        }
    ),
    AccountState.ACTIVE: frozenset(
        {
            AccountState.READY,
            AccountState.DEGRADED,
            AccountState.REDUCE_ONLY,
            AccountState.RECOVERY_REQUIRED,
            AccountState.RECONCILING,
            AccountState.HALTED,
        }
    ),
    AccountState.DEGRADED: frozenset(
        {
            AccountState.RECONCILING,
            AccountState.READY,
            AccountState.ACTIVE,
            AccountState.REDUCE_ONLY,
            AccountState.RECOVERY_REQUIRED,
            AccountState.HALTED,
        }
    ),
    AccountState.REDUCE_ONLY: frozenset(
        {
            AccountState.RECONCILING,
            AccountState.RECOVERY_REQUIRED,
            AccountState.HALTED,
            AccountState.READY,
        }
    ),
    AccountState.RECOVERY_REQUIRED: frozenset(
        {
            AccountState.RECONCILING,
            AccountState.REDUCE_ONLY,
            AccountState.HALTED,
        }
    ),
    AccountState.HALTED: frozenset({AccountState.DISABLED}),
}

ALLOWED_ORDER_TRANSITIONS: dict[OrderState, frozenset[OrderState]] = {
    OrderState.CREATED: frozenset({OrderState.VALIDATED, OrderState.REJECTED}),
    OrderState.VALIDATED: frozenset({OrderState.RESERVED, OrderState.REJECTED}),
    OrderState.RESERVED: frozenset(
        {OrderState.SUBMIT_UNKNOWN, OrderState.ACKNOWLEDGED, OrderState.REJECTED}
    ),
    OrderState.SUBMIT_UNKNOWN: frozenset(
        {
            OrderState.ACKNOWLEDGED,
            OrderState.PARTIAL,
            OrderState.FILLED,
            OrderState.CANCELED,
            OrderState.REJECTED,
            OrderState.EXPIRED,
        }
    ),
    OrderState.ACKNOWLEDGED: frozenset(
        {
            OrderState.PARTIAL,
            OrderState.FILLED,
            OrderState.CANCEL_PENDING,
            OrderState.CANCELED,
            OrderState.REJECTED,
            OrderState.EXPIRED,
        }
    ),
    OrderState.PARTIAL: frozenset(
        {
            OrderState.PARTIAL,
            OrderState.FILLED,
            OrderState.CANCEL_PENDING,
            OrderState.CANCELED,
            OrderState.EXPIRED,
        }
    ),
    OrderState.CANCEL_PENDING: frozenset(
        {
            OrderState.PARTIAL,
            OrderState.FILLED,
            OrderState.CANCELED,
            OrderState.EXPIRED,
        }
    ),
    OrderState.FILLED: frozenset(),
    OrderState.CANCELED: frozenset(),
    OrderState.REJECTED: frozenset(),
    OrderState.EXPIRED: frozenset(),
}

DAILY_LOSS_LIMIT_FRACTION = Decimal("0.035")  # Default UTC daily loss kill switch (configurable)
UTC_DAY_NS: int = 86_400_000_000_000


# ---------------------------------------------------------------------------
# Engine Configuration & Managed Order State
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SafetyEngineConfig:
    """Immutable configuration for one isolated ``ExecutionSafetyEngine`` (EXEC-09)."""

    run_id: str
    sink: ExecutionSinkKind
    initial_cash: Decimal
    strategy_hash: str
    config_hash: str
    daily_loss_limit_fraction: Decimal = DAILY_LOSS_LIMIT_FRACTION
    max_gross_leverage: Decimal = DEFAULT_MAX_GROSS_LEVERAGE
    sleeve_a_gross_cap_fraction: Decimal = DEFAULT_SLEEVE_A_GROSS_CAP
    combined_ab_gross_cap_fraction: Decimal = DEFAULT_COMBINED_AB_GROSS_CAP
    initial_margin_rate: Decimal = DEFAULT_INITIAL_MARGIN_RATE
    max_lot_distortion: Decimal = DEFAULT_MAX_LOT_DISTORTION
    sustained_mtm_breach_limit: int = 2
    clock_uncertainty_ms: Decimal = Decimal("1.0")
    trade_mode: TradeMode | str | None = None

    def __post_init__(self) -> None:
        if not self.run_id or not self.strategy_hash or not self.config_hash:
            raise ExecLabError("run_id, strategy_hash, and config_hash must be non-empty")
        if self.sink == ExecutionSinkKind.LIVE:
            require_trade_mode_enabled(self.trade_mode)
            raise ExecutionDisabledError(
                "EXEC-10: LIVE sink cannot be instantiated inside offline ExecutionSafetyEngine"
            )
        cash = parse_decimal(self.initial_cash, name="initial_cash")
        if cash <= ZERO:
            raise ExecLabError("initial_cash must be strictly positive")
        object.__setattr__(self, "initial_cash", cash)
        for attr in (
            "daily_loss_limit_fraction",
            "max_gross_leverage",
            "sleeve_a_gross_cap_fraction",
            "combined_ab_gross_cap_fraction",
            "initial_margin_rate",
            "max_lot_distortion",
            "clock_uncertainty_ms",
        ):
            object.__setattr__(self, attr, parse_decimal(getattr(self, attr), name=attr))
        if self.daily_loss_limit_fraction <= ZERO or self.daily_loss_limit_fraction > ONE:
            raise ExecLabError(
                f"daily_loss_limit_fraction must be in (0, 1], got {self.daily_loss_limit_fraction}"
            )


@dataclass
class ManagedOrder:
    """Mutable working state for one order owned strictly by one engine (EXEC-09)."""

    client_order_id: str
    intent_id: str
    pair_id: str
    signal_id: str
    symbol: str
    side: int
    intent_kind: IntentKind
    order_type: OrderType
    tif: TimeInForce
    child_seq: int
    original_qty: Decimal
    remaining_qty: Decimal
    cumulative_filled_qty: Decimal
    order_px: Decimal | None
    stop_px: Decimal | None
    reference_px: Decimal
    unit_risk: Decimal
    post_only: bool
    reduce_only: bool
    sleeve: str
    ttl_ms: int | None
    state: OrderState
    retry_count: int = 0
    submit_ns: int | None = None
    ack_ns: int | None = None
    cancel_request_ns: int | None = None
    cancel_ack_ns: int | None = None
    fallback_reason: str | None = None
    replaces_order_id: str | None = None
    reserved_ns: int = 0
    reserved_connection_epoch: int = 0
    reservation_invalidated: bool = False
    reservation_invalidated_reason: str | None = None


@dataclass(frozen=True, slots=True)
class LedgerConservationReport:
    """Independent cash, fee, funding, position & order fill conservation report (P0-01)."""

    conserved: bool
    cash_diff: Decimal
    fee_diff: Decimal
    funding_diff: Decimal
    position_diff_qty: Decimal
    order_fill_diff_qty: Decimal
    orphan_fill_count: int
    reconstructed: LedgerAccountingSnapshot

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


@dataclass(frozen=True, slots=True)
class OrderAdmissionResult:
    """Result of pre-submit admission, sizing, intent persistence, and risk reservation."""

    admitted: bool
    reject_code: RejectCode | None
    intent_id: str
    client_order_id: str | None
    order_request: SinkOrderRequest | None
    sizing: SizingEvaluation | None
    detail: str


@dataclass(frozen=True, slots=True)
class FillBookingResult:
    """Result of idempotent fill booking (`EXEC-03`, `EXEC-05`, `EXEC-06`)."""

    booked: bool
    duplicate: bool
    fill_id: str
    symbol: str
    remaining_position_qty: Decimal
    protection_covered_qty: Decimal
    uncovered_protection_qty: Decimal
    order_state: OrderState
    account_state: AccountState


@dataclass(frozen=True, slots=True)
class RecoveryStepResult:
    """Audit record for one numbered step in the 7-step Astra EXEC-08 recovery sequence."""

    step_number: int
    step_name: str
    passed: bool
    detail: str


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    """Outcome of EXEC-08 7-step restart/disconnect recovery and reconciliation."""

    steps: tuple[RecoveryStepResult, ...]
    reconciliation_event: ReconciliationEvent
    final_account_state: AccountState
    zero_diff: bool
    late_fills_booked: int
    duplicate_fills_skipped: int
    late_funding_booked: int
    unresolved_unknown_orders: tuple[str, ...]
    uncovered_protection_qty: Decimal

    def as_dict(self) -> dict[str, Any]:
        return canonical_jsonable(self)


# ---------------------------------------------------------------------------
# Core Safety State Machine Engine (Spec 3.4)
# ---------------------------------------------------------------------------


class ExecutionSafetyEngine:
    """Isolated per-sink execution safety state machine enforcing EXEC-01..EXEC-10."""

    def __init__(
        self,
        config: SafetyEngineConfig,
        *,
        ledger: ExecutionEventLedger | None = None,
    ) -> None:
        self.config = config
        self.ledger = ledger if ledger is not None else ExecutionEventLedger()

        # Strictly engine-owned mutable state (EXEC-09)
        self.account_state: AccountState = AccountState.DISABLED
        self.account_state_history: list[tuple[str, str, str]] = []
        self.connection_epoch: int = 0
        self.connection_known: bool = False
        self.unresolved_reconciliation: bool = False

        self.cash: Decimal = config.initial_cash
        self.total_signed_trade_cashflow: Decimal = ZERO
        self.total_fees_usdt: Decimal = ZERO
        self.total_funding_usdt: Decimal = ZERO
        self.external_cashflows_total: Decimal = ZERO
        self.external_cashflows_today: Decimal = ZERO
        self.day_start_nav: Decimal = config.initial_cash
        self.last_utc_day: int | None = None
        self._seen_cashflow_ids: set[str] = set()

        self.positions: dict[str, Decimal] = {}
        self.last_marks: dict[str, Decimal] = {}
        self.position_unit_risk: dict[str, Decimal] = {}
        self.position_stop_px: dict[str, Decimal] = {}
        self.position_sleeve: dict[str, str] = {}
        self.required_protection_qty: dict[str, Decimal] = {}
        self.active_protection_by_symbol: dict[str, list[str]] = {}
        self.orders: dict[str, ManagedOrder] = {}

        self.active_risk_locks: dict[str, dict[str, Any]] = {}
        self.sustained_mtm_breach_count: int = 0
        self.sticky_halt_reasons: set[str] = set()
        self.emergency_intents: list[dict[str, Any]] = []
        self.kill_switch_events: list[dict[str, Any]] = []
        self.last_reconcile_order_mismatches: list[str] = []

        self.duplicate_acks_ignored: int = 0
        self.duplicate_fills_ignored: int = 0
        self._event_counter: int = 0
        self._monotonic_ns: int = 1_000_000_000
        self._last_processing_ns: int = 0

    @property
    def daily_loss_triggered(self) -> bool:
        return RiskLockKind.DAILY_LOSS_LIMIT.value in self.active_risk_locks

    @daily_loss_triggered.setter
    def daily_loss_triggered(self, active: bool) -> None:
        lock_key = RiskLockKind.DAILY_LOSS_LIMIT.value
        if active:
            if lock_key not in self.active_risk_locks:
                self.activate_risk_lock(
                    lock_key,
                    now_ns=self._last_processing_ns,
                    reason="DAILY_LOSS_LIMIT_SET",
                )
        else:
            if lock_key in self.active_risk_locks:
                self.clear_risk_lock(
                    lock_key,
                    now_ns=self._last_processing_ns,
                    reason="DAILY_LOSS_LIMIT_CLEARED",
                )

    def _daily_loss_trigger_code(self) -> str:
        """Build configurable trigger identifier from ``config.daily_loss_limit_fraction``."""
        pct_str = decimal_to_str(self.config.daily_loss_limit_fraction * Decimal("100")).replace(
            ".", "_"
        )
        return f"DAILY_LOSS_LIMIT_{pct_str}PCT"

    def has_active_risk_locks(self) -> bool:
        """Return True whenever any persisted risk restriction lock is active (P0-03)."""
        return bool(self.active_risk_locks)

    def activate_risk_lock(
        self,
        lock_name: str,
        *,
        now_ns: int,
        reason: str,
        detail: str = "",
        persist: bool = True,
    ) -> None:
        """Activate and persist a risk restriction lock decoupled from reconciliation state."""
        validate_utc_ns(now_ns, name="now_ns")
        proc_ns = self._resolve_processing_ns(now_ns, advance=False)
        if persist:
            ev_id = self._peek_event_id("rsk")
            mono_ns = self._peek_monotonic_ns()
            try:
                self.ledger.append_risk_state(
                    RiskStateEvent(
                        event_id=ev_id,
                        event_ns=now_ns,
                        event_kind="RISK_LOCK_SET",
                        lock_name=lock_name,
                        reason=reason,
                        detail=detail,
                        day_start_nav=self.day_start_nav,
                        external_cashflows_total=self.external_cashflows_total,
                        external_cashflows_today=self.external_cashflows_today,
                        local_monotonic_ns=mono_ns,
                        processing_ns=proc_ns,
                        utc_day=self.last_utc_day,
                        connection_epoch=self.connection_epoch,
                    )
                )
            except Exception:
                self._fail_closed_on_persistence_uncertainty(now_ns=now_ns)
                raise
            self._event_counter += 1
            self._monotonic_ns = mono_ns
        self._last_processing_ns = proc_ns
        self.active_risk_locks[lock_name] = {
            "lock_name": lock_name,
            "reason": reason,
            "detail": detail,
            "triggered_ns": now_ns,
            "processing_ns": proc_ns,
        }

    def clear_risk_lock(
        self,
        lock_name: str,
        *,
        now_ns: int,
        reason: str,
        persist: bool = True,
    ) -> bool:
        """Explicitly clear a persisted risk restriction lock."""
        validate_utc_ns(now_ns, name="now_ns")
        if lock_name not in self.active_risk_locks:
            return False
        proc_ns = self._resolve_processing_ns(now_ns, advance=False)
        if persist:
            ev_id = self._peek_event_id("rsk")
            mono_ns = self._peek_monotonic_ns()
            try:
                self.ledger.append_risk_state(
                    RiskStateEvent(
                        event_id=ev_id,
                        event_ns=now_ns,
                        event_kind="RISK_LOCK_CLEARED",
                        lock_name=lock_name,
                        reason=reason,
                        day_start_nav=self.day_start_nav,
                        external_cashflows_total=self.external_cashflows_total,
                        external_cashflows_today=self.external_cashflows_today,
                        local_monotonic_ns=mono_ns,
                        processing_ns=proc_ns,
                        utc_day=self.last_utc_day,
                        connection_epoch=self.connection_epoch,
                    )
                )
            except Exception:
                self._fail_closed_on_persistence_uncertainty(now_ns=now_ns)
                raise
            self._event_counter += 1
            self._monotonic_ns = mono_ns
        self._last_processing_ns = proc_ns
        self.active_risk_locks.pop(lock_name, None)
        return True

    @exact_decimal
    def record_external_cashflow(
        self,
        amount: Decimal,
        *,
        now_ns: int,
        reason: str = "EXTERNAL_CASHFLOW",
        cashflow_id: str | None = None,
    ) -> bool:
        """Record and persist an external cashflow adjustment idempotently across restarts."""
        validate_utc_ns(now_ns, name="now_ns")
        amt = parse_decimal(amount, name="amount")
        if cashflow_id is not None:
            if not isinstance(cashflow_id, str) or not cashflow_id:
                raise ExecLabError("cashflow_id must be a non-empty string when provided")
            if (
                cashflow_id in self._seen_cashflow_ids
                or cashflow_id in self.ledger.seen_cashflow_ids
            ):
                return False
        proc_ns = self._resolve_processing_ns(now_ns, advance=False)
        new_ext_total = self.external_cashflows_total + amt
        new_ext_today = self.external_cashflows_today + amt
        ev_id = self._peek_event_id("rsk")
        mono_ns = self._peek_monotonic_ns()
        try:
            inserted = self.ledger.append_risk_state(
                RiskStateEvent(
                    event_id=ev_id,
                    event_ns=now_ns,
                    event_kind="EXTERNAL_CASHFLOW",
                    reason=reason,
                    amount=amt,
                    day_start_nav=self.day_start_nav,
                    external_cashflows_total=new_ext_total,
                    external_cashflows_today=new_ext_today,
                    local_monotonic_ns=mono_ns,
                    processing_ns=proc_ns,
                    utc_day=self.last_utc_day,
                    connection_epoch=self.connection_epoch,
                    cashflow_id=cashflow_id,
                )
            )
        except Exception:
            self._fail_closed_on_persistence_uncertainty(now_ns=now_ns)
            raise
        if not inserted:
            return False
        self._event_counter += 1
        self._monotonic_ns = mono_ns
        self._last_processing_ns = proc_ns
        if cashflow_id is not None:
            self._seen_cashflow_ids.add(cashflow_id)
        self.cash += amt
        self.external_cashflows_total = new_ext_total
        self.external_cashflows_today = new_ext_today
        return True

    def _invalidate_unsubmitted_entry_reservations(
        self,
        *,
        reason: str,
        all_intents: bool = False,
    ) -> None:
        """Invalidate unsubmitted RESERVED orders upon disconnect, restart, or risk state change."""
        for order in self.orders.values():
            if (
                (all_intents or order.intent_kind == IntentKind.ENTRY)
                and order.state == OrderState.RESERVED
                and order.submit_ns is None
            ):
                order.reservation_invalidated = True
                if not order.reservation_invalidated_reason:
                    order.reservation_invalidated_reason = reason

    def _escalate_inflight_submitted_orders_in_memory(self, *, reason: str) -> list[ManagedOrder]:
        """P0-04 / EXEC-07: Treat sent-but-unconfirmed RESERVED orders as SUBMIT_UNKNOWN."""
        escalated: list[ManagedOrder] = []
        for order in sorted(self.orders.values(), key=lambda o: o.client_order_id):
            if order.state == OrderState.RESERVED and order.submit_ns is not None:
                order.state = OrderState.SUBMIT_UNKNOWN
                if not order.fallback_reason:
                    order.fallback_reason = reason
                escalated.append(order)
        return escalated

    def _fail_closed_on_persistence_uncertainty(self, *, now_ns: int | None = None) -> None:
        """Fail closed in-memory (zero disk writes) when ledger durability is uncertain (P0-01)."""
        if not self.ledger.persistence_uncertain:
            return
        self.connection_known = False
        self.unresolved_reconciliation = True
        self.sticky_halt_reasons.add("PERSISTENCE_DURABILITY_FAILURE")
        self._invalidate_unsubmitted_entry_reservations(
            reason="PERSISTENCE_DURABILITY_FAILURE", all_intents=True
        )
        if self.account_state != AccountState.HALTED:
            self._transition_account(AccountState.HALTED, reason="PERSISTENCE_DURABILITY_FAILURE")
        self.kill_switch_events.append(
            {
                "kind": "HALTED",
                "reason": "PERSISTENCE_DURABILITY_FAILURE",
                "detail": self.ledger.persistence_error or "Ledger durability uncertain",
                "event_ns": now_ns if now_ns is not None else self._last_processing_ns,
                "account_state": self.account_state.value,
            }
        )

    # --- Internal Utilities ---

    def _peek_event_id(self, prefix: str, offset: int = 1) -> str:
        return f"{prefix}_{self.config.sink.value.lower()}_{self._event_counter + offset:06d}"

    def _next_event_id(self, prefix: str) -> str:
        self._event_counter += 1
        return f"{prefix}_{self.config.sink.value.lower()}_{self._event_counter:06d}"

    def _peek_monotonic_ns(self, steps: int = 1) -> int:
        return self._monotonic_ns + 1_000 * steps

    def _next_monotonic_ns(self) -> int:
        self._monotonic_ns += 1_000
        return self._monotonic_ns

    def _resolve_processing_ns(
        self,
        requested_ns: int,
        *,
        receive_ns: int | None = None,
        explicit_processing_ns: int | None = None,
        advance: bool = True,
    ) -> int:
        """Guarantee ``receive_ns <= processing_ns`` and monotonic local processing time (P1-02)."""
        validate_utc_ns(requested_ns, name="requested_ns")
        if receive_ns is not None:
            validate_utc_ns(receive_ns, name="receive_ns")
        if explicit_processing_ns is not None:
            validate_utc_ns(explicit_processing_ns, name="processing_ns")
            if explicit_processing_ns < self._last_processing_ns:
                raise StateMachineViolationError(
                    f"Non-monotonic local processing_ns: {explicit_processing_ns} < "
                    f"{self._last_processing_ns}"
                )
            if receive_ns is not None and explicit_processing_ns < receive_ns:
                raise StateMachineViolationError(
                    f"Non-monotonic local clock: processing_ns ({explicit_processing_ns}) < "
                    f"receive_ns ({receive_ns})"
                )
            proc_ns = explicit_processing_ns
        else:
            floor_ns = max(requested_ns, receive_ns) if receive_ns is not None else requested_ns
            proc_ns = max(floor_ns, self._last_processing_ns)
        if advance:
            self._last_processing_ns = proc_ns
        return proc_ns

    def _transition_account(self, target: AccountState, *, reason: str) -> None:
        if target == self.account_state:
            return
        allowed = ALLOWED_ACCOUNT_TRANSITIONS[self.account_state]
        if target not in allowed:
            raise StateMachineViolationError(
                f"Illegal account state transition {self.account_state.value} -> "
                f"{target.value} (reason={reason})"
            )
        prev = self.account_state
        self.account_state = target
        self.account_state_history.append((prev.value, target.value, reason))

    def _transition_order(
        self,
        order: ManagedOrder,
        target: OrderState,
        *,
        event_type: str,
        local_utc_ns: int,
        exchange_event_ns: int | None = None,
        receive_ns: int | None = None,
        processing_ns: int | None = None,
    ) -> OrderEvent:
        validate_utc_ns(local_utc_ns, name="local_utc_ns")
        if receive_ns is not None:
            validate_utc_ns(receive_ns, name="receive_ns")
        if target != order.state:
            allowed = ALLOWED_ORDER_TRANSITIONS[order.state]
            if target not in allowed:
                raise StateMachineViolationError(
                    f"Illegal order transition for {order.client_order_id}: "
                    f"{order.state.value} -> {target.value} ({event_type})"
                )
        recv_ns = receive_ns if receive_ns is not None else local_utc_ns
        proc_ns = self._resolve_processing_ns(
            local_utc_ns,
            receive_ns=recv_ns,
            explicit_processing_ns=processing_ns,
            advance=False,
        )
        ev_id = self._peek_event_id("oe")
        mono_ns = self._peek_monotonic_ns()
        event = OrderEvent(
            event_id=ev_id,
            intent_id=order.intent_id,
            client_order_id=order.client_order_id,
            child_seq=order.child_seq,
            event_seq=self.ledger.next_order_event_seq(order.client_order_id),
            event_type=event_type,
            order_state=target.value,
            local_monotonic_ns=mono_ns,
            local_utc_ns=proc_ns,
            exchange_event_ns=exchange_event_ns,
            submit_ns=order.submit_ns,
            ack_ns=order.ack_ns,
            cancel_request_ns=order.cancel_request_ns,
            cancel_ack_ns=order.cancel_ack_ns,
            order_px=order.order_px,
            original_qty=order.original_qty,
            remaining_qty=order.remaining_qty,
            cumulative_filled_qty=order.cumulative_filled_qty,
            post_only=order.post_only,
            reduce_only=order.reduce_only,
            ttl_ms=order.ttl_ms,
            fallback_reason=order.fallback_reason,
            retry_count=order.retry_count,
            clock_uncertainty_ms=self.config.clock_uncertainty_ms,
            connection_epoch=self.connection_epoch,
            replaces_order_id=order.replaces_order_id,
            receive_ns=recv_ns,
            processing_ns=proc_ns,
        )
        try:
            self.ledger.append_order(event)
        except Exception:
            self._fail_closed_on_persistence_uncertainty(now_ns=proc_ns)
            raise
        order.state = target
        self._event_counter += 1
        self._monotonic_ns = mono_ns
        self._last_processing_ns = proc_ns
        return event

    # --- Portfolio, Risk, Protection & Conservation Queries ---

    @exact_decimal
    def marked_nav(self, marks: Mapping[str, Decimal] | None = None) -> Decimal:
        """Compute exact self-financing marked NAV = ``cash + sum(pos_qty * mark_px)``."""
        if marks:
            for sym, px in marks.items():
                self.last_marks[sym] = parse_decimal(px, name=f"mark[{sym}]")
        nav = self.cash
        for sym, qty in self.positions.items():
            if qty != ZERO:
                mark = self.last_marks.get(sym)
                if mark is None or mark <= ZERO:
                    raise ExecLabError(f"Missing positive mark price for open position {sym}")
                nav += qty * mark
        return nav

    @exact_decimal
    def reconstruct_accounting_from_ledger(self) -> LedgerAccountingSnapshot:
        """Independently rebuild cash, fees, funding, positions & order fills from immutable ledger."""
        return self.ledger.reconstruct_accounting(
            self.config.initial_cash,
            external_cashflows_total=self.external_cashflows_total,
        )

    @exact_decimal
    def verify_ledger_conservation(
        self,
        *,
        now_ns: int,
        halt_on_violation: bool = True,
    ) -> LedgerConservationReport:
        """Independently verify cash, fees, funding, positions & order fills against immutable ledger."""
        validate_utc_ns(now_ns, name="now_ns")
        recon = self.reconstruct_accounting_from_ledger()
        cash_diff = self.cash - recon.reconstructed_cash
        fee_diff = self.total_fees_usdt - recon.total_fees_usdt
        funding_diff = self.total_funding_usdt - recon.total_funding_usdt

        all_syms = set(self.positions) | set(recon.positions)
        position_diff_qty = ZERO
        for sym in all_syms:
            position_diff_qty += abs(self.positions.get(sym, ZERO) - recon.positions.get(sym, ZERO))

        all_coids = set(self.orders) | set(recon.order_filled_qty)
        order_fill_diff_qty = ZERO
        for coid in all_coids:
            ord_obj = self.orders.get(coid)
            loc_filled = ord_obj.cumulative_filled_qty if ord_obj is not None else ZERO
            rec_filled = recon.order_filled_qty.get(coid, ZERO)
            order_fill_diff_qty += abs(loc_filled - rec_filled)
            if ord_obj is not None and (
                ord_obj.cumulative_filled_qty + ord_obj.remaining_qty != ord_obj.original_qty
            ):
                order_fill_diff_qty += abs(
                    ord_obj.original_qty - (ord_obj.cumulative_filled_qty + ord_obj.remaining_qty)
                )

        conserved = (
            cash_diff == ZERO
            and fee_diff == ZERO
            and funding_diff == ZERO
            and position_diff_qty == ZERO
            and order_fill_diff_qty == ZERO
            and recon.orphan_fill_count == 0
        )
        if not conserved and halt_on_violation:
            self._trigger_halt(
                reason="LEDGER_NON_CONSERVATION",
                now_ns=now_ns,
                detail=(
                    f"Independent ledger conservation violated: cash_diff={cash_diff}, "
                    f"fee_diff={fee_diff}, funding_diff={funding_diff}, "
                    f"position_diff_qty={position_diff_qty}, "
                    f"order_fill_diff_qty={order_fill_diff_qty}, "
                    f"orphan_fills={recon.orphan_fill_count}"
                ),
            )
        return LedgerConservationReport(
            conserved=conserved,
            cash_diff=cash_diff,
            fee_diff=fee_diff,
            funding_diff=funding_diff,
            position_diff_qty=position_diff_qty,
            order_fill_diff_qty=order_fill_diff_qty,
            orphan_fill_count=recon.orphan_fill_count,
            reconstructed=recon,
        )

    @exact_decimal
    def expected_cash_from_ledger(self) -> Decimal:
        """Exact conservation oracle derived from immutable fill & funding ledger events."""
        # Legacy synthetic unit-test mocks may inject a position/trade_cashflow without any orders
        # or intents; when any order or immutable ledger fill/funding exists (or flat), strictly
        # derive expected cash from the independent append-only ledger reconstruction.
        if (
            self.orders
            or self.ledger.fill_events
            or self.ledger.funding_events
            or not any(q != ZERO for q in self.positions.values())
        ):
            return self.reconstruct_accounting_from_ledger().reconstructed_cash
        return (
            self.config.initial_cash
            + self.external_cashflows_total
            + self.total_signed_trade_cashflow
            - self.total_fees_usdt
            + self.total_funding_usdt
        )

    @exact_decimal
    def cash_conservation_diff(self) -> Decimal:
        return self.cash - self.expected_cash_from_ledger()

    def verify_cash_conservation(self, *, now_ns: int) -> bool:
        """Halt immediately if cash or ledger conservation is ever broken."""
        if (
            self.orders
            or self.ledger.fill_events
            or self.ledger.funding_events
            or not any(q != ZERO for q in self.positions.values())
        ):
            return self.verify_ledger_conservation(now_ns=now_ns, halt_on_violation=True).conserved
        diff = self.cash_conservation_diff()
        if diff != ZERO:
            self._trigger_halt(
                reason="LEDGER_NON_CONSERVATION",
                now_ns=now_ns,
                detail=f"Cash conservation violated: cash={self.cash}, expected={self.expected_cash_from_ledger()}, diff={diff}",
            )
            return False
        return True

    def _validate_protective_stop_spec(
        self,
        *,
        symbol: str,
        order_symbol: str,
        side: int,
        intent_kind: IntentKind,
        order_type: OrderType | None,
        reduce_only: bool,
        stop_px: Decimal | None,
        original_qty: Decimal,
        cumulative_filled_qty: Decimal,
        remaining_qty: Decimal,
        order_state: OrderState | None = None,
        pos_qty: Decimal | None = None,
        authorized_stop_px: Decimal | None = None,
        use_explicit_authorized_stop: bool = False,
        require_active_state: bool = True,
    ) -> tuple[bool, RejectCode | None, str]:
        """Single authoritative P0-02 protective-stop validator across admission, submit, ACK,
        cancel, coverage query, new-risk gating, and EXEC-08 restart recovery."""
        pos = self.positions.get(symbol, ZERO) if pos_qty is None else pos_qty
        if pos == ZERO:
            return (
                False,
                RejectCode.REDUCE_ONLY_VIOLATION,
                f"EXEC-06: Flat symbol {symbol} cannot have protective stop",
            )
        if order_symbol != symbol:
            return (
                False,
                RejectCode.INVALID_STOP,
                f"P0-02: Protective stop symbol {order_symbol!r} != position symbol {symbol!r}",
            )
        if intent_kind != IntentKind.PROTECTIVE_STOP:
            return (
                False,
                RejectCode.INVALID_STOP,
                f"P0-02: Expected PROTECTIVE_STOP intent_kind, got {intent_kind.value}",
            )
        if not reduce_only:
            return (
                False,
                RejectCode.REDUCE_ONLY_VIOLATION,
                "EXEC-06: Protective stop must set reduce_only=True",
            )
        expected_side = -1 if pos > ZERO else 1
        if side != expected_side:
            return (
                False,
                RejectCode.REDUCE_ONLY_VIOLATION,
                f"EXEC-06: Protective stop side {side} does not oppose position {pos}",
            )
        if order_type not in {OrderType.STOP_MARKET, OrderType.STOP_LIMIT}:
            return (
                False,
                RejectCode.INVALID_STOP,
                f"P0-02: Protective stop order_type must be STOP_MARKET/STOP_LIMIT, got {order_type}",
            )
        if stop_px is None or stop_px <= ZERO:
            return (
                False,
                RejectCode.INVALID_STOP,
                f"P0-02: Protective stop requires strictly positive stop_px, got {stop_px}",
            )
        authorized_stop = (
            authorized_stop_px
            if use_explicit_authorized_stop
            else self.position_stop_px.get(symbol)
        )
        if authorized_stop is not None and (
            (pos > ZERO and stop_px < authorized_stop)
            or (pos < ZERO and stop_px > authorized_stop)
        ):
            return (
                False,
                RejectCode.INVALID_STOP,
                (
                    f"P0-02: Protective stop trigger {stop_px} loosens authorized stop "
                    f"{authorized_stop} for {symbol}"
                ),
            )
        if (
            original_qty <= ZERO
            or cumulative_filled_qty < ZERO
            or remaining_qty <= ZERO
            or cumulative_filled_qty + remaining_qty != original_qty
        ):
            return (
                False,
                RejectCode.REDUCE_ONLY_VIOLATION,
                (
                    f"P0-02: Invalid protective stop qty equation "
                    f"(orig={original_qty}, cum={cumulative_filled_qty}, rem={remaining_qty})"
                ),
            )
        if not require_active_state and remaining_qty > abs(pos):
            return (
                False,
                RejectCode.REDUCE_ONLY_VIOLATION,
                f"EXEC-06: Protective stop qty {remaining_qty} exceeds |position|={abs(pos)}",
            )
        if require_active_state and order_state not in {
            OrderState.ACKNOWLEDGED,
            OrderState.PARTIAL,
        }:
            return (
                False,
                RejectCode.PROTECTION_UNCONFIRMED,
                f"P0-02: Protective stop state {order_state} is not active",
            )
        return True, None, "OK"

    @exact_decimal
    def confirmed_protection_qty(
        self,
        symbol: str,
        *,
        exclude_order_id: str | None = None,
    ) -> Decimal:
        """Total quantity covered by valid ACKNOWLEDGED/PARTIAL protective stops on ``symbol``."""
        coids = self.active_protection_by_symbol.get(symbol, [])
        total = ZERO
        for coid in coids:
            if exclude_order_id is not None and coid == exclude_order_id:
                continue
            order = self.orders.get(coid)
            if order is None:
                continue
            ok, _, _ = self._validate_protective_stop_spec(
                symbol=symbol,
                order_symbol=order.symbol,
                side=order.side,
                intent_kind=order.intent_kind,
                order_type=order.order_type,
                reduce_only=order.reduce_only,
                stop_px=order.stop_px,
                original_qty=order.original_qty,
                cumulative_filled_qty=order.cumulative_filled_qty,
                remaining_qty=order.remaining_qty,
                order_state=order.state,
                require_active_state=True,
            )
            if ok:
                total += order.remaining_qty
        return total

    @exact_decimal
    def uncovered_protection_qty(self, symbol: str) -> Decimal:
        """Quantity of open position on ``symbol`` not yet covered by a confirmed protective stop."""
        pos = abs(self.positions.get(symbol, ZERO))
        if pos == ZERO:
            return ZERO
        covered = self.confirmed_protection_qty(symbol)
        return max(ZERO, pos - covered)

    @exact_decimal
    def total_uncovered_protection_qty(self) -> Decimal:
        total = ZERO
        for sym in self.positions:
            total += self.uncovered_protection_qty(sym)
        return total

    def has_uncovered_protection(self) -> bool:
        return self.total_uncovered_protection_qty() > ZERO

    def submit_unknown_order_ids(self) -> tuple[str, ...]:
        return tuple(
            sorted(coid for coid, o in self.orders.items() if o.state == OrderState.SUBMIT_UNKNOWN)
        )

    def has_submit_unknown_orders(self) -> bool:
        return bool(self.submit_unknown_order_ids())

    @exact_decimal
    def pending_entry_reservations(self) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        """Return ``(pending_sleeve_a_risk, pending_gross_risk, pending_notional, pending_margin)``.

        EXEC-04: Includes ``RESERVED``, ``SUBMIT_UNKNOWN``, ``ACKNOWLEDGED``, ``PARTIAL``,
        AND ``CANCEL_PENDING`` until terminal ``CANCELED`` / ``EXPIRED`` / ``REJECTED`` / ``FILLED``.
        """
        pend_a = ZERO
        pend_gross = ZERO
        pend_notional = ZERO
        pend_margin = ZERO
        for o in self.orders.values():
            if o.intent_kind != IntentKind.ENTRY:
                continue
            if o.state not in ACTIVE_RESERVATION_ORDER_STATES:
                continue
            if o.reservation_invalidated and o.submit_ns is None:
                continue
            rem = o.remaining_qty
            if rem <= ZERO:
                continue
            risk = rem * o.unit_risk
            mark = self.last_marks.get(o.symbol, o.reference_px)
            notional = rem * mark
            pend_gross += risk
            if o.sleeve == "A":
                pend_a += risk
            pend_notional += notional
            pend_margin += notional * self.config.initial_margin_rate
        return pend_a, pend_gross, pend_notional, pend_margin

    @exact_decimal
    def held_exposures(
        self, marks: Mapping[str, Decimal] | None = None
    ) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        """Return ``(held_sleeve_a_risk, held_gross_risk, held_notional, held_margin)``."""
        if marks:
            for sym, px in marks.items():
                self.last_marks[sym] = parse_decimal(px, name=f"mark[{sym}]")
        held_a = ZERO
        held_gross = ZERO
        held_notional = ZERO
        held_margin = ZERO
        for sym, qty in self.positions.items():
            if qty == ZERO:
                continue
            abs_q = abs(qty)
            unit = self.position_unit_risk.get(sym, ZERO)
            mark = self.last_marks.get(sym)
            if mark is None or mark <= ZERO:
                raise ExecLabError(f"Missing mark for held symbol {sym}")
            risk = abs_q * unit
            notional = abs_q * mark
            held_gross += risk
            if self.position_sleeve.get(sym, "A") == "A":
                held_a += risk
            held_notional += notional
            held_margin += notional * self.config.initial_margin_rate
        return held_a, held_gross, held_notional, held_margin

    def local_state_hash(self) -> str:
        """Deterministic state hash matching ObservedAccountSnapshot field-for-field."""
        norm_pos = {sym: str(qty) for sym, qty in sorted(self.positions.items()) if qty != ZERO}
        open_orders = sorted(
            (
                {
                    "client_order_id": o.client_order_id,
                    "symbol": o.symbol,
                    "side": o.side,
                    "order_type": o.order_type.value,
                    "reduce_only": o.reduce_only,
                    "intent_kind": o.intent_kind.value,
                    "order_state": o.state.value,
                    "original_qty": str(o.original_qty),
                    "cumulative_filled_qty": str(o.cumulative_filled_qty),
                    "remaining_qty": str(o.remaining_qty),
                    "stop_px": str(o.stop_px) if o.stop_px is not None else None,
                }
                for o in self.orders.values()
                if o.state
                in {
                    OrderState.ACKNOWLEDGED,
                    OrderState.PARTIAL,
                    OrderState.CANCEL_PENDING,
                    OrderState.SUBMIT_UNKNOWN,
                }
            ),
            key=lambda item: item["client_order_id"],
        )
        return sha256_canonical(
            {
                "cash": self.cash,
                "total_fees_usdt": self.total_fees_usdt,
                "positions": norm_pos,
                "open_orders": open_orders,
            }
        )

    @staticmethod
    def observed_state_hash(snapshot: ObservedAccountSnapshot) -> str:
        norm_pos = {
            sym: str(parse_decimal(qty, name=f"obs_pos[{sym}]"))
            for sym, qty in sorted(snapshot.positions.items())
            if parse_decimal(qty, name=f"obs_pos[{sym}]") != ZERO
        }
        open_orders = sorted(
            (
                {
                    "client_order_id": o.client_order_id,
                    "symbol": o.symbol,
                    "side": o.side,
                    "order_type": o.order_type.value if o.order_type is not None else None,
                    "reduce_only": o.reduce_only,
                    "intent_kind": o.intent_kind.value,
                    "order_state": o.order_state.value,
                    "original_qty": str(o.original_qty),
                    "cumulative_filled_qty": str(o.cumulative_filled_qty),
                    "remaining_qty": str(o.remaining_qty),
                    "stop_px": str(o.stop_px) if o.stop_px is not None else None,
                }
                for o in snapshot.open_orders
                if o.order_state not in TERMINAL_ORDER_STATES
            ),
            key=lambda item: item["client_order_id"],
        )
        return sha256_canonical(
            {
                "cash": snapshot.cash,
                "total_fees_usdt": snapshot.total_fees_usdt,
                "positions": norm_pos,
                "open_orders": open_orders,
            }
        )

    # --- Startup & Bootstrap Lifecycle ---

    def bootstrap_and_reconcile(
        self,
        *,
        checkpoint_ns: int,
        observed_snapshot: ObservedAccountSnapshot | None = None,
    ) -> RecoveryResult:
        """Run ``DISABLED -> BOOTSTRAP -> RECONCILING -> READY`` clean offline startup."""
        validate_utc_ns(checkpoint_ns, name="checkpoint_ns")
        if self.last_utc_day is None:
            self.last_utc_day = checkpoint_ns // UTC_DAY_NS
        if self.account_state == AccountState.DISABLED:
            self._transition_account(AccountState.BOOTSTRAP, reason="OFFLINE_STARTUP")
        if observed_snapshot is None:
            observed_snapshot = ObservedAccountSnapshot(
                checkpoint_ns=checkpoint_ns,
                connection_epoch=self.connection_epoch + 1,
                cash=self.cash,
                total_fees_usdt=self.total_fees_usdt,
                positions={s: q for s, q in self.positions.items() if q != ZERO},
                open_orders=(),
            )
        return self.run_restart_recovery(observed_snapshot)

    def _commit_admitted_order(
        self,
        *,
        intent_event: IntentEvent,
        order: ManagedOrder,
        now_ns: int,
    ) -> None:
        """Atomically persist admitted intent + CREATED/VALIDATED/RESERVED transitions (P0-01)."""
        proc_ns = self._resolve_processing_ns(now_ns, receive_ns=now_ns, advance=False)
        next_seq = self.ledger.next_order_event_seq(order.client_order_id)
        sim_counter = self._event_counter
        sim_mono = self._monotonic_ns
        pending_events: list[OrderEvent] = []
        for state_target, ev_type in (
            (OrderState.CREATED, "CREATED"),
            (OrderState.VALIDATED, "VALIDATED"),
            (OrderState.RESERVED, "RESERVED"),
        ):
            sim_counter += 1
            sim_mono += 1_000
            pending_events.append(
                OrderEvent(
                    event_id=f"oe_{self.config.sink.value.lower()}_{sim_counter:06d}",
                    intent_id=order.intent_id,
                    client_order_id=order.client_order_id,
                    child_seq=order.child_seq,
                    event_seq=next_seq,
                    event_type=ev_type,
                    order_state=state_target.value,
                    local_monotonic_ns=sim_mono,
                    local_utc_ns=proc_ns,
                    exchange_event_ns=None,
                    submit_ns=order.submit_ns,
                    ack_ns=order.ack_ns,
                    cancel_request_ns=order.cancel_request_ns,
                    cancel_ack_ns=order.cancel_ack_ns,
                    order_px=order.order_px,
                    original_qty=order.original_qty,
                    remaining_qty=order.remaining_qty,
                    cumulative_filled_qty=order.cumulative_filled_qty,
                    post_only=order.post_only,
                    reduce_only=order.reduce_only,
                    ttl_ms=order.ttl_ms,
                    fallback_reason=order.fallback_reason,
                    retry_count=order.retry_count,
                    clock_uncertainty_ms=self.config.clock_uncertainty_ms,
                    connection_epoch=self.connection_epoch,
                    replaces_order_id=order.replaces_order_id,
                    receive_ns=now_ns,
                    processing_ns=proc_ns,
                )
            )
            next_seq += 1

        try:
            self.ledger.append_admission_transaction(
                intent_event=intent_event,
                order_events=pending_events,
            )
        except Exception:
            self._fail_closed_on_persistence_uncertainty(now_ns=now_ns)
            raise
        self._event_counter = sim_counter
        self._monotonic_ns = sim_mono
        self._last_processing_ns = proc_ns
        order.state = OrderState.RESERVED
        order.reserved_ns = now_ns
        order.reserved_connection_epoch = self.connection_epoch
        self.orders[order.client_order_id] = order

    # --- Admission, Intent Persistence & Risk Reservation (EXEC-01, EXEC-02, EXEC-05, EXEC-06, EXEC-10) ---

    @exact_decimal
    def admit_and_reserve_order(
        self,
        *,
        signal: SignalIntent,
        filter_spec: EffectiveFilterSpec | None,
        now_ns: int,
        pair_id: str | None = None,
        intent_id: str | None = None,
        child_seq: int = 0,
        granted_risk_usdt: Decimal | None = None,
        order_px: Decimal | None = None,
        replaces_order_id: str | None = None,
        fallback_reason: str | None = None,
        marks: Mapping[str, Decimal] | None = None,
        entry_impact_bps: Decimal = ZERO,
        entry_fee_bps: Decimal = Decimal("5.0"),
        quantize_stop: bool = True,
    ) -> OrderAdmissionResult:
        """Validate, size, persist ``IntentEvent``, and transition ``CREATED -> VALIDATED -> RESERVED``.

        EXEC-02 guarantees local intent persistence and risk reservation occur BEFORE submit.
        """
        validate_utc_ns(now_ns, name="now_ns")
        if self.config.sink == ExecutionSinkKind.LIVE:
            require_trade_mode_enabled(self.config.trade_mode)
            raise ExecutionDisabledError("EXEC-10: LIVE admission is unreachable offline")

        resolved_pair = pair_id or make_pair_id(
            signal.strategy_hash, signal.signal_id, signal.origin_ms, signal.symbol
        )
        resolved_intent = intent_id or make_intent_id(
            resolved_pair, self.config.sink, signal.intent_kind, child_seq
        )
        ref_px = signal.decision_reference_px
        eff_mark = signal.decision_mark if signal.decision_mark is not None else ref_px
        self.last_marks.setdefault(signal.symbol, eff_mark)
        if marks:
            for sym, px in marks.items():
                self.last_marks[sym] = parse_decimal(px, name=f"mark[{sym}]")
        nav = self.marked_nav()
        req_risk = signal.requested_risk_usdt
        grant_risk = (
            req_risk
            if granted_risk_usdt is None
            else parse_decimal(granted_risk_usdt, name="granted_risk_usdt")
        )
        flt_ver = filter_spec.filter_version if filter_spec is not None else "UNAVAILABLE"
        term_basis = (
            filter_spec.term_basis.value
            if filter_spec is not None
            else TermBasis.PROXY_ASSUMPTION.value
        )

        def _reject(
            code: RejectCode,
            detail: str,
            *,
            sizing: SizingEvaluation | None = None,
        ) -> OrderAdmissionResult:
            if not self.ledger.persistence_uncertain:
                try:
                    self.ledger.append_intent(
                        IntentEvent(
                            run_id=self.config.run_id,
                            strategy_hash=signal.strategy_hash,
                            config_hash=self.config.config_hash,
                            signal_id=signal.signal_id,
                            pair_id=resolved_pair,
                            parent_intent_id=signal.parent_intent_id,
                            intent_id=resolved_intent,
                            sink=self.config.sink.value,
                            symbol=signal.symbol,
                            side=signal.side,
                            intent_kind=signal.intent_kind.value,
                            origin_ms=signal.origin_ms,
                            decision_ns=signal.decision_ns or now_ns,
                            feature_asof_ms=signal.feature_asof_ms or signal.origin_ms,
                            decision_bid=signal.decision_bid,
                            decision_ask=signal.decision_ask,
                            decision_mid=signal.decision_mid,
                            decision_mark=eff_mark,
                            pre_nav=nav,
                            requested_risk=req_risk,
                            granted_risk=grant_risk,
                            raw_qty=sizing.raw_qty if sizing else signal.target_qty,
                            rounded_qty=sizing.rounded_qty if sizing else ZERO,
                            expected_notional=sizing.expected_notional if sizing else ZERO,
                            stop_px=sizing.stop_px if sizing else signal.stop_px,
                            order_type=signal.order_type.value,
                            tif=signal.tif.value,
                            reduce_only=signal.reduce_only,
                            filter_version=flt_ver,
                            term_basis=term_basis,
                            admission_status=AdmissionStatus.REJECTED.value,
                            reject_code=code.value,
                        )
                    )
                except Exception:
                    self._fail_closed_on_persistence_uncertainty(now_ns=now_ns)
                    raise
            return OrderAdmissionResult(
                admitted=False,
                reject_code=code,
                intent_id=resolved_intent,
                client_order_id=None,
                order_request=None,
                sizing=sizing,
                detail=detail,
            )

        if self.ledger.persistence_uncertain:
            self._fail_closed_on_persistence_uncertainty(now_ns=now_ns)
            return _reject(
                RejectCode.STATE_BLOCKED,
                "P0-01: Ledger persistence uncertain; order admission blocked (HALTED)",
            )

        # Replacement safety check (EXEC-01 & EXEC-05)
        if replaces_order_id is not None:
            old = self.orders.get(replaces_order_id)
            if old is None:
                raise StateMachineViolationError(
                    f"EXEC-01: Unknown replaces_order_id={replaces_order_id!r}"
                )
            if child_seq <= old.child_seq:
                raise StateMachineViolationError(
                    f"EXEC-01: Replacement must increment child_seq ({child_seq} <= {old.child_seq})"
                )
            # Non-protective orders may ONLY be replaced after old order is terminal.
            # Protective stops MUST be replaced BEFORE canceling old active stop (EXEC-05 no-naked-gap).
            if (
                signal.intent_kind != IntentKind.PROTECTIVE_STOP
                and old.state not in TERMINAL_ORDER_STATES
            ):
                raise StateMachineViolationError(
                    f"EXEC-01: Cannot replace non-terminal order {replaces_order_id} "
                    f"in state {old.state.value}"
                )

        # Halted / Disabled guard
        if self.account_state in {AccountState.DISABLED, AccountState.HALTED}:
            return _reject(
                RejectCode.STATE_BLOCKED,
                f"Account state {self.account_state.value} blocks order admission",
            )

        # Reduce-only branch (EXIT, PROTECTIVE_STOP, EMERGENCY_REDUCE, FLATTEN) — EXEC-06
        if signal.intent_kind in REDUCE_ONLY_INTENT_KINDS:
            if not signal.reduce_only:
                return _reject(
                    RejectCode.REDUCE_ONLY_VIOLATION,
                    f"EXEC-06: {signal.intent_kind.value} must set reduce_only=True",
                )
            if (
                self.account_state
                not in {
                    AccountState.READY,
                    AccountState.ACTIVE,
                    AccountState.DEGRADED,
                    AccountState.REDUCE_ONLY,
                }
                or not self.connection_known
                or bool(self.sticky_halt_reasons)
            ):
                return _reject(
                    RejectCode.STATE_BLOCKED,
                    f"Reduce-only admission blocked (state={self.account_state.value}, "
                    f"conn_known={self.connection_known})",
                )
            pos = self.positions.get(signal.symbol, ZERO)
            if pos == ZERO:
                return _reject(
                    RejectCode.REDUCE_ONLY_VIOLATION,
                    f"EXEC-06: Cannot place reduce-only order on flat symbol {signal.symbol}",
                )
            expected_side = -1 if pos > ZERO else 1
            if signal.side != expected_side:
                return _reject(
                    RejectCode.REDUCE_ONLY_VIOLATION,
                    f"EXEC-06: Reduce-only side {signal.side} does not oppose position {pos}",
                )
            qty = signal.target_qty
            if qty <= ZERO or qty > abs(pos):
                return _reject(
                    RejectCode.REDUCE_ONLY_VIOLATION,
                    f"EXEC-06: Reduce-only qty {qty} exceeds |position|={abs(pos)} (cannot flip)",
                )
            if signal.intent_kind == IntentKind.PROTECTIVE_STOP:
                prot_stop_px = signal.stop_px if signal.stop_px > ZERO else None
                prot_ok, prot_code, prot_detail = self._validate_protective_stop_spec(
                    symbol=signal.symbol,
                    order_symbol=signal.symbol,
                    side=signal.side,
                    intent_kind=signal.intent_kind,
                    order_type=signal.order_type,
                    reduce_only=signal.reduce_only,
                    stop_px=prot_stop_px,
                    original_qty=qty,
                    cumulative_filled_qty=ZERO,
                    remaining_qty=qty,
                    pos_qty=pos,
                    require_active_state=False,
                )
                if not prot_ok:
                    assert prot_code is not None
                    return _reject(prot_code, prot_detail)
                if replaces_order_id is not None:
                    old_prot = self.orders[replaces_order_id]
                    if old_prot.symbol != signal.symbol:
                        return _reject(
                            RejectCode.INVALID_STOP,
                            f"P0-02: Replacement stop symbol {signal.symbol} != replaced order "
                            f"symbol {old_prot.symbol}",
                        )
                    if old_prot.stop_px is not None and prot_stop_px is not None and (
                        (pos > ZERO and prot_stop_px < old_prot.stop_px)
                        or (pos < ZERO and prot_stop_px > old_prot.stop_px)
                    ):
                        return _reject(
                            RejectCode.INVALID_STOP,
                            f"P0-02: Replacement stop trigger {prot_stop_px} loosens replaced "
                            f"stop {old_prot.stop_px} for {signal.symbol}",
                        )
                    other_valid_cov = self.confirmed_protection_qty(
                        signal.symbol, exclude_order_id=replaces_order_id
                    )
                    if other_valid_cov + qty < abs(pos):
                        return _reject(
                            RejectCode.PROTECTION_UNCONFIRMED,
                            f"P0-02: Replacement protective stop qty={qty} + other_valid="
                            f"{other_valid_cov} < |position|={abs(pos)}",
                        )
            exp_notional = qty * ref_px
            coid = make_client_order_id(
                signal.strategy_hash,
                signal.signal_id,
                self.config.sink,
                signal.intent_kind,
                child_seq,
            )
            if coid in self.orders:
                raise StateMachineViolationError(
                    f"EXEC-01: Duplicate client_order_id collision {coid}; increment child_seq"
                )
            # EXEC-02 / P0-01: Atomically persist intent + CREATED/VALIDATED/RESERVED BEFORE submit
            ro_intent = IntentEvent(
                run_id=self.config.run_id,
                strategy_hash=signal.strategy_hash,
                config_hash=self.config.config_hash,
                signal_id=signal.signal_id,
                pair_id=resolved_pair,
                parent_intent_id=signal.parent_intent_id,
                intent_id=resolved_intent,
                sink=self.config.sink.value,
                symbol=signal.symbol,
                side=signal.side,
                intent_kind=signal.intent_kind.value,
                origin_ms=signal.origin_ms,
                decision_ns=signal.decision_ns or now_ns,
                feature_asof_ms=signal.feature_asof_ms or signal.origin_ms,
                decision_bid=signal.decision_bid,
                decision_ask=signal.decision_ask,
                decision_mid=signal.decision_mid,
                decision_mark=eff_mark,
                pre_nav=nav,
                requested_risk=ZERO,
                granted_risk=ZERO,
                raw_qty=qty,
                rounded_qty=qty,
                expected_notional=exp_notional,
                stop_px=signal.stop_px if signal.stop_px > ZERO else None,
                order_type=signal.order_type.value,
                tif=signal.tif.value,
                reduce_only=True,
                filter_version=flt_ver,
                term_basis=term_basis,
                admission_status=AdmissionStatus.ADMITTED.value,
                reject_code=None,
            )
            order = ManagedOrder(
                client_order_id=coid,
                intent_id=resolved_intent,
                pair_id=resolved_pair,
                signal_id=signal.signal_id,
                symbol=signal.symbol,
                side=signal.side,
                intent_kind=signal.intent_kind,
                order_type=signal.order_type,
                tif=signal.tif,
                child_seq=child_seq,
                original_qty=qty,
                remaining_qty=qty,
                cumulative_filled_qty=ZERO,
                order_px=order_px if order_px is not None else ref_px,
                stop_px=signal.stop_px if signal.stop_px > ZERO else None,
                reference_px=ref_px,
                unit_risk=ZERO,
                post_only=(
                    signal.order_type == OrderType.LIMIT_POST_ONLY or signal.tif == TimeInForce.GTX
                ),
                reduce_only=True,
                sleeve=signal.sleeve,
                ttl_ms=signal.ttl_ms,
                state=OrderState.CREATED,
                fallback_reason=fallback_reason,
                replaces_order_id=replaces_order_id,
                reserved_ns=now_ns,
                reserved_connection_epoch=self.connection_epoch,
            )
            self._commit_admitted_order(intent_event=ro_intent, order=order, now_ns=now_ns)
            req = SinkOrderRequest(
                intent_id=resolved_intent,
                pair_id=resolved_pair,
                client_order_id=coid,
                symbol=signal.symbol,
                side=signal.side,
                intent_kind=signal.intent_kind,
                order_type=signal.order_type,
                tif=signal.tif,
                qty=qty,
                price=order.order_px,
                stop_price=order.stop_px,
                reduce_only=True,
                post_only=order.post_only,
                submit_ns=now_ns,
                ttl_ms=signal.ttl_ms,
                replaces_order_id=replaces_order_id,
            )
            return OrderAdmissionResult(
                admitted=True,
                reject_code=None,
                intent_id=resolved_intent,
                client_order_id=coid,
                order_request=req,
                sizing=None,
                detail="ADMITTED_REDUCE_ONLY",
            )

        # --- ENTRY Admission Guards (EXEC-05, EXEC-07, P0-03, Spec 3.4 & 3.5) ---
        if self.has_uncovered_protection():
            return _reject(
                RejectCode.PROTECTION_UNCONFIRMED,
                f"EXEC-05: Uncovered protection qty={self.total_uncovered_protection_qty()} blocks new entries",
            )
        if (
            self.account_state not in {AccountState.READY, AccountState.ACTIVE}
            or not self.connection_known
            or self.unresolved_reconciliation
            or self.has_submit_unknown_orders()
            or self.has_active_risk_locks()
            or bool(self.sticky_halt_reasons)
        ):
            return _reject(
                RejectCode.STATE_BLOCKED,
                f"EXEC-07: Entry blocked (state={self.account_state.value}, "
                f"conn_known={self.connection_known}, unres_recon={self.unresolved_reconciliation}, "
                f"unknown_orders={len(self.submit_unknown_order_ids())}, "
                f"risk_locks={sorted(self.active_risk_locks)})",
            )

        held_a, held_gross, held_notional, held_margin = self.held_exposures()
        pend_a, pend_gross, pend_notional, pend_margin = self.pending_entry_reservations()
        sizing = evaluate_order_sizing(
            symbol=signal.symbol,
            side=signal.side,
            nav=nav,
            reference_px=ref_px,
            mark_px=eff_mark,
            stop_px=signal.stop_px,
            requested_risk_usdt=req_risk,
            granted_risk_usdt=grant_risk,
            filter_spec=filter_spec,
            target_qty=signal.target_qty,
            order_px=order_px,
            constraints=SizingConstraints(
                sleeve=signal.sleeve,
                held_sleeve_a_risk_usdt=held_a,
                pending_sleeve_a_risk_usdt=pend_a,
                held_gross_risk_usdt=held_gross,
                pending_gross_risk_usdt=pend_gross,
                sleeve_a_gross_cap_fraction=self.config.sleeve_a_gross_cap_fraction,
                combined_ab_gross_cap_fraction=self.config.combined_ab_gross_cap_fraction,
                held_notional_usdt=held_notional,
                pending_notional_usdt=pend_notional,
                max_gross_leverage=self.config.max_gross_leverage,
                held_margin_used_usdt=held_margin,
                pending_margin_reserved_usdt=pend_margin,
                initial_margin_rate=self.config.initial_margin_rate,
                entry_impact_bps=entry_impact_bps,
                entry_fee_bps=entry_fee_bps,
                max_lot_distortion=self.config.max_lot_distortion,
                quantize_stop=quantize_stop,
            ),
        )
        if sizing.admission_status != AdmissionStatus.ADMITTED:
            assert sizing.reject_code is not None
            return _reject(sizing.reject_code, sizing.detail, sizing=sizing)

        coid = make_client_order_id(
            signal.strategy_hash,
            signal.signal_id,
            self.config.sink,
            signal.intent_kind,
            child_seq,
        )
        if coid in self.orders:
            raise StateMachineViolationError(
                f"EXEC-01: Duplicate client_order_id {coid}; retries reuse existing order, "
                "replacements must increment child_seq"
            )

        # EXEC-02 / P0-01: Atomically persist intent + risk reservation BEFORE submit
        entry_intent = IntentEvent(
            run_id=self.config.run_id,
            strategy_hash=signal.strategy_hash,
            config_hash=self.config.config_hash,
            signal_id=signal.signal_id,
            pair_id=resolved_pair,
            parent_intent_id=signal.parent_intent_id,
            intent_id=resolved_intent,
            sink=self.config.sink.value,
            symbol=signal.symbol,
            side=signal.side,
            intent_kind=signal.intent_kind.value,
            origin_ms=signal.origin_ms,
            decision_ns=signal.decision_ns or now_ns,
            feature_asof_ms=signal.feature_asof_ms or signal.origin_ms,
            decision_bid=signal.decision_bid,
            decision_ask=signal.decision_ask,
            decision_mid=signal.decision_mid,
            decision_mark=eff_mark,
            pre_nav=nav,
            requested_risk=req_risk,
            granted_risk=grant_risk,
            raw_qty=sizing.raw_qty,
            rounded_qty=sizing.rounded_qty,
            expected_notional=sizing.expected_notional,
            stop_px=sizing.stop_px,
            order_type=signal.order_type.value,
            tif=signal.tif.value,
            reduce_only=False,
            filter_version=sizing.filter_version,
            term_basis=sizing.term_basis.value,
            admission_status=AdmissionStatus.ADMITTED.value,
            reject_code=None,
        )

        order = ManagedOrder(
            client_order_id=coid,
            intent_id=resolved_intent,
            pair_id=resolved_pair,
            signal_id=signal.signal_id,
            symbol=signal.symbol,
            side=signal.side,
            intent_kind=signal.intent_kind,
            order_type=signal.order_type,
            tif=signal.tif,
            child_seq=child_seq,
            original_qty=sizing.rounded_qty,
            remaining_qty=sizing.rounded_qty,
            cumulative_filled_qty=ZERO,
            order_px=order_px if order_px is not None else ref_px,
            stop_px=sizing.stop_px,
            reference_px=ref_px,
            unit_risk=sizing.unit_risk,
            post_only=(
                signal.order_type == OrderType.LIMIT_POST_ONLY or signal.tif == TimeInForce.GTX
            ),
            reduce_only=False,
            sleeve=signal.sleeve,
            ttl_ms=signal.ttl_ms,
            state=OrderState.CREATED,
            fallback_reason=fallback_reason,
            replaces_order_id=replaces_order_id,
            reserved_ns=now_ns,
            reserved_connection_epoch=self.connection_epoch,
        )
        self._commit_admitted_order(intent_event=entry_intent, order=order, now_ns=now_ns)

        req = SinkOrderRequest(
            intent_id=resolved_intent,
            pair_id=resolved_pair,
            client_order_id=coid,
            symbol=signal.symbol,
            side=signal.side,
            intent_kind=signal.intent_kind,
            order_type=signal.order_type,
            tif=signal.tif,
            qty=sizing.rounded_qty,
            price=order.order_px,
            stop_price=sizing.stop_px,
            reduce_only=False,
            post_only=order.post_only,
            submit_ns=now_ns,
            ttl_ms=signal.ttl_ms,
            replaces_order_id=replaces_order_id,
        )
        return OrderAdmissionResult(
            admitted=True,
            reject_code=None,
            intent_id=resolved_intent,
            client_order_id=coid,
            order_request=req,
            sizing=sizing,
            detail="ADMITTED_RESERVED",
        )

    # --- Order Submit, Retry, Unknown, ACK, Cancel, Fill, Reject ---

    @exact_decimal
    def validate_order_submission(
        self,
        client_order_id: str,
        *,
        submit_ns: int,
        is_retry: bool = False,
    ) -> tuple[bool, str]:
        """P0-04: Re-validate connectivity, account state, risk locks, protection & reservation before submit."""
        validate_utc_ns(submit_ns, name="submit_ns")
        if self.ledger.persistence_uncertain:
            self._fail_closed_on_persistence_uncertainty(now_ns=submit_ns)
            return (
                False,
                "P0-01: Ledger persistence uncertain; submission blocked (HALTED)",
            )
        order = self.orders.get(client_order_id)
        if order is None:
            return False, f"EXEC-02: Cannot submit unpersisted order {client_order_id!r}"
        if order.state == OrderState.SUBMIT_UNKNOWN:
            return (
                False,
                (
                    f"SUBMIT_UNKNOWN order {client_order_id} must NEVER be auto-resent as failed; "
                    "reconcile against observed account state first"
                ),
            )
        if order.state != OrderState.RESERVED:
            return (
                False,
                (
                    f"EXEC-02: Order {client_order_id} must be RESERVED before submit, "
                    f"found {order.state.value}"
                ),
            )
        intent = self.ledger.get_intent(order.intent_id)
        if intent is None or intent.admission_status != AdmissionStatus.ADMITTED.value:
            return (
                False,
                f"EXEC-02: Intent {order.intent_id} was not persisted/admitted prior to submit",
            )
        if order.reservation_invalidated:
            return (
                False,
                (
                    f"P0-04: Reservation invalidated for {client_order_id} "
                    f"(reason={order.reservation_invalidated_reason})"
                ),
            )
        if order.remaining_qty <= ZERO or order.remaining_qty != order.original_qty:
            return (
                False,
                (
                    f"P0-04: Invalid reservation qty for {client_order_id} "
                    f"(rem={order.remaining_qty}, orig={order.original_qty})"
                ),
            )
        if order.reserved_ns > 0 and submit_ns < order.reserved_ns:
            return (
                False,
                f"P0-04: submit_ns ({submit_ns}) precedes reserved_ns ({order.reserved_ns})",
            )
        if not self.connection_known:
            return (
                False,
                (
                    f"P0-04: Submission blocked while connection_known=False "
                    f"(state={self.account_state.value})"
                ),
            )
        if order.reserved_connection_epoch != self.connection_epoch:
            return (
                False,
                (
                    f"P0-04: Stale reservation from connection_epoch={order.reserved_connection_epoch} "
                    f"!= current epoch={self.connection_epoch}"
                ),
            )
        if self.sticky_halt_reasons or self.account_state in {
            AccountState.DISABLED,
            AccountState.HALTED,
            AccountState.BOOTSTRAP,
            AccountState.RECONCILING,
            AccountState.RECOVERY_REQUIRED,
        }:
            return (
                False,
                (
                    f"P0-04: Account state {self.account_state.value} "
                    f"(sticky_halts={sorted(self.sticky_halt_reasons)}) blocks submission"
                ),
            )

        if order.reduce_only and order.intent_kind in REDUCE_ONLY_INTENT_KINDS:
            if self.account_state not in {
                AccountState.READY,
                AccountState.ACTIVE,
                AccountState.DEGRADED,
                AccountState.REDUCE_ONLY,
            }:
                return (
                    False,
                    f"P0-04: Reduce-only submit blocked in state {self.account_state.value}",
                )
            pos = self.positions.get(order.symbol, ZERO)
            if pos == ZERO:
                return (
                    False,
                    f"P0-04: Reduce-only order {client_order_id} invalid on flat symbol {order.symbol}",
                )
            expected_side = -1 if pos > ZERO else 1
            if order.side != expected_side or order.original_qty > abs(pos):
                return (
                    False,
                    f"P0-04: Reduce-only order {client_order_id} side/qty would flip position {pos}",
                )
            if order.intent_kind == IntentKind.PROTECTIVE_STOP:
                prot_ok, _, prot_detail = self._validate_protective_stop_spec(
                    symbol=order.symbol,
                    order_symbol=order.symbol,
                    side=order.side,
                    intent_kind=order.intent_kind,
                    order_type=order.order_type,
                    reduce_only=order.reduce_only,
                    stop_px=order.stop_px,
                    original_qty=order.original_qty,
                    cumulative_filled_qty=order.cumulative_filled_qty,
                    remaining_qty=order.remaining_qty,
                    pos_qty=pos,
                    require_active_state=False,
                )
                if not prot_ok:
                    return False, prot_detail
                if order.replaces_order_id is not None:
                    other_cov = self.confirmed_protection_qty(
                        order.symbol, exclude_order_id=order.replaces_order_id
                    )
                    if other_cov + order.remaining_qty < abs(pos):
                        return (
                            False,
                            (
                                f"P0-02: Replacement protective stop {client_order_id} does not cover "
                                f"|position|={abs(pos)} (other={other_cov}, rem={order.remaining_qty})"
                            ),
                        )
            return True, "OK_REDUCE_ONLY"

        # New-risk (ENTRY) submit-phase re-validation
        if self.account_state not in {AccountState.READY, AccountState.ACTIVE}:
            return (
                False,
                f"P0-04: New-risk submission blocked in account state {self.account_state.value}",
            )
        if self.unresolved_reconciliation or self.has_submit_unknown_orders():
            return (
                False,
                (
                    f"P0-04: Unresolved reconciliation or SUBMIT_UNKNOWN orders block submission "
                    f"(unres={self.unresolved_reconciliation}, unknown={len(self.submit_unknown_order_ids())})"
                ),
            )
        if self.has_active_risk_locks():
            return (
                False,
                f"P0-04: Active risk locks {sorted(self.active_risk_locks)} block new-risk submission",
            )
        if self.has_uncovered_protection():
            return (
                False,
                (
                    f"P0-04: Uncovered protection qty={self.total_uncovered_protection_qty()} "
                    "blocks new-risk submission"
                ),
            )
        if (
            order.ttl_ms is not None
            and order.reserved_ns > 0
            and submit_ns > order.reserved_ns + order.ttl_ms * NS_PER_MS
        ):
            return (
                False,
                (
                    f"P0-04: Reservation TTL expired for {client_order_id} "
                    f"(submit_ns={submit_ns} > reserved_ns+ttl={order.reserved_ns + order.ttl_ms * NS_PER_MS})"
                ),
            )

        # Re-verify live portfolio caps including this reserved order
        nav = self.marked_nav()
        if nav <= ZERO:
            return False, f"P0-04: Non-positive NAV={nav} blocks submission"
        held_a, held_gross, held_notional, held_margin = self.held_exposures()
        pend_a, pend_gross, pend_notional, pend_margin = self.pending_entry_reservations()
        if (
            order.sleeve == "A"
            and (held_a + pend_a) > nav * self.config.sleeve_a_gross_cap_fraction
        ):
            return (
                False,
                (
                    f"P0-04: Sleeve A risk {held_a + pend_a} exceeds live cap "
                    f"{nav * self.config.sleeve_a_gross_cap_fraction}"
                ),
            )
        if (held_gross + pend_gross) > nav * self.config.combined_ab_gross_cap_fraction:
            return (
                False,
                (
                    f"P0-04: Combined A+B risk {held_gross + pend_gross} exceeds live cap "
                    f"{nav * self.config.combined_ab_gross_cap_fraction}"
                ),
            )
        if (held_notional + pend_notional) / nav > self.config.max_gross_leverage:
            return (
                False,
                (
                    f"P0-04: Projected gross leverage {(held_notional + pend_notional) / nav} "
                    f"exceeds cap {self.config.max_gross_leverage}"
                ),
            )
        if (held_margin + pend_margin) > nav:
            return (
                False,
                f"P0-04: Margin used+reserved {held_margin + pend_margin} exceeds NAV {nav}",
            )

        return True, "OK"

    def mark_submitted(
        self,
        client_order_id: str,
        *,
        submit_ns: int,
        is_retry: bool = False,
    ) -> OrderEvent:
        """Record order submission after full P0-04 submit-phase risk & connectivity validation."""
        ok, reason = self.validate_order_submission(
            client_order_id, submit_ns=submit_ns, is_retry=is_retry
        )
        if not ok:
            raise StateMachineViolationError(reason)
        order = self.orders[client_order_id]
        prev_retry = order.retry_count
        prev_submit_ns = order.submit_ns
        if is_retry:
            order.retry_count += 1
        order.submit_ns = submit_ns
        try:
            return self._transition_order(
                order,
                OrderState.RESERVED,
                event_type="SUBMIT_RETRY" if is_retry else "SUBMIT_SENT",
                local_utc_ns=submit_ns,
            )
        except Exception:
            order.retry_count = prev_retry
            order.submit_ns = prev_submit_ns
            if self.ledger.persistence_uncertain:
                order.reservation_invalidated = True
                order.reservation_invalidated_reason = "PERSISTENCE_DURABILITY_FAILURE"
            raise

    def on_submit_unknown(
        self,
        client_order_id: str,
        *,
        event_ns: int,
        reason: str = "SUBMIT_ACK_TIMEOUT",
    ) -> OrderEvent:
        """Enter true ``SUBMIT_UNKNOWN`` state and block new risk (``RECOVERY_REQUIRED``)."""
        validate_utc_ns(event_ns, name="event_ns")
        order = self.orders.get(client_order_id)
        if order is None:
            raise StateMachineViolationError(f"Unknown client_order_id: {client_order_id!r}")
        order.fallback_reason = reason
        ev = self._transition_order(
            order,
            OrderState.SUBMIT_UNKNOWN,
            event_type="SUBMIT_UNKNOWN",
            local_utc_ns=event_ns,
        )
        self.unresolved_reconciliation = True
        self._invalidate_unsubmitted_entry_reservations(reason=f"SUBMIT_UNKNOWN:{reason}")
        if self.account_state != AccountState.HALTED:
            self._transition_account(
                AccountState.RECOVERY_REQUIRED, reason=f"SUBMIT_UNKNOWN:{reason}"
            )
        self.kill_switch_events.append(
            {
                "kind": "SUBMIT_UNKNOWN",
                "client_order_id": client_order_id,
                "event_ns": event_ns,
                "reason": reason,
                "account_state": self.account_state.value,
            }
        )
        return ev

    def on_order_ack(
        self,
        client_order_id: str,
        *,
        ack_ns: int,
        exchange_event_ns: int,
        receive_ns: int | None = None,
        processing_ns: int | None = None,
    ) -> OrderEvent:
        """Process ACK idempotently (duplicate ACKs do not corrupt state)."""
        validate_utc_ns(ack_ns, name="ack_ns")
        validate_utc_ns(exchange_event_ns, name="exchange_event_ns")
        order = self.orders.get(client_order_id)
        if order is None:
            raise StateMachineViolationError(f"Unknown client_order_id on ACK: {client_order_id!r}")

        recv_ns = receive_ns if receive_ns is not None else ack_ns
        # Idempotent duplicate ACK handling
        if order.state in {
            OrderState.ACKNOWLEDGED,
            OrderState.PARTIAL,
            OrderState.FILLED,
            OrderState.CANCEL_PENDING,
            OrderState.CANCELED,
            OrderState.REJECTED,
            OrderState.EXPIRED,
        }:
            self.duplicate_acks_ignored += 1
            return self._transition_order(
                order,
                order.state,
                event_type="DUPLICATE_ACK",
                local_utc_ns=ack_ns,
                exchange_event_ns=exchange_event_ns,
                receive_ns=recv_ns,
                processing_ns=processing_ns,
            )

        prev_ack_ns = order.ack_ns
        order.ack_ns = ack_ns
        try:
            ev = self._transition_order(
                order,
                OrderState.ACKNOWLEDGED,
                event_type="ACK",
                local_utc_ns=ack_ns,
                exchange_event_ns=exchange_event_ns,
                receive_ns=recv_ns,
                processing_ns=processing_ns,
            )
        except Exception:
            order.ack_ns = prev_ack_ns
            raise
        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
            prot_ok, _, _ = self._validate_protective_stop_spec(
                symbol=order.symbol,
                order_symbol=order.symbol,
                side=order.side,
                intent_kind=order.intent_kind,
                order_type=order.order_type,
                reduce_only=order.reduce_only,
                stop_px=order.stop_px,
                original_qty=order.original_qty,
                cumulative_filled_qty=order.cumulative_filled_qty,
                remaining_qty=order.remaining_qty,
                order_state=order.state,
                require_active_state=True,
            )
            if prot_ok:
                prot_list = self.active_protection_by_symbol.setdefault(order.symbol, [])
                if client_order_id not in prot_list:
                    prot_list.append(client_order_id)
        if self.account_state == AccountState.READY:
            self._transition_account(AccountState.ACTIVE, reason="WORKING_ORDER_ACKNOWLEDGED")
        return ev

    def on_order_reject(
        self,
        client_order_id: str,
        *,
        event_ns: int,
        reason: str,
        exchange_event_ns: int | None = None,
        receive_ns: int | None = None,
        processing_ns: int | None = None,
    ) -> OrderEvent:
        """Process order rejection; protective rejection triggers EXEC-05 REDUCE_ONLY + emergency reduce."""
        validate_utc_ns(event_ns, name="event_ns")
        order = self.orders.get(client_order_id)
        if order is None:
            raise StateMachineViolationError(
                f"Unknown client_order_id on reject: {client_order_id!r}"
            )
        prev_reason = order.fallback_reason
        order.fallback_reason = reason
        try:
            ev = self._transition_order(
                order,
                OrderState.REJECTED,
                event_type="REJECTED",
                local_utc_ns=event_ns,
                exchange_event_ns=exchange_event_ns,
                receive_ns=receive_ns,
                processing_ns=processing_ns,
            )
        except Exception:
            order.fallback_reason = prev_reason
            raise
        # EXEC-05: Protective stop placement/update failure -> preserve existing active stop,
        # enter REDUCE_ONLY, and emit emergency reduce intent for uncovered qty!
        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
            uncovered = self.uncovered_protection_qty(order.symbol)
            if uncovered > ZERO:
                self._invalidate_unsubmitted_entry_reservations(
                    reason=f"PROTECTION_UPDATE_FAILURE:{reason}"
                )
                if self.account_state not in {AccountState.HALTED, AccountState.REDUCE_ONLY}:
                    self._transition_account(
                        AccountState.REDUCE_ONLY,
                        reason=f"PROTECTION_UPDATE_FAILURE:{reason}",
                    )
                pos = self.positions.get(order.symbol, ZERO)
                reduce_side = -1 if pos > ZERO else 1
                self.emergency_intents.append(
                    {
                        "kind": IntentKind.EMERGENCY_REDUCE.value,
                        "symbol": order.symbol,
                        "side": reduce_side,
                        "qty": str(uncovered),
                        "reduce_only": True,
                        "reason": f"PROTECTION_UPDATE_FAILURE:{reason}",
                        "event_ns": event_ns,
                        "preserved_active_stops": list(
                            self.active_protection_by_symbol.get(order.symbol, [])
                        ),
                    }
                )
                self.kill_switch_events.append(
                    {
                        "kind": "PROTECTION_UPDATE_FAILURE",
                        "symbol": order.symbol,
                        "uncovered_qty": str(uncovered),
                        "event_ns": event_ns,
                        "account_state": self.account_state.value,
                    }
                )
        return ev

    def request_cancel(
        self,
        client_order_id: str,
        *,
        cancel_request_ns: int,
    ) -> OrderEvent:
        """Transition working order to ``CANCEL_PENDING`` (EXEC-04 retains full remaining reservation).

        EXEC-05: Forbids canceling an active protective stop if doing so would leave any naked gap.
        """
        validate_utc_ns(cancel_request_ns, name="cancel_request_ns")
        order = self.orders.get(client_order_id)
        if order is None:
            raise StateMachineViolationError(
                f"Unknown client_order_id on cancel: {client_order_id!r}"
            )
        if order.state in TERMINAL_ORDER_STATES:
            raise StateMachineViolationError(
                f"Cannot cancel terminal order {client_order_id} in state {order.state.value}"
            )
        if order.state == OrderState.CANCEL_PENDING:
            return self._transition_order(
                order,
                OrderState.CANCEL_PENDING,
                event_type="DUPLICATE_CANCEL_REQUEST",
                local_utc_ns=cancel_request_ns,
            )

        # EXEC-05 / P0-02 NO-NAKED-GAP INVARIANT: Never cancel active protection before a VALID
        # replacement covering the authorized trigger and full residual is active.
        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
            pos_abs = abs(self.positions.get(order.symbol, ZERO))
            if pos_abs > ZERO:
                other_covered = self.confirmed_protection_qty(
                    order.symbol, exclude_order_id=client_order_id
                )
                if other_covered < pos_abs:
                    raise StateMachineViolationError(
                        f"EXEC-05: Refused canceling active protective stop {client_order_id} "
                        f"on {order.symbol} (pos={pos_abs}, other_valid_coverage={other_covered}); "
                        "valid replacement stop covering authorized trigger & residual must be ACKNOWLEDGED first"
                    )

        prev_cancel_req_ns = order.cancel_request_ns
        order.cancel_request_ns = cancel_request_ns
        try:
            return self._transition_order(
                order,
                OrderState.CANCEL_PENDING,
                event_type="CANCEL_REQUEST",
                local_utc_ns=cancel_request_ns,
            )
        except Exception:
            order.cancel_request_ns = prev_cancel_req_ns
            raise

    def on_cancel_ack(
        self,
        client_order_id: str,
        *,
        cancel_ack_ns: int,
        exchange_event_ns: int,
        expired: bool = False,
        receive_ns: int | None = None,
        processing_ns: int | None = None,
    ) -> OrderEvent:
        """Confirm cancel/expiry, releasing only the unfilled remainder reservation (EXEC-04)."""
        validate_utc_ns(cancel_ack_ns, name="cancel_ack_ns")
        validate_utc_ns(exchange_event_ns, name="exchange_event_ns")
        order = self.orders.get(client_order_id)
        if order is None:
            raise StateMachineViolationError(
                f"Unknown client_order_id on cancel ACK: {client_order_id!r}"
            )

        if order.state in TERMINAL_ORDER_STATES:
            # Already filled (cancel lost race to fill) or already canceled (duplicate ACK)
            self.duplicate_acks_ignored += 1
            return self._transition_order(
                order,
                order.state,
                event_type="DUPLICATE_CANCEL_ACK",
                local_utc_ns=cancel_ack_ns,
                exchange_event_ns=exchange_event_ns,
                receive_ns=receive_ns,
                processing_ns=processing_ns,
            )

        prev_cancel_ack_ns = order.cancel_ack_ns
        order.cancel_ack_ns = cancel_ack_ns
        target = OrderState.EXPIRED if expired else OrderState.CANCELED
        try:
            ev = self._transition_order(
                order,
                target,
                event_type="EXPIRED" if expired else "CANCEL_ACK",
                local_utc_ns=cancel_ack_ns,
                exchange_event_ns=exchange_event_ns,
                receive_ns=receive_ns,
                processing_ns=processing_ns,
            )
        except Exception:
            order.cancel_ack_ns = prev_cancel_ack_ns
            raise
        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
            prot_list = self.active_protection_by_symbol.get(order.symbol, [])
            if client_order_id in prot_list:
                prot_list.remove(client_order_id)
        return ev

    @exact_decimal
    def on_fill(
        self,
        fill: ObservedFillRecord,
        *,
        protective_gap_bps: Decimal | None = None,
        receive_ns: int | None = None,
        processing_ns: int | None = None,
    ) -> FillBookingResult:
        """Book a fill atomically & idempotently (P0-01 / EXEC-03 / EXEC-05 / EXEC-06 / P1-02).

        All identity, quantity, reduce-only, timestamp, and state-legality validations execute
        BEFORE any mutation to cash, positions, orders, or the append-only ledger.
        Legitimate out-of-order fills (fill-before-ACK on submitted RESERVED / SUBMIT_UNKNOWN
        orders, and late fills after CANCELED / EXPIRED) are handled idempotently and atomically.
        """
        if not isinstance(fill.fill_id, str) or not fill.fill_id:
            raise ExecLabError("FillEvent fill_id must be non-empty")

        order = self.orders.get(fill.client_order_id)
        if order is None:
            raise StateMachineViolationError(
                f"Unknown client_order_id on fill {fill.fill_id}: {fill.client_order_id!r}"
            )

        # EXEC-03: Idempotent duplicate fill arrival (never double-book or mutate NAV)
        if fill.fill_id in self.ledger.seen_fill_ids:
            self.duplicate_fills_ignored += 1
            rem_pos = self.positions.get(order.symbol, ZERO)
            cov = self.confirmed_protection_qty(order.symbol)
            return FillBookingResult(
                booked=False,
                duplicate=True,
                fill_id=fill.fill_id,
                symbol=order.symbol,
                remaining_position_qty=rem_pos,
                protection_covered_qty=cov,
                uncovered_protection_qty=self.uncovered_protection_qty(order.symbol),
                order_state=order.state,
                account_state=self.account_state,
            )

        # --- Phase 1: Full pre-mutation validation (ZERO state mutated on any failure) ---
        if fill.symbol != order.symbol:
            raise StateMachineViolationError(
                f"Fill {fill.fill_id} symbol mismatch for {order.client_order_id}: "
                f"fill.symbol={fill.symbol!r} != order.symbol={order.symbol!r}"
            )
        if fill.side != order.side:
            raise StateMachineViolationError(
                f"Fill {fill.fill_id} side mismatch for {order.client_order_id}: "
                f"fill.side={fill.side!r} != order.side={order.side!r}"
            )
        if fill.aggressor_side not in (-1, 0, 1):
            raise ExecLabError(
                f"Invalid aggressor_side on fill {fill.fill_id}: {fill.aggressor_side!r}"
            )

        exch_ns = (
            validate_utc_ns(fill.exchange_event_ns, name="exchange_event_ns")
            if fill.exchange_event_ns is not None
            else validate_utc_ns(fill.fill_ns, name="fill_ns")
        )
        raw_recv_ns = (
            receive_ns
            if receive_ns is not None
            else (fill.receive_ns if fill.receive_ns is not None else fill.fill_ns)
        )
        recv_ns = validate_utc_ns(raw_recv_ns, name="receive_ns")
        proc_ns = self._resolve_processing_ns(
            recv_ns,
            receive_ns=recv_ns,
            explicit_processing_ns=processing_ns,
            advance=False,
        )

        fill_qty = parse_decimal(fill.fill_qty, name="fill_qty")
        fill_px = parse_decimal(fill.fill_px, name="fill_px")
        fee_usdt = parse_decimal(fill.fee_usdt, name="fee_usdt")
        fee_amount = parse_decimal(fill.fee_amount, name="fee_amount")
        arrival_mid = parse_decimal(fill.arrival_mid, name="arrival_mid")
        ref_px = parse_decimal(
            fill.reference_px if fill.reference_px is not None else order.reference_px,
            name="reference_px",
        )
        if fill_qty <= ZERO or fill_px <= ZERO or arrival_mid <= ZERO or ref_px <= ZERO:
            raise ExecLabError(
                "Fill qty, fill_px, arrival_mid, and reference_px must be strictly positive"
            )

        # Classify order state legality BEFORE mutating anything
        if order.state in {
            OrderState.ACKNOWLEDGED,
            OrderState.PARTIAL,
            OrderState.CANCEL_PENDING,
            OrderState.SUBMIT_UNKNOWN,
        }:
            fill_path = "NORMAL"
        elif order.state == OrderState.RESERVED and order.submit_ns is not None:
            fill_path = "FILL_BEFORE_ACK"
        elif order.state in {OrderState.CANCELED, OrderState.EXPIRED}:
            fill_path = "LATE_FILL_AFTER_CANCEL"
        else:
            raise StateMachineViolationError(
                f"Illegal order state for fill {fill.fill_id} on {order.client_order_id}: "
                f"{order.state.value} (submit_ns={order.submit_ns})"
            )

        if fill_qty > order.remaining_qty:
            self._trigger_halt(
                reason="OVERFILL_OR_UNCONFIRMABLE_RESIDUAL",
                now_ns=proc_ns,
                detail=f"Fill {fill.fill_id} qty={fill_qty} exceeds remaining_qty={order.remaining_qty}",
            )
            raise StateMachineViolationError(
                f"Overfill detected for {order.client_order_id}: {fill_qty} > {order.remaining_qty}"
            )

        prev_pos = self.positions.get(order.symbol, ZERO)
        signed_delta = Decimal(order.side) * fill_qty
        new_pos = prev_pos + signed_delta

        # EXEC-06: Reduce-only order can NEVER flip position sign
        if order.reduce_only and (
            prev_pos == ZERO
            or (prev_pos > ZERO and new_pos < ZERO)
            or (prev_pos < ZERO and new_pos > ZERO)
        ):
            self._trigger_halt(
                reason="REDUCE_ONLY_POSITION_FLIP",
                now_ns=proc_ns,
                detail=f"EXEC-06: Reduce-only fill {fill.fill_id} flipped {order.symbol} from {prev_pos} to {new_pos}",
            )
            raise StateMachineViolationError(
                f"EXEC-06: Reduce-only fill {fill.fill_id} would flip {order.symbol} "
                f"from {prev_pos} to {new_pos}"
            )

        # --- Phase 2: Pre-compute next state & pre-construct ALL immutable ledger events ---
        new_cum = order.cumulative_filled_qty + fill_qty
        new_rem = order.remaining_qty - fill_qty
        new_ack_ns = (
            order.ack_ns
            if order.ack_ns is not None
            else (proc_ns if fill_path == "FILL_BEFORE_ACK" else None)
        )
        if fill_path == "LATE_FILL_AFTER_CANCEL":
            next_order_state = order.state
            fill_event_type = "LATE_FILL_AFTER_CANCEL"
        else:
            next_order_state = OrderState.FILLED if new_rem == ZERO else OrderState.PARTIAL
            fill_event_type = "FILLED" if next_order_state == OrderState.FILLED else "PARTIAL_FILL"

        # Compute post-fill confirmed protection coverage via unified validator without mutating live state yet
        sim_prot_list = list(self.active_protection_by_symbol.get(order.symbol, []))
        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
            if (
                next_order_state in {OrderState.ACKNOWLEDGED, OrderState.PARTIAL}
                and order.client_order_id not in sim_prot_list
            ):
                sim_prot_list.append(order.client_order_id)
            elif next_order_state == OrderState.FILLED and order.client_order_id in sim_prot_list:
                sim_prot_list.remove(order.client_order_id)

        sim_cov_qty = ZERO
        if new_pos != ZERO:
            next_auth_stop = (
                order.stop_px
                if (order.intent_kind == IntentKind.ENTRY and order.stop_px is not None)
                else self.position_stop_px.get(order.symbol)
            )
            for coid in sim_prot_list:
                prot_ord = self.orders.get(coid)
                if prot_ord is None:
                    continue
                p_state = next_order_state if coid == order.client_order_id else prot_ord.state
                p_rem = new_rem if coid == order.client_order_id else prot_ord.remaining_qty
                p_cum = new_cum if coid == order.client_order_id else prot_ord.cumulative_filled_qty
                ok_cov, _, _ = self._validate_protective_stop_spec(
                    symbol=order.symbol,
                    order_symbol=prot_ord.symbol,
                    side=prot_ord.side,
                    intent_kind=prot_ord.intent_kind,
                    order_type=prot_ord.order_type,
                    reduce_only=prot_ord.reduce_only,
                    stop_px=prot_ord.stop_px,
                    original_qty=prot_ord.original_qty,
                    cumulative_filled_qty=p_cum,
                    remaining_qty=p_rem,
                    order_state=p_state,
                    pos_qty=new_pos,
                    authorized_stop_px=next_auth_stop,
                    use_explicit_authorized_stop=True,
                    require_active_state=True,
                )
                if ok_cov:
                    sim_cov_qty += p_rem

        slip_bps = compute_realized_slippage_bps(order.side, fill_px, ref_px)
        next_seq = self.ledger.next_order_event_seq(order.client_order_id)
        sim_counter = self._event_counter
        sim_mono = self._monotonic_ns

        def _alloc_eid(prefix: str) -> str:
            nonlocal sim_counter
            sim_counter += 1
            return f"{prefix}_{self.config.sink.value.lower()}_{sim_counter:06d}"

        def _alloc_mono() -> int:
            nonlocal sim_mono
            sim_mono += 1_000
            return sim_mono

        pending_order_events: list[OrderEvent] = []
        if fill_path == "FILL_BEFORE_ACK":
            pending_order_events.append(
                OrderEvent(
                    event_id=_alloc_eid("oe"),
                    intent_id=order.intent_id,
                    client_order_id=order.client_order_id,
                    child_seq=order.child_seq,
                    event_seq=next_seq,
                    event_type="OUT_OF_ORDER_IMPLICIT_ACK",
                    order_state=OrderState.ACKNOWLEDGED.value,
                    local_monotonic_ns=_alloc_mono(),
                    local_utc_ns=proc_ns,
                    exchange_event_ns=exch_ns,
                    submit_ns=order.submit_ns,
                    ack_ns=new_ack_ns,
                    cancel_request_ns=order.cancel_request_ns,
                    cancel_ack_ns=order.cancel_ack_ns,
                    order_px=order.order_px,
                    original_qty=order.original_qty,
                    remaining_qty=order.remaining_qty,
                    cumulative_filled_qty=order.cumulative_filled_qty,
                    post_only=order.post_only,
                    reduce_only=order.reduce_only,
                    ttl_ms=order.ttl_ms,
                    fallback_reason=order.fallback_reason,
                    retry_count=order.retry_count,
                    clock_uncertainty_ms=self.config.clock_uncertainty_ms,
                    connection_epoch=self.connection_epoch,
                    replaces_order_id=order.replaces_order_id,
                    receive_ns=recv_ns,
                    processing_ns=proc_ns,
                )
            )
            next_seq += 1

        pending_order_events.append(
            OrderEvent(
                event_id=_alloc_eid("oe"),
                intent_id=order.intent_id,
                client_order_id=order.client_order_id,
                child_seq=order.child_seq,
                event_seq=next_seq,
                event_type=fill_event_type,
                order_state=next_order_state.value,
                local_monotonic_ns=_alloc_mono(),
                local_utc_ns=proc_ns,
                exchange_event_ns=exch_ns,
                submit_ns=order.submit_ns,
                ack_ns=new_ack_ns,
                cancel_request_ns=order.cancel_request_ns,
                cancel_ack_ns=order.cancel_ack_ns,
                order_px=order.order_px,
                original_qty=order.original_qty,
                remaining_qty=new_rem,
                cumulative_filled_qty=new_cum,
                post_only=order.post_only,
                reduce_only=order.reduce_only,
                ttl_ms=order.ttl_ms,
                fallback_reason=order.fallback_reason,
                retry_count=order.retry_count,
                clock_uncertainty_ms=self.config.clock_uncertainty_ms,
                connection_epoch=self.connection_epoch,
                replaces_order_id=order.replaces_order_id,
                receive_ns=recv_ns,
                processing_ns=proc_ns,
            )
        )

        fill_event = FillEvent(
            fill_id=fill.fill_id,
            intent_id=order.intent_id,
            client_order_id=order.client_order_id,
            pair_id=order.pair_id,
            fill_ns=fill.fill_ns,
            fill_px=fill_px,
            fill_qty=fill_qty,
            aggressor_side=fill.aggressor_side,
            liquidity_role=fill.liquidity_role.value,
            fee_amount=fee_amount,
            fee_asset=fill.fee_asset,
            fee_usdt=fee_usdt,
            arrival_mid=arrival_mid,
            pre_fill_mid=fill.pre_fill_mid,
            bid_px=fill.bid_px,
            ask_px=fill.ask_px,
            bid_depth=fill.bid_depth,
            ask_depth=fill.ask_depth,
            reference_px=ref_px,
            shadow_fill_px=fill.shadow_fill_px,
            slippage_bps=slip_bps,
            protective_gap_bps=protective_gap_bps,
            remaining_position_qty=new_pos,
            protection_covered_qty=sim_cov_qty,
            exchange_event_ns=exch_ns,
            receive_ns=recv_ns,
            processing_ns=proc_ns,
        )

        # --- Phase 3: Atomic commit (ledger transaction first, then in-memory state) ---
        try:
            committed = self.ledger.append_fill_transaction(
                order_events=pending_order_events,
                fill_event=fill_event,
            )
        except Exception:
            self._fail_closed_on_persistence_uncertainty(now_ns=proc_ns)
            raise
        if not committed:
            self.duplicate_fills_ignored += 1
            return FillBookingResult(
                booked=False,
                duplicate=True,
                fill_id=fill.fill_id,
                symbol=order.symbol,
                remaining_position_qty=prev_pos,
                protection_covered_qty=self.confirmed_protection_qty(order.symbol),
                uncovered_protection_qty=self.uncovered_protection_qty(order.symbol),
                order_state=order.state,
                account_state=self.account_state,
            )

        self._event_counter = sim_counter
        self._monotonic_ns = sim_mono
        self._last_processing_ns = proc_ns

        order.ack_ns = new_ack_ns
        order.cumulative_filled_qty = new_cum
        order.remaining_qty = new_rem
        order.state = next_order_state

        self.positions[order.symbol] = new_pos
        self.last_marks.setdefault(order.symbol, fill_px)
        self.cash -= signed_delta * fill_px + fee_usdt
        self.total_signed_trade_cashflow -= signed_delta * fill_px
        self.total_fees_usdt += fee_usdt

        if order.intent_kind == IntentKind.ENTRY:
            self.position_unit_risk[order.symbol] = order.unit_risk
            if order.stop_px is not None:
                self.position_stop_px[order.symbol] = order.stop_px
            self.position_sleeve[order.symbol] = order.sleeve

        self.required_protection_qty[order.symbol] = abs(new_pos)
        if new_pos == ZERO:
            self.position_unit_risk.pop(order.symbol, None)
            self.position_stop_px.pop(order.symbol, None)

        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
            self.active_protection_by_symbol[order.symbol] = sim_prot_list

        if fill_path == "FILL_BEFORE_ACK" and self.account_state == AccountState.READY:
            self._transition_account(AccountState.ACTIVE, reason="OUT_OF_ORDER_FILL_ACTIVE")
        elif fill_path == "LATE_FILL_AFTER_CANCEL":
            self.unresolved_reconciliation = True
            self._invalidate_unsubmitted_entry_reservations(reason="LATE_FILL_AFTER_CANCEL")
            if self.account_state not in {
                AccountState.HALTED,
                AccountState.RECONCILING,
                AccountState.RECOVERY_REQUIRED,
            }:
                self._transition_account(
                    AccountState.RECOVERY_REQUIRED, reason="LATE_FILL_AFTER_CANCEL"
                )

        # --- Phase 4: Independent ledger conservation check ---
        self.verify_ledger_conservation(now_ns=proc_ns, halt_on_violation=True)

        cov_qty = self.confirmed_protection_qty(order.symbol)
        return FillBookingResult(
            booked=True,
            duplicate=False,
            fill_id=fill.fill_id,
            symbol=order.symbol,
            remaining_position_qty=new_pos,
            protection_covered_qty=cov_qty,
            uncovered_protection_qty=self.uncovered_protection_qty(order.symbol),
            order_state=order.state,
            account_state=self.account_state,
        )

    @exact_decimal
    def on_funding_settlement(self, record: ObservedFundingRecord) -> bool:
        """Apply idempotent causal funding settlement and record ``FundingEvent``."""
        expected = -record.signed_position_qty * record.mark_px * record.funding_rate
        delta = record.observed_funding - expected
        ev = FundingEvent(
            settlement_id=record.settlement_id,
            symbol=record.symbol,
            settlement_ns=record.settlement_ns,
            signed_position_qty=record.signed_position_qty,
            funding_rate=record.funding_rate,
            mark_px=record.mark_px,
            mark_available_ns=record.mark_available_ns,
            expected_funding=expected,
            observed_funding=record.observed_funding,
            funding_delta=delta,
        )
        try:
            inserted = self.ledger.append_funding(ev)
        except Exception:
            self._fail_closed_on_persistence_uncertainty(now_ns=record.settlement_ns)
            raise
        if not inserted:
            return False
        self.cash += record.observed_funding
        self.total_funding_usdt += record.observed_funding
        proc_ns = self._resolve_processing_ns(record.settlement_ns)
        self.verify_ledger_conservation(now_ns=proc_ns, halt_on_violation=True)
        return True

    # --- Kill Switches, Disconnect, Halt & UTC Midnight Rollover (Spec 3.4) ---

    def _trigger_halt(self, *, reason: str, now_ns: int, detail: str) -> None:
        validate_utc_ns(now_ns, name="now_ns")
        already_sticky = reason in self.sticky_halt_reasons
        self.sticky_halt_reasons.add(reason)
        self._invalidate_unsubmitted_entry_reservations(reason=f"HALTED:{reason}", all_intents=True)
        if self.account_state != AccountState.HALTED:
            self._transition_account(AccountState.HALTED, reason=reason)
        if not already_sticky and not self.ledger.persistence_uncertain:
            proc_ns = self._resolve_processing_ns(now_ns, advance=False)
            ev_id = self._peek_event_id("rsk")
            mono_ns = self._peek_monotonic_ns()
            try:
                self.ledger.append_risk_state(
                    RiskStateEvent(
                        event_id=ev_id,
                        event_ns=now_ns,
                        event_kind="STICKY_HALT_SET",
                        lock_name=reason,
                        reason=reason,
                        detail=detail,
                        day_start_nav=self.day_start_nav,
                        external_cashflows_total=self.external_cashflows_total,
                        external_cashflows_today=self.external_cashflows_today,
                        local_monotonic_ns=mono_ns,
                        processing_ns=proc_ns,
                        utc_day=self.last_utc_day,
                        connection_epoch=self.connection_epoch,
                    )
                )
            except Exception:
                self._fail_closed_on_persistence_uncertainty(now_ns=now_ns)
                raise
            self._event_counter += 1
            self._monotonic_ns = mono_ns
            self._last_processing_ns = proc_ns
        self.kill_switch_events.append(
            {
                "kind": "HALTED",
                "reason": reason,
                "detail": detail,
                "event_ns": now_ns,
                "account_state": self.account_state.value,
            }
        )

    def on_disconnect(self, *, event_ns: int, reason: str = "WS_DISCONNECT") -> None:
        """EXEC-07 / P0-04: Persist disconnect epoch & escalate in-flight unconfirmed orders to SUBMIT_UNKNOWN."""
        validate_utc_ns(event_ns, name="event_ns")
        proc_ns = self._resolve_processing_ns(event_ns, advance=False)
        next_epoch = self.connection_epoch + 1
        sim_counter = self._event_counter + 1
        sim_mono = self._monotonic_ns + 1_000
        ev_id = f"rsk_{self.config.sink.value.lower()}_{sim_counter:06d}"
        disc_event = RiskStateEvent(
            event_id=ev_id,
            event_ns=event_ns,
            event_kind="DISCONNECT",
            lock_name=reason,
            reason=reason,
            detail=f"connection_epoch={next_epoch}",
            day_start_nav=self.day_start_nav,
            external_cashflows_total=self.external_cashflows_total,
            external_cashflows_today=self.external_cashflows_today,
            local_monotonic_ns=sim_mono,
            processing_ns=proc_ns,
            utc_day=self.last_utc_day,
            connection_epoch=next_epoch,
        )

        inflight_orders: list[ManagedOrder] = [
            o
            for o in sorted(self.orders.values(), key=lambda x: x.client_order_id)
            if o.state == OrderState.RESERVED and o.submit_ns is not None
        ]
        inflight_events: list[OrderEvent] = []
        for ord_obj in inflight_orders:
            sim_counter += 1
            sim_mono += 1_000
            fb_reason = ord_obj.fallback_reason or f"DISCONNECT_IN_FLIGHT:{reason}"
            inflight_events.append(
                OrderEvent(
                    event_id=f"oe_{self.config.sink.value.lower()}_{sim_counter:06d}",
                    intent_id=ord_obj.intent_id,
                    client_order_id=ord_obj.client_order_id,
                    child_seq=ord_obj.child_seq,
                    event_seq=self.ledger.next_order_event_seq(ord_obj.client_order_id),
                    event_type="SUBMIT_UNKNOWN",
                    order_state=OrderState.SUBMIT_UNKNOWN.value,
                    local_monotonic_ns=sim_mono,
                    local_utc_ns=proc_ns,
                    exchange_event_ns=None,
                    submit_ns=ord_obj.submit_ns,
                    ack_ns=ord_obj.ack_ns,
                    cancel_request_ns=ord_obj.cancel_request_ns,
                    cancel_ack_ns=ord_obj.cancel_ack_ns,
                    order_px=ord_obj.order_px,
                    original_qty=ord_obj.original_qty,
                    remaining_qty=ord_obj.remaining_qty,
                    cumulative_filled_qty=ord_obj.cumulative_filled_qty,
                    post_only=ord_obj.post_only,
                    reduce_only=ord_obj.reduce_only,
                    ttl_ms=ord_obj.ttl_ms,
                    fallback_reason=fb_reason,
                    retry_count=ord_obj.retry_count,
                    clock_uncertainty_ms=self.config.clock_uncertainty_ms,
                    connection_epoch=next_epoch,
                    replaces_order_id=ord_obj.replaces_order_id,
                    receive_ns=event_ns,
                    processing_ns=proc_ns,
                )
            )

        try:
            self.ledger.append_disconnect_transaction(
                risk_event=disc_event,
                order_events=inflight_events,
            )
        except Exception:
            self._fail_closed_on_persistence_uncertainty(now_ns=event_ns)
            raise

        self._event_counter = sim_counter
        self._monotonic_ns = sim_mono
        self._last_processing_ns = proc_ns
        self.connection_known = False
        self.unresolved_reconciliation = True
        self.connection_epoch = next_epoch
        for ord_obj in inflight_orders:
            ord_obj.state = OrderState.SUBMIT_UNKNOWN
            if not ord_obj.fallback_reason:
                ord_obj.fallback_reason = f"DISCONNECT_IN_FLIGHT:{reason}"
        self._invalidate_unsubmitted_entry_reservations(
            reason=f"DISCONNECT:{reason}", all_intents=True
        )
        if self.account_state != AccountState.HALTED:
            self._transition_account(AccountState.RECOVERY_REQUIRED, reason=reason)
        self.kill_switch_events.append(
            {
                "kind": "DISCONNECT",
                "reason": reason,
                "connection_epoch": self.connection_epoch,
                "event_ns": event_ns,
                "account_state": self.account_state.value,
                "escalated_inflight_orders": [o.client_order_id for o in inflight_orders],
            }
        )

    def on_unconfirmable_residual(
        self,
        *,
        symbol: str,
        residual_qty: Decimal,
        event_ns: int,
    ) -> None:
        """Trigger sticky ``HALTED`` on unconfirmable residual quantity."""
        self._trigger_halt(
            reason="UNCONFIRMABLE_RESIDUAL",
            now_ns=event_ns,
            detail=f"Unconfirmable residual qty={residual_qty} on {symbol}",
        )

    def assert_duplicate_fill_no_nav_mutation(
        self,
        *,
        fill_id: str,
        pre_nav: Decimal,
        post_nav: Decimal,
        event_ns: int,
    ) -> bool:
        """Halt immediately if a duplicate fill ever mutated NAV."""
        if parse_decimal(pre_nav, name="pre_nav") != parse_decimal(post_nav, name="post_nav"):
            self._trigger_halt(
                reason="DUPLICATE_FILL_NAV_MUTATION",
                now_ns=event_ns,
                detail=f"Duplicate fill {fill_id} mutated NAV from {pre_nav} to {post_nav}",
            )
            return False
        return True

    @exact_decimal
    def evaluate_kill_switches(
        self,
        *,
        marks: Mapping[str, Decimal],
        now_ns: int,
    ) -> list[str]:
        """Evaluate all Spec 3.4 kill switches at ``now_ns`` against marked prices."""
        validate_utc_ns(now_ns, name="now_ns")
        triggered: list[str] = []

        # 1. Ledger non-conservation -> HALTED
        if not self.verify_cash_conservation(now_ns=now_ns):
            triggered.append("LEDGER_NON_CONSERVATION")
            return triggered

        nav = self.marked_nav(marks)

        # 2. Configurable UTC daily loss limit (adjusted for external cashflows)
        #    -> persistent DAILY_LOSS_LIMIT risk lock + REDUCE_ONLY + cancel open new-risk orders + flatten intents
        if self.day_start_nav > ZERO:
            adjusted_daily_pnl = nav - (self.day_start_nav + self.external_cashflows_today)
            daily_loss_frac = -adjusted_daily_pnl / self.day_start_nav
            if daily_loss_frac >= self.config.daily_loss_limit_fraction:
                dl_code = self._daily_loss_trigger_code()
                self.activate_risk_lock(
                    RiskLockKind.DAILY_LOSS_LIMIT.value,
                    now_ns=now_ns,
                    reason=f"DAILY_LOSS_LIMIT:{daily_loss_frac:.6f}",
                    detail=(
                        f"nav={nav}, day_start_nav={self.day_start_nav}, "
                        f"ext_today={self.external_cashflows_today}, "
                        f"limit={self.config.daily_loss_limit_fraction}"
                    ),
                )
                self._invalidate_unsubmitted_entry_reservations(reason=dl_code)
                triggered.append(dl_code)
                if self.account_state not in {AccountState.HALTED, AccountState.REDUCE_ONLY}:
                    self._transition_account(
                        AccountState.REDUCE_ONLY,
                        reason=f"DAILY_LOSS_LIMIT:{daily_loss_frac:.6f}",
                    )
                # Cancel all working new-risk entry orders
                canceled_coids: list[str] = []
                for coid, order in sorted(self.orders.items()):
                    if order.intent_kind == IntentKind.ENTRY and order.state in {
                        OrderState.ACKNOWLEDGED,
                        OrderState.PARTIAL,
                    }:
                        self.request_cancel(coid, cancel_request_ns=now_ns)
                        canceled_coids.append(coid)
                # Emit simulated FLATTEN reduce-only intents for all open positions
                for sym, qty in sorted(self.positions.items()):
                    if qty != ZERO:
                        self.emergency_intents.append(
                            {
                                "kind": IntentKind.FLATTEN.value,
                                "symbol": sym,
                                "side": -1 if qty > ZERO else 1,
                                "qty": str(abs(qty)),
                                "reduce_only": True,
                                "reason": dl_code,
                                "event_ns": now_ns,
                            }
                        )
                self.kill_switch_events.append(
                    {
                        "kind": dl_code,
                        "threshold_fraction": str(self.config.daily_loss_limit_fraction),
                        "daily_loss_fraction": str(daily_loss_frac),
                        "nav": str(nav),
                        "day_start_nav": str(self.day_start_nav),
                        "external_cashflows_today": str(self.external_cashflows_today),
                        "canceled_entry_orders": canceled_coids,
                        "event_ns": now_ns,
                        "account_state": self.account_state.value,
                    }
                )

        # 3. Sustained MTM cap breach -> persistent risk lock + block new risk + record + emit reduce
        if nav > ZERO:
            held_a, held_gross, held_notional, _ = self.held_exposures(marks)
            mtm_lev = held_notional / nav
            mtm_a_frac = held_a / nav
            mtm_comb_frac = held_gross / nav
            breached = (
                mtm_lev > self.config.max_gross_leverage
                or mtm_a_frac > self.config.sleeve_a_gross_cap_fraction
                or mtm_comb_frac > self.config.combined_ab_gross_cap_fraction
            )
            if breached:
                self.sustained_mtm_breach_count += 1
                if self.sustained_mtm_breach_count >= self.config.sustained_mtm_breach_limit:
                    self.activate_risk_lock(
                        RiskLockKind.SUSTAINED_MTM_CAP_BREACH.value,
                        now_ns=now_ns,
                        reason="SUSTAINED_MTM_CAP_BREACH",
                        detail=f"lev={mtm_lev}, a={mtm_a_frac}, comb={mtm_comb_frac}",
                    )
                    self._invalidate_unsubmitted_entry_reservations(
                        reason="SUSTAINED_MTM_CAP_BREACH"
                    )
                    triggered.append("SUSTAINED_MTM_CAP_BREACH")
                    if self.account_state not in {AccountState.HALTED, AccountState.REDUCE_ONLY}:
                        self._transition_account(
                            AccountState.REDUCE_ONLY,
                            reason="SUSTAINED_MTM_CAP_BREACH",
                        )
                    for sym, qty in sorted(self.positions.items()):
                        if qty != ZERO:
                            self.emergency_intents.append(
                                {
                                    "kind": IntentKind.EMERGENCY_REDUCE.value,
                                    "symbol": sym,
                                    "side": -1 if qty > ZERO else 1,
                                    "qty": str(abs(qty)),
                                    "reduce_only": True,
                                    "reason": "SUSTAINED_MTM_CAP_BREACH",
                                    "event_ns": now_ns,
                                }
                            )
                    self.kill_switch_events.append(
                        {
                            "kind": "SUSTAINED_MTM_CAP_BREACH",
                            "mtm_leverage": str(mtm_lev),
                            "mtm_sleeve_a_frac": str(mtm_a_frac),
                            "mtm_combined_frac": str(mtm_comb_frac),
                            "consecutive_breaches": self.sustained_mtm_breach_count,
                            "event_ns": now_ns,
                            "account_state": self.account_state.value,
                        }
                    )
            else:
                self.sustained_mtm_breach_count = 0

        # 4. Uncovered protection > 0 -> REDUCE_ONLY
        uncovered = self.total_uncovered_protection_qty()
        if uncovered > ZERO and self.account_state not in {
            AccountState.HALTED,
            AccountState.REDUCE_ONLY,
            AccountState.RECOVERY_REQUIRED,
        }:
            triggered.append("UNCOVERED_PROTECTION")
            self._invalidate_unsubmitted_entry_reservations(reason="UNCOVERED_PROTECTION")
            self._transition_account(AccountState.REDUCE_ONLY, reason="UNCOVERED_PROTECTION")

        return triggered

    @exact_decimal
    def on_utc_midnight_rollover(
        self,
        *,
        new_day_ns: int,
        marks: Mapping[str, Decimal],
        external_cashflow: Decimal = ZERO,
        cashflow_id: str | None = None,
    ) -> dict[str, Any]:
        """Advance UTC day baseline idempotently; reject stale days and never auto-clear halts.

        P0-03: Enforces strict monotonic UTC day key BEFORE mutating day basis, cashflows, or
        locks:
          - ``new_utc_day < self.last_utc_day`` -> rejected with ``StateMachineViolationError``.
          - ``new_utc_day == self.last_utc_day`` -> strict idempotent no-op (zero state/ledger write).
          - ``new_utc_day > self.last_utc_day`` -> atomically applies cashflow (if new), rebases
            ``day_start_nav``, persists ``utc_day``, and clears daily-loss lock only when clean.
        """
        validate_utc_ns(new_day_ns, name="new_day_ns")
        ext = parse_decimal(external_cashflow, name="external_cashflow")
        if cashflow_id is not None and (not isinstance(cashflow_id, str) or not cashflow_id):
            raise ExecLabError("cashflow_id must be non-empty str when provided")
        new_utc_day = new_day_ns // UTC_DAY_NS

        # 1. Strict monotonic UTC day gate BEFORE any state mutation or ledger write (P0-03)
        if self.last_utc_day is not None:
            if new_utc_day < self.last_utc_day:
                raise StateMachineViolationError(
                    f"P0-03: Stale UTC day rollover rejected: utc_day={new_utc_day} < "
                    f"last_utc_day={self.last_utc_day}"
                )
            if new_utc_day == self.last_utc_day:
                preserved_noop: list[str] = []
                if self.account_state == AccountState.HALTED or self.sticky_halt_reasons:
                    preserved_noop.extend(sorted(self.sticky_halt_reasons or {"HALTED"}))
                if self.has_uncovered_protection():
                    preserved_noop.append("UNCOVERED_PROTECTION")
                if self.has_submit_unknown_orders():
                    preserved_noop.append("SUBMIT_UNKNOWN_ORDERS")
                if self.unresolved_reconciliation or not self.connection_known:
                    preserved_noop.append("UNRESOLVED_RECONCILIATION")
                preserved_noop.extend(
                    sorted(
                        k
                        for k in self.active_risk_locks
                        if k != RiskLockKind.DAILY_LOSS_LIMIT.value
                    )
                )
                if self.daily_loss_triggered:
                    preserved_noop.append("SAME_UTC_DAY_DAILY_LOSS_LOCK")
                return {
                    "new_day_ns": new_day_ns,
                    "utc_day": new_utc_day,
                    "new_day_start_nav": str(self.day_start_nav),
                    "account_state": self.account_state.value,
                    "cleared_daily_loss": False,
                    "preserved_block_reasons": preserved_noop,
                    "idempotent_noop": True,
                }

        # 2. Pre-compute marks, deduplicated external cashflow & projected NAV without mutating state yet
        parsed_marks: dict[str, Decimal] = {}
        for sym, px in marks.items():
            parsed_marks[sym] = parse_decimal(px, name=f"mark[{sym}]")
        merged_marks = dict(self.last_marks)
        merged_marks.update(parsed_marks)

        apply_ext = ext
        if (
            apply_ext != ZERO
            and cashflow_id is not None
            and (
                cashflow_id in self._seen_cashflow_ids
                or cashflow_id in self.ledger.seen_cashflow_ids
            )
        ):
            apply_ext = ZERO

        projected_cash = self.cash + apply_ext
        projected_ext_total = self.external_cashflows_total + apply_ext
        new_nav = projected_cash
        for sym, qty in self.positions.items():
            if qty != ZERO:
                mark = merged_marks.get(sym)
                if mark is None or mark <= ZERO:
                    raise ExecLabError(f"Missing positive mark price for open position {sym}")
                new_nav += qty * mark

        preserved_block_reasons: list[str] = []
        if self.account_state == AccountState.HALTED or self.sticky_halt_reasons:
            preserved_block_reasons.extend(sorted(self.sticky_halt_reasons or {"HALTED"}))
        if self.has_uncovered_protection():
            preserved_block_reasons.append("UNCOVERED_PROTECTION")
        if self.has_submit_unknown_orders():
            preserved_block_reasons.append("SUBMIT_UNKNOWN_ORDERS")
        if self.unresolved_reconciliation or not self.connection_known:
            preserved_block_reasons.append("UNRESOLVED_RECONCILIATION")
        other_locks = sorted(
            k for k in self.active_risk_locks if k != RiskLockKind.DAILY_LOSS_LIMIT.value
        )
        preserved_block_reasons.extend(other_locks)

        dl_lock = self.active_risk_locks.get(RiskLockKind.DAILY_LOSS_LIMIT.value)
        same_utc_day = (
            dl_lock is not None
            and int(dl_lock.get("triggered_ns", 0)) > 0
            and new_utc_day <= (int(dl_lock["triggered_ns"]) // UTC_DAY_NS)
        )
        if same_utc_day:
            preserved_block_reasons.append("SAME_UTC_DAY_DAILY_LOSS_LOCK")

        will_clear_daily_loss = (not preserved_block_reasons) and self.daily_loss_triggered

        # 3. Atomically persist rollover (+ optional external cashflow & lock clear) BEFORE mutating state
        proc_ns = self._resolve_processing_ns(new_day_ns, advance=False)
        sim_counter = self._event_counter
        sim_mono = self._monotonic_ns

        def _alloc_rsk_id() -> str:
            nonlocal sim_counter
            sim_counter += 1
            return f"rsk_{self.config.sink.value.lower()}_{sim_counter:06d}"

        def _alloc_rsk_mono() -> int:
            nonlocal sim_mono
            sim_mono += 1_000
            return sim_mono

        tx_events: list[RiskStateEvent] = []
        if apply_ext != ZERO:
            tx_events.append(
                RiskStateEvent(
                    event_id=_alloc_rsk_id(),
                    event_ns=new_day_ns,
                    event_kind="EXTERNAL_CASHFLOW",
                    reason="UTC_MIDNIGHT_CASHFLOW",
                    amount=apply_ext,
                    day_start_nav=self.day_start_nav,
                    external_cashflows_total=projected_ext_total,
                    external_cashflows_today=self.external_cashflows_today + apply_ext,
                    local_monotonic_ns=_alloc_rsk_mono(),
                    processing_ns=proc_ns,
                    utc_day=new_utc_day,
                    connection_epoch=self.connection_epoch,
                    cashflow_id=cashflow_id,
                )
            )
        if will_clear_daily_loss:
            tx_events.append(
                RiskStateEvent(
                    event_id=_alloc_rsk_id(),
                    event_ns=new_day_ns,
                    event_kind="RISK_LOCK_CLEARED",
                    lock_name=RiskLockKind.DAILY_LOSS_LIMIT.value,
                    reason="UTC_MIDNIGHT_DAILY_LOSS_RESET",
                    day_start_nav=new_nav,
                    external_cashflows_total=projected_ext_total,
                    external_cashflows_today=ZERO,
                    local_monotonic_ns=_alloc_rsk_mono(),
                    processing_ns=proc_ns,
                    utc_day=new_utc_day,
                    connection_epoch=self.connection_epoch,
                )
            )
        tx_events.append(
            RiskStateEvent(
                event_id=_alloc_rsk_id(),
                event_ns=new_day_ns,
                event_kind="UTC_MIDNIGHT_ROLLOVER",
                reason="UTC_MIDNIGHT_ROLLOVER",
                detail=f"cleared_daily_loss={will_clear_daily_loss},utc_day={new_utc_day}",
                day_start_nav=new_nav,
                external_cashflows_total=projected_ext_total,
                external_cashflows_today=ZERO,
                local_monotonic_ns=_alloc_rsk_mono(),
                processing_ns=proc_ns,
                utc_day=new_utc_day,
                connection_epoch=self.connection_epoch,
            )
        )
        try:
            self.ledger.append_risk_state_transaction(tx_events)
        except Exception:
            self._fail_closed_on_persistence_uncertainty(now_ns=new_day_ns)
            raise

        # 4. Commit in-memory state after durable persistence succeeds
        self._event_counter = sim_counter
        self._monotonic_ns = sim_mono
        self._last_processing_ns = proc_ns
        self.last_marks.update(parsed_marks)
        if apply_ext != ZERO:
            self.cash = projected_cash
            self.external_cashflows_total = projected_ext_total
            if cashflow_id is not None:
                self._seen_cashflow_ids.add(cashflow_id)
        self.external_cashflows_today = ZERO
        self.day_start_nav = new_nav
        self.last_utc_day = new_utc_day

        if will_clear_daily_loss:
            self.active_risk_locks.pop(RiskLockKind.DAILY_LOSS_LIMIT.value, None)
            if self.account_state == AccountState.REDUCE_ONLY and not self.has_active_risk_locks():
                self._transition_account(AccountState.READY, reason="UTC_MIDNIGHT_DAILY_LOSS_RESET")

        return {
            "new_day_ns": new_day_ns,
            "utc_day": new_utc_day,
            "new_day_start_nav": str(new_nav),
            "account_state": self.account_state.value,
            "cleared_daily_loss": will_clear_daily_loss,
            "preserved_block_reasons": preserved_block_reasons,
            "idempotent_noop": False,
        }

    # --- EXEC-08 Exact 7-Step Astra Restart Recovery & Reconciliation ---

    @classmethod
    def restore_from_jsonl(
        cls,
        config: SafetyEngineConfig,
        jsonl_path: Path,
    ) -> ExecutionSafetyEngine:
        """Instantiate a fresh engine restored from append-only JSONL, preserving risk locks,
        sticky halts, UTC day basis, disconnect epochs, and expiring unsubmitted reservations."""
        ledger = ExecutionEventLedger.from_jsonl(jsonl_path)
        engine = cls(config, ledger=ledger)
        engine._rebuild_state_from_ledger()
        # P0-04 / EXEC-07: Never resurrect unsubmitted pre-restart reservations, and treat any
        # submitted-but-unconfirmed (RESERVED with submit_ns) orders as SUBMIT_UNKNOWN until
        # authoritative exchange resolution (preserving full risk reservation & blocking new risk/retry).
        engine._invalidate_unsubmitted_entry_reservations(
            reason="PROCESS_RESTART_EXPIRED", all_intents=True
        )
        engine._escalate_inflight_submitted_orders_in_memory(
            reason="RESTART_IN_FLIGHT_UNCONFIRMED"
        )
        engine.connection_known = False
        engine.unresolved_reconciliation = True
        engine._transition_account(AccountState.BOOTSTRAP, reason="RESTART_FROM_JSONL")
        if engine.sticky_halt_reasons:
            engine._transition_account(AccountState.HALTED, reason="RESTORED_STICKY_HALT")
        else:
            engine._transition_account(
                AccountState.RECOVERY_REQUIRED, reason="PENDING_EXEC08_RECOVERY"
            )
        return engine

    @exact_decimal
    def _rebuild_state_from_ledger(self) -> None:
        """Reconstruct local orders, positions, cash, fees, funding, protection, epochs & risk locks."""
        self.cash = self.config.initial_cash
        self.total_signed_trade_cashflow = ZERO
        self.total_fees_usdt = ZERO
        self.total_funding_usdt = ZERO
        self.external_cashflows_total = ZERO
        self.external_cashflows_today = ZERO
        self.day_start_nav = self.config.initial_cash
        self.last_utc_day = None
        self._seen_cashflow_ids.clear()
        self.positions.clear()
        self.position_unit_risk.clear()
        self.position_stop_px.clear()
        self.position_sleeve.clear()
        self.required_protection_qty.clear()
        self.active_protection_by_symbol.clear()
        self.orders.clear()
        self.active_risk_locks.clear()
        self.sticky_halt_reasons.clear()

        if self.ledger.reconciliation_events:
            self.last_utc_day = self.ledger.reconciliation_events[0].checkpoint_ns // UTC_DAY_NS
            for re_ev in self.ledger.reconciliation_events:
                self.connection_epoch = max(self.connection_epoch, re_ev.connection_epoch)

        intents_by_id = {ie.intent_id: ie for ie in self.ledger.intent_events}

        for oe in self.ledger.order_events:
            self._monotonic_ns = max(self._monotonic_ns, oe.local_monotonic_ns)
            proc = oe.processing_ns if oe.processing_ns is not None else oe.local_utc_ns
            self._last_processing_ns = max(self._last_processing_ns, proc)
            intent = intents_by_id.get(oe.intent_id)
            if intent is None:
                continue
            self.connection_epoch = max(self.connection_epoch, oe.connection_epoch)
            order = self.orders.get(oe.client_order_id)
            if order is None:
                ref_px = intent.decision_mid or intent.decision_mark or oe.order_px or Decimal("1")
                unit_risk = (
                    abs(ref_px - intent.stop_px)
                    if intent.stop_px is not None and intent.intent_kind == IntentKind.ENTRY.value
                    else ZERO
                )
                order = ManagedOrder(
                    client_order_id=oe.client_order_id,
                    intent_id=oe.intent_id,
                    pair_id=intent.pair_id,
                    signal_id=intent.signal_id,
                    symbol=intent.symbol,
                    side=intent.side,
                    intent_kind=IntentKind(intent.intent_kind),
                    order_type=OrderType(intent.order_type),
                    tif=TimeInForce(intent.tif),
                    child_seq=oe.child_seq,
                    original_qty=oe.original_qty,
                    remaining_qty=oe.remaining_qty,
                    cumulative_filled_qty=oe.cumulative_filled_qty,
                    order_px=oe.order_px,
                    stop_px=intent.stop_px,
                    reference_px=ref_px,
                    unit_risk=unit_risk,
                    post_only=oe.post_only,
                    reduce_only=oe.reduce_only,
                    sleeve="A",
                    ttl_ms=oe.ttl_ms,
                    state=OrderState(oe.order_state),
                    retry_count=oe.retry_count,
                    submit_ns=oe.submit_ns,
                    ack_ns=oe.ack_ns,
                    cancel_request_ns=oe.cancel_request_ns,
                    cancel_ack_ns=oe.cancel_ack_ns,
                    fallback_reason=oe.fallback_reason,
                    replaces_order_id=oe.replaces_order_id,
                    reserved_ns=(
                        (oe.receive_ns if oe.receive_ns is not None else oe.local_utc_ns)
                        if oe.event_type == "RESERVED"
                        else 0
                    ),
                    reserved_connection_epoch=oe.connection_epoch,
                )
                self.orders[oe.client_order_id] = order
            else:
                order.state = OrderState(oe.order_state)
                order.remaining_qty = oe.remaining_qty
                order.cumulative_filled_qty = oe.cumulative_filled_qty
                order.retry_count = oe.retry_count
                order.submit_ns = oe.submit_ns
                order.ack_ns = oe.ack_ns
                order.cancel_request_ns = oe.cancel_request_ns
                order.cancel_ack_ns = oe.cancel_ack_ns
                order.fallback_reason = oe.fallback_reason
                if oe.event_type == "RESERVED":
                    order.reserved_ns = (
                        oe.receive_ns if oe.receive_ns is not None else oe.local_utc_ns
                    )
                    order.reserved_connection_epoch = oe.connection_epoch

        for fe in self.ledger.fill_events:
            f_proc = fe.processing_ns if fe.processing_ns is not None else fe.fill_ns
            self._last_processing_ns = max(self._last_processing_ns, f_proc)
            order = self.orders.get(fe.client_order_id)
            if order is None:
                continue
            signed_delta = Decimal(order.side) * fe.fill_qty
            self.positions[order.symbol] = self.positions.get(order.symbol, ZERO) + signed_delta
            self.last_marks[order.symbol] = fe.fill_px
            self.cash -= signed_delta * fe.fill_px + fe.fee_usdt
            self.total_signed_trade_cashflow -= signed_delta * fe.fill_px
            self.total_fees_usdt += fe.fee_usdt
            if order.intent_kind == IntentKind.ENTRY:
                self.position_unit_risk[order.symbol] = order.unit_risk
                if order.stop_px is not None:
                    self.position_stop_px[order.symbol] = order.stop_px
                self.position_sleeve[order.symbol] = order.sleeve
            self.required_protection_qty[order.symbol] = abs(self.positions[order.symbol])
            if self.positions[order.symbol] == ZERO:
                self.position_unit_risk.pop(order.symbol, None)
                self.position_stop_px.pop(order.symbol, None)

        # Populate active protection AFTER fills rebuild positions & authorized position_stop_px (P0-02)
        for coid, order in self.orders.items():
            if order.intent_kind != IntentKind.PROTECTIVE_STOP:
                continue
            ok_prot, _, _ = self._validate_protective_stop_spec(
                symbol=order.symbol,
                order_symbol=order.symbol,
                side=order.side,
                intent_kind=order.intent_kind,
                order_type=order.order_type,
                reduce_only=order.reduce_only,
                stop_px=order.stop_px,
                original_qty=order.original_qty,
                cumulative_filled_qty=order.cumulative_filled_qty,
                remaining_qty=order.remaining_qty,
                order_state=order.state,
                require_active_state=True,
            )
            if ok_prot:
                self.active_protection_by_symbol.setdefault(order.symbol, []).append(coid)

        for fun in self.ledger.funding_events:
            self._last_processing_ns = max(self._last_processing_ns, fun.settlement_ns)
            self.cash += fun.observed_funding
            self.total_funding_usdt += fun.observed_funding

        # P0-03 / P0-04: Replay durable risk state events (locks, halts, rollovers, disconnects, cashflows)
        for rse in self.ledger.risk_state_events:
            if rse.local_monotonic_ns is not None:
                self._monotonic_ns = max(self._monotonic_ns, rse.local_monotonic_ns)
            r_proc = rse.processing_ns if rse.processing_ns is not None else rse.event_ns
            self._last_processing_ns = max(self._last_processing_ns, r_proc)
            if rse.connection_epoch is not None:
                self.connection_epoch = max(self.connection_epoch, rse.connection_epoch)
            if rse.utc_day is not None:
                self.last_utc_day = (
                    max(self.last_utc_day, rse.utc_day)
                    if self.last_utc_day is not None
                    else rse.utc_day
                )
            if rse.day_start_nav is not None and rse.event_kind != "EXTERNAL_CASHFLOW":
                self.day_start_nav = rse.day_start_nav
            if rse.event_kind == "RISK_LOCK_SET" and rse.lock_name:
                self.active_risk_locks[rse.lock_name] = {
                    "lock_name": rse.lock_name,
                    "reason": rse.reason,
                    "detail": rse.detail,
                    "triggered_ns": rse.event_ns,
                    "processing_ns": r_proc,
                }
            elif rse.event_kind == "RISK_LOCK_CLEARED" and rse.lock_name:
                self.active_risk_locks.pop(rse.lock_name, None)
            elif rse.event_kind == "STICKY_HALT_SET" and rse.lock_name:
                self.sticky_halt_reasons.add(rse.lock_name)
            elif rse.event_kind == "EXTERNAL_CASHFLOW":
                if rse.cashflow_id is not None:
                    if rse.cashflow_id in self._seen_cashflow_ids:
                        continue
                    self._seen_cashflow_ids.add(rse.cashflow_id)
                self.cash += rse.amount
                self.external_cashflows_total += rse.amount
                self.external_cashflows_today += rse.amount
            elif rse.event_kind == "UTC_MIDNIGHT_ROLLOVER":
                self.external_cashflows_today = ZERO
                if rse.day_start_nav is not None:
                    self.day_start_nav = rse.day_start_nav
                roll_day = rse.utc_day if rse.utc_day is not None else (rse.event_ns // UTC_DAY_NS)
                self.last_utc_day = (
                    max(self.last_utc_day, roll_day) if self.last_utc_day is not None else roll_day
                )
            elif rse.event_kind == "DISCONNECT":
                disc_epoch = rse.connection_epoch
                for ord_obj in self.orders.values():
                    if (
                        ord_obj.state == OrderState.RESERVED
                        and ord_obj.submit_ns is None
                        and (disc_epoch is None or ord_obj.reserved_connection_epoch < disc_epoch)
                    ):
                        ord_obj.reservation_invalidated = True
                        ord_obj.reservation_invalidated_reason = f"DISCONNECT:{rse.reason}"

    @staticmethod
    def _compare_open_order(local_ord: ManagedOrder, obs_ord: ObservedOrderSnapshot) -> list[str]:
        """P0-02: Field-by-field open order verification (symbol, side, type, reduce-only, qtys, stop_px)."""
        mismatches: list[str] = []
        coid = local_ord.client_order_id
        if obs_ord.symbol != local_ord.symbol:
            mismatches.append(f"{coid}:symbol({obs_ord.symbol}!={local_ord.symbol})")
        if obs_ord.side != local_ord.side:
            mismatches.append(f"{coid}:side({obs_ord.side}!={local_ord.side})")
        if obs_ord.order_type is None or obs_ord.order_type != local_ord.order_type:
            mismatches.append(f"{coid}:order_type({obs_ord.order_type}!={local_ord.order_type})")
        if obs_ord.reduce_only != local_ord.reduce_only:
            mismatches.append(f"{coid}:reduce_only({obs_ord.reduce_only}!={local_ord.reduce_only})")
        if obs_ord.intent_kind != local_ord.intent_kind:
            mismatches.append(f"{coid}:intent_kind({obs_ord.intent_kind}!={local_ord.intent_kind})")
        if obs_ord.order_state != local_ord.state:
            mismatches.append(f"{coid}:order_state({obs_ord.order_state}!={local_ord.state})")
        if obs_ord.original_qty != local_ord.original_qty:
            mismatches.append(
                f"{coid}:original_qty({obs_ord.original_qty}!={local_ord.original_qty})"
            )
        if obs_ord.cumulative_filled_qty != local_ord.cumulative_filled_qty:
            mismatches.append(
                f"{coid}:cumulative_filled_qty({obs_ord.cumulative_filled_qty}!={local_ord.cumulative_filled_qty})"
            )
        if obs_ord.remaining_qty != local_ord.remaining_qty:
            mismatches.append(
                f"{coid}:remaining_qty({obs_ord.remaining_qty}!={local_ord.remaining_qty})"
            )
        if (
            obs_ord.original_qty <= ZERO
            or obs_ord.cumulative_filled_qty < ZERO
            or obs_ord.remaining_qty < ZERO
            or obs_ord.cumulative_filled_qty + obs_ord.remaining_qty != obs_ord.original_qty
        ):
            mismatches.append(
                f"{coid}:qty_equation(orig={obs_ord.original_qty},cum={obs_ord.cumulative_filled_qty},rem={obs_ord.remaining_qty})"
            )
        if obs_ord.stop_px != local_ord.stop_px:
            mismatches.append(f"{coid}:stop_px({obs_ord.stop_px}!={local_ord.stop_px})")
        if local_ord.intent_kind == IntentKind.PROTECTIVE_STOP and (
            obs_ord.stop_px is None or obs_ord.stop_px <= ZERO
        ):
            mismatches.append(f"{coid}:missing_or_invalid_stop_px({obs_ord.stop_px})")
        return mismatches

    @exact_decimal
    def _compute_observed_protection_coverage(
        self,
        observed: ObservedAccountSnapshot,
    ) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
        """P0-02: Compute protection coverage via unified validator strictly from observed orders."""
        covered_by_sym: dict[str, Decimal] = {}
        uncovered_by_sym: dict[str, Decimal] = {}
        all_syms = set(self.positions) | set(observed.positions)
        for sym in sorted(all_syms):
            loc_pos = self.positions.get(sym, ZERO)
            obs_pos = parse_decimal(observed.positions.get(sym, ZERO), name=f"obs_pos[{sym}]")
            if loc_pos == ZERO and obs_pos == ZERO:
                continue
            ref_pos = obs_pos if obs_pos != ZERO else loc_pos
            req_qty = max(abs(loc_pos), abs(obs_pos))

            valid_cov = ZERO
            for obs_ord in observed.open_orders:
                ok_obs, _, _ = self._validate_protective_stop_spec(
                    symbol=sym,
                    order_symbol=obs_ord.symbol,
                    side=obs_ord.side,
                    intent_kind=obs_ord.intent_kind,
                    order_type=obs_ord.order_type,
                    reduce_only=obs_ord.reduce_only,
                    stop_px=obs_ord.stop_px,
                    original_qty=obs_ord.original_qty,
                    cumulative_filled_qty=obs_ord.cumulative_filled_qty,
                    remaining_qty=obs_ord.remaining_qty,
                    order_state=obs_ord.order_state,
                    pos_qty=ref_pos,
                    require_active_state=True,
                )
                if not ok_obs:
                    continue
                local_ord = self.orders.get(obs_ord.client_order_id)
                if local_ord is not None and (
                    local_ord.symbol != obs_ord.symbol
                    or local_ord.side != obs_ord.side
                    or local_ord.intent_kind != obs_ord.intent_kind
                    or local_ord.order_type != obs_ord.order_type
                    or not local_ord.reduce_only
                    or local_ord.stop_px != obs_ord.stop_px
                ):
                    continue
                valid_cov += obs_ord.remaining_qty

            covered_by_sym[sym] = valid_cov
            uncovered_by_sym[sym] = max(ZERO, req_qty - valid_cov)
        return covered_by_sym, uncovered_by_sym

    @exact_decimal
    def run_restart_recovery(
        self,
        observed: ObservedAccountSnapshot,
    ) -> RecoveryResult:
        """Execute the exact 7-step Astra EXEC-08 restart & disconnect recovery sequence."""
        steps: list[RecoveryStepResult] = []
        checkpoint_ns = validate_utc_ns(observed.checkpoint_ns, name="checkpoint_ns")
        self.last_reconcile_order_mismatches = []

        # Step 1: Block new risk
        self.unresolved_reconciliation = True
        if self.account_state not in {AccountState.HALTED, AccountState.RECONCILING}:
            self._transition_account(AccountState.RECONCILING, reason="EXEC08_STEP1_BLOCK_RISK")
        steps.append(
            RecoveryStepResult(
                step_number=1,
                step_name="BLOCK_NEW_RISK",
                passed=self.account_state in {AccountState.RECONCILING, AccountState.HALTED},
                detail=f"Account state={self.account_state.value}; new risk blocked",
            )
        )

        # Step 2: Restore/verify append-only ledger, sequence counters & local clock ordering
        lineage = self.ledger.verify_lineage()
        ordering = self.ledger.verify_event_ordering()
        ordering_ok = bool(ordering["local_processing_monotonic"])
        steps.append(
            RecoveryStepResult(
                step_number=2,
                step_name="RESTORE_LEDGER_AND_SEQ",
                passed=(lineage.lineage_complete and ordering_ok),
                detail=(
                    f"intents={lineage.intent_count}, orders={lineage.order_event_count}, "
                    f"fills={lineage.fill_count}, non_mono={lineage.non_monotonic_order_seqs}, "
                    f"ordering_ok={ordering_ok}"
                ),
            )
        )

        # Step 3: Query observed simulated account snapshot
        self.connection_epoch = max(self.connection_epoch, observed.connection_epoch)
        steps.append(
            RecoveryStepResult(
                step_number=3,
                step_name="QUERY_OBSERVED_ACCOUNT",
                passed=True,
                detail=(
                    f"epoch={observed.connection_epoch}, obs_positions={len(observed.positions)}, "
                    f"obs_open_orders={len(observed.open_orders)}, obs_fills={len(observed.fills)}, "
                    f"obs_funding={len(observed.funding_settlements)}"
                ),
            )
        )

        # Step 4: Dedup and book late fills, funding, and confirmed order states
        late_fills_booked = 0
        dup_fills_skipped = 0
        late_funding_booked = 0

        obs_by_coid = {
            o.client_order_id: o for o in (*observed.open_orders, *observed.terminal_orders)
        }
        # First acknowledge any RESERVED/SUBMIT_UNKNOWN order confirmed on exchange (identity-checked!)
        for coid, obs_ord in obs_by_coid.items():
            local_ord = self.orders.get(coid)
            if local_ord is None:
                continue
            if local_ord.state in {OrderState.RESERVED, OrderState.SUBMIT_UNKNOWN}:
                identity_ok = (
                    obs_ord.symbol == local_ord.symbol
                    and obs_ord.side == local_ord.side
                    and obs_ord.reduce_only == local_ord.reduce_only
                    and (obs_ord.order_type is None or obs_ord.order_type == local_ord.order_type)
                )
                if not identity_ok:
                    continue
                if obs_ord.order_state in {
                    OrderState.ACKNOWLEDGED,
                    OrderState.PARTIAL,
                    OrderState.FILLED,
                    OrderState.CANCEL_PENDING,
                } or (
                    local_ord.state == OrderState.RESERVED
                    and obs_ord.order_state in {OrderState.CANCELED, OrderState.EXPIRED}
                ):
                    self.on_order_ack(
                        coid,
                        ack_ns=checkpoint_ns,
                        exchange_event_ns=obs_ord.exchange_event_ns,
                        receive_ns=checkpoint_ns,
                    )
                elif obs_ord.order_state == OrderState.REJECTED:
                    self.on_order_reject(
                        coid,
                        event_ns=checkpoint_ns,
                        reason="RECONCILED_REJECTED",
                        exchange_event_ns=obs_ord.exchange_event_ns,
                        receive_ns=checkpoint_ns,
                    )

        # Dedup & book late fills (EXEC-03 / P0-01)
        for fill in sorted(observed.fills, key=lambda f: (f.fill_ns, f.fill_id)):
            if fill.client_order_id in self.orders:
                res = self.on_fill(fill, receive_ns=checkpoint_ns)
                if res.booked:
                    late_fills_booked += 1
                elif res.duplicate:
                    dup_fills_skipped += 1

        # Reconcile terminal cancels/expirations confirmed on exchange after fills are booked
        for coid, obs_ord in obs_by_coid.items():
            local_ord = self.orders.get(coid)
            if local_ord is None or local_ord.state in TERMINAL_ORDER_STATES:
                continue
            identity_ok = (
                obs_ord.symbol == local_ord.symbol
                and obs_ord.side == local_ord.side
                and obs_ord.reduce_only == local_ord.reduce_only
                and (obs_ord.order_type is None or obs_ord.order_type == local_ord.order_type)
            )
            if not identity_ok:
                continue
            if obs_ord.order_state in {OrderState.CANCELED, OrderState.EXPIRED}:
                self.on_cancel_ack(
                    coid,
                    cancel_ack_ns=checkpoint_ns,
                    exchange_event_ns=obs_ord.exchange_event_ns,
                    expired=(obs_ord.order_state == OrderState.EXPIRED),
                    receive_ns=checkpoint_ns,
                )

        # Dedup & book late funding settlements
        for fun in sorted(
            observed.funding_settlements, key=lambda x: (x.settlement_ns, x.settlement_id)
        ):
            if self.on_funding_settlement(fun):
                late_funding_booked += 1

        steps.append(
            RecoveryStepResult(
                step_number=4,
                step_name="DEDUP_AND_BOOK_LATE_FILLS",
                passed=True,
                detail=(
                    f"late_fills_booked={late_fills_booked}, dup_fills_skipped={dup_fills_skipped}, "
                    f"late_funding_booked={late_funding_booked}"
                ),
            )
        )

        # Step 5: Verify protection coverage on all open positions from ACTUAL observed valid orders (P0-02)
        _, obs_uncovered_by_sym = self._compute_observed_protection_coverage(observed)
        obs_prot_diff_qty = sum(obs_uncovered_by_sym.values(), ZERO)
        local_prot_diff_qty = self.total_uncovered_protection_qty()
        prot_diff_qty = max(obs_prot_diff_qty, local_prot_diff_qty)
        steps.append(
            RecoveryStepResult(
                step_number=5,
                step_name="VERIFY_PROTECTION_COVERAGE",
                passed=(prot_diff_qty == ZERO),
                detail=(
                    f"uncovered_protection_qty={prot_diff_qty} "
                    f"(observed={obs_prot_diff_qty}, local={local_prot_diff_qty})"
                ),
            )
        )

        # Step 6: Escalate & persist any still-unconfirmed in-flight submissions as SUBMIT_UNKNOWN,
        # and keep all SUBMIT_UNKNOWN orders unresolved (NEVER assume failed!)
        latest_persisted_state: dict[str, str] = {}
        for oe in self.ledger.order_events:
            latest_persisted_state[oe.client_order_id] = oe.order_state
        for coid in sorted(self.orders):
            ord_obj = self.orders[coid]
            if ord_obj.state == OrderState.RESERVED and ord_obj.submit_ns is not None:
                if not ord_obj.fallback_reason:
                    ord_obj.fallback_reason = "RECONCILE_IN_FLIGHT_UNCONFIRMED"
                self._transition_order(
                    ord_obj,
                    OrderState.SUBMIT_UNKNOWN,
                    event_type="SUBMIT_UNKNOWN",
                    local_utc_ns=checkpoint_ns,
                )
            elif (
                ord_obj.state == OrderState.SUBMIT_UNKNOWN
                and latest_persisted_state.get(coid) != OrderState.SUBMIT_UNKNOWN.value
            ):
                if not ord_obj.fallback_reason:
                    ord_obj.fallback_reason = "RESTART_IN_FLIGHT_UNCONFIRMED"
                self._transition_order(
                    ord_obj,
                    OrderState.SUBMIT_UNKNOWN,
                    event_type="SUBMIT_UNKNOWN",
                    local_utc_ns=checkpoint_ns,
                )

        unknown_ids = self.submit_unknown_order_ids()
        steps.append(
            RecoveryStepResult(
                step_number=6,
                step_name="KEEP_UNKNOWN_ORDERS_UNKNOWN",
                passed=True,
                detail=f"remaining_submit_unknown_count={len(unknown_ids)}",
            )
        )

        # Step 7: Field-by-field open-order & accounting diff; decouple reconciliation from risk locks (P0-02 / P0-03)
        all_syms = set(self.positions) | set(observed.positions)
        position_diff_qty = ZERO
        for sym in all_syms:
            loc_q = self.positions.get(sym, ZERO)
            obs_q = parse_decimal(observed.positions.get(sym, ZERO), name=f"obs_pos[{sym}]")
            position_diff_qty += abs(loc_q - obs_q)

        local_open_map = {
            coid: o
            for coid, o in self.orders.items()
            if o.state
            in {
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIAL,
                OrderState.CANCEL_PENDING,
                OrderState.SUBMIT_UNKNOWN,
            }
        }
        obs_open_map = {
            o.client_order_id: o
            for o in observed.open_orders
            if o.order_state not in TERMINAL_ORDER_STATES
        }
        order_mismatches: list[str] = []
        open_order_diff_count = 0
        for coid in sorted(set(local_open_map) | set(obs_open_map)):
            loc_o = local_open_map.get(coid)
            obs_o = obs_open_map.get(coid)
            if loc_o is None:
                open_order_diff_count += 1
                order_mismatches.append(f"{coid}:unexpected_observed_open_order")
            elif obs_o is None:
                open_order_diff_count += 1
                order_mismatches.append(f"{coid}:missing_on_exchange")
            else:
                field_diffs = self._compare_open_order(loc_o, obs_o)
                if field_diffs:
                    open_order_diff_count += 1
                    order_mismatches.extend(field_diffs)
        self.last_reconcile_order_mismatches = order_mismatches

        cash_diff = self.cash - parse_decimal(observed.cash, name="observed.cash")
        fee_diff = self.total_fees_usdt - parse_decimal(
            observed.total_fees_usdt, name="observed.total_fees_usdt"
        )
        conservation_report = self.verify_ledger_conservation(
            now_ns=checkpoint_ns, halt_on_violation=True
        )
        conservation_ok = conservation_report.conserved

        ordering_after = self.ledger.verify_event_ordering()
        ordering_final_ok = ordering_ok and bool(ordering_after["local_processing_monotonic"])

        zero_diff = (
            position_diff_qty == ZERO
            and open_order_diff_count == 0
            and cash_diff == ZERO
            and fee_diff == ZERO
            and prot_diff_qty == ZERO
            and len(unknown_ids) == 0
            and conservation_ok
            and not self.sticky_halt_reasons
            and lineage.lineage_complete
            and ordering_final_ok
        )

        next_connection_known = self.connection_known
        next_unresolved_reconciliation = self.unresolved_reconciliation
        target_account_state: AccountState | None = None
        target_account_reason: str | None = None

        if (
            not conservation_ok
            or cash_diff != ZERO
            or fee_diff != ZERO
            or self.sticky_halt_reasons
            or not lineage.lineage_complete
            or not ordering_final_ok
        ):
            severity = ReconciliationSeverity.FATAL
            action = ReconciliationAction.HALT
            if cash_diff != ZERO or fee_diff != ZERO:
                self._trigger_halt(
                    reason="RECONCILE_CASH_OR_FEE_NON_CONSERVATION",
                    now_ns=checkpoint_ns,
                    detail=f"cash_diff={cash_diff}, fee_diff={fee_diff}",
                )
            elif not lineage.lineage_complete:
                self._trigger_halt(
                    reason="RECONCILE_LINEAGE_CORRUPTION",
                    now_ns=checkpoint_ns,
                    detail="Ledger lineage incomplete during EXEC-08 recovery",
                )
            elif not ordering_final_ok:
                self._trigger_halt(
                    reason="RECONCILE_CLOCK_ORDERING_VIOLATION",
                    now_ns=checkpoint_ns,
                    detail=f"Local clock/ordering audit failed: {ordering_after}",
                )
            next_connection_known = False
            next_unresolved_reconciliation = True
            resolved = False
            resolution_ns = None
        elif prot_diff_qty > ZERO:
            severity = ReconciliationSeverity.CRITICAL
            action = ReconciliationAction.ENTER_REDUCE_ONLY
            # When snapshot exchange state is otherwise reconciled (only protection is uncovered),
            # connectivity is known so REDUCE_ONLY can submit protective stops / emergency reduce.
            if position_diff_qty == ZERO and open_order_diff_count == 0 and len(unknown_ids) == 0:
                next_connection_known = True
            if self.account_state != AccountState.REDUCE_ONLY:
                target_account_state = AccountState.REDUCE_ONLY
                target_account_reason = "EXEC08_UNCOVERED_PROTECTION"
            resolved = False
            resolution_ns = None
        elif position_diff_qty != ZERO or open_order_diff_count > 0 or len(unknown_ids) > 0:
            severity = ReconciliationSeverity.CRITICAL
            action = ReconciliationAction.ENTER_RECOVERY_REQUIRED
            if self.account_state != AccountState.RECOVERY_REQUIRED:
                target_account_state = AccountState.RECOVERY_REQUIRED
                target_account_reason = "EXEC08_UNRESOLVED_DIFF_OR_UNKNOWN"
            resolved = False
            resolution_ns = None
        else:
            # Account reconciliation succeeded with zero diffs; decouple from persisted risk locks (P0-03)!
            next_connection_known = True
            next_unresolved_reconciliation = False
            resolved = True
            resolution_ns = checkpoint_ns
            if self.has_active_risk_locks():
                severity = ReconciliationSeverity.WARNING
                action = ReconciliationAction.ENTER_REDUCE_ONLY
                if self.account_state != AccountState.REDUCE_ONLY:
                    target_account_state = AccountState.REDUCE_ONLY
                    target_account_reason = (
                        f"EXEC08_ZERO_DIFF_RISK_LOCK_PRESERVED:"
                        f"{','.join(sorted(self.active_risk_locks))}"
                    )
            else:
                severity = ReconciliationSeverity.INFO
                action = ReconciliationAction.RESUME_READY
                if self.account_state != AccountState.READY:
                    target_account_state = AccountState.READY
                    target_account_reason = "EXEC08_ZERO_DIFF_READY"

        # P0-01: Durably persist ReconciliationEvent BEFORE advancing account_state / connection_known!
        recon_id = self._peek_event_id("rec")
        recon_event = ReconciliationEvent(
            reconcile_id=recon_id,
            checkpoint_ns=checkpoint_ns,
            connection_epoch=self.connection_epoch,
            local_state_hash=self.local_state_hash(),
            observed_state_hash=self.observed_state_hash(observed),
            position_diff_qty=position_diff_qty,
            open_order_diff_count=open_order_diff_count,
            cash_diff=cash_diff,
            fee_diff=fee_diff,
            protection_diff_qty=prot_diff_qty,
            severity=severity.value,
            action=action.value,
            resolved=resolved,
            resolution_ns=resolution_ns,
        )
        try:
            self.ledger.append_reconciliation(recon_event)
        except Exception:
            self._fail_closed_on_persistence_uncertainty(now_ns=checkpoint_ns)
            raise
        self._event_counter += 1
        self.connection_known = next_connection_known
        self.unresolved_reconciliation = next_unresolved_reconciliation
        if target_account_state is not None and target_account_reason is not None:
            self._transition_account(target_account_state, reason=target_account_reason)

        steps.append(
            RecoveryStepResult(
                step_number=7,
                step_name="ENTER_READY_ONLY_ON_ZERO_DIFF",
                passed=zero_diff,
                detail=(
                    f"zero_diff={zero_diff}, final_state={self.account_state.value}, "
                    f"pos_diff={position_diff_qty}, open_ord_diff={open_order_diff_count}, "
                    f"cash_diff={cash_diff}, fee_diff={fee_diff}, prot_diff={prot_diff_qty}, "
                    f"active_risk_locks={sorted(self.active_risk_locks)}"
                ),
            )
        )

        return RecoveryResult(
            steps=tuple(steps),
            reconciliation_event=recon_event,
            final_account_state=self.account_state,
            zero_diff=zero_diff,
            late_fills_booked=late_fills_booked,
            duplicate_fills_skipped=dup_fills_skipped,
            late_funding_booked=late_funding_booked,
            unresolved_unknown_orders=unknown_ids,
            uncovered_protection_qty=prot_diff_qty,
        )


# ---------------------------------------------------------------------------
# Spec 3.4 Machine-Readable State Machine Contract Exporter
# ---------------------------------------------------------------------------


def export_state_machine_contract() -> dict[str, Any]:
    """Export machine-readable Spec 3.4 contract for ``state_machine_contract.json``."""
    return {
        "schema": "r22.v21.exec_lab.state_machine_contract.v1",
        "trade_mode_default": TradeMode.DISABLED.value,
        "account_states": [s.value for s in AccountState],
        "account_transitions": {
            state.value: sorted(target.value for target in targets)
            for state, targets in ALLOWED_ACCOUNT_TRANSITIONS.items()
        },
        "order_states": [s.value for s in OrderState],
        "terminal_order_states": sorted(s.value for s in TERMINAL_ORDER_STATES),
        "active_reservation_order_states": sorted(s.value for s in ACTIVE_RESERVATION_ORDER_STATES),
        "order_transitions": {
            state.value: sorted(target.value for target in targets)
            for state, targets in ALLOWED_ORDER_TRANSITIONS.items()
        },
        "invariants": {
            "EXEC-01": "Deterministic client_order_id = SHA256(strategy_hash, signal_id, sink, intent_kind, child_seq)[:30]; retries reuse ID; replacement after terminal old order increments child_seq and logs replaces_order_id.",
            "EXEC-02": "Persist local intent + risk reservation BEFORE simulated submit.",
            "EXEC-03": "Duplicate fill arrival (fill_id) is idempotent and booked exactly once.",
            "EXEC-04": "Unconfirmed cancel (CANCEL_PENDING) retains full remaining risk reservation.",
            "EXEC-05": "First partial fill immediately creates protective stop requirement; incremental fills update covered qty; unconfirmed protection blocks new entries; protection failure enters REDUCE_ONLY + emergency reduce; NEVER cancel existing active protection before replacement is active.",
            "EXEC-06": "Exit and protective orders are strictly reduce-only and cannot flip position.",
            "EXEC-07": "Unknown connection, SUBMIT_UNKNOWN, or unresolved reconciliation blocks all new risk.",
            "EXEC-08": "Restart recovery executes exact 7-step Astra sequence and enters READY only on zero diffs.",
            "EXEC-09": "SyntheticLive and Shadow maintain completely isolated mutable state.",
            "EXEC-10": "TRADE_MODE=DISABLED makes any live submission path unreachable (fail-closed ExecutionDisabledError).",
        },
        "recovery_sequence_exec08": [
            "1_BLOCK_NEW_RISK",
            "2_RESTORE_LEDGER_AND_SEQ",
            "3_QUERY_OBSERVED_ACCOUNT",
            "4_DEDUP_AND_BOOK_LATE_FILLS",
            "5_VERIFY_PROTECTION_COVERAGE",
            "6_KEEP_UNKNOWN_ORDERS_UNKNOWN",
            "7_ENTER_READY_ONLY_ON_ZERO_DIFF",
        ],
        "kill_switches": {
            "daily_loss_limit_utc": {
                "threshold_fraction": str(DAILY_LOSS_LIMIT_FRACTION),
                "includes": [
                    "realized_pnl",
                    "unrealized_pnl",
                    "fees",
                    "funding",
                    "external_cashflow_adjusted",
                ],
                "action": "REDUCE_ONLY + cancel open new-risk orders + emit simulated FLATTEN",
            },
            "planned_leverage_and_risk_cap": {
                "max_gross_leverage": str(DEFAULT_MAX_GROSS_LEVERAGE),
                "sleeve_a_gross_cap": str(DEFAULT_SLEEVE_A_GROSS_CAP),
                "combined_ab_gross_cap": str(DEFAULT_COMBINED_AB_GROSS_CAP),
                "action": "reject new order (LEVERAGE_BREACH / RISK_BREACH)",
            },
            "sustained_mtm_cap_breach": {
                "consecutive_checkpoints": 2,
                "action": "block new risk + record + REDUCE_ONLY + emit reduce",
            },
            "uncovered_protection_qty": {
                "threshold": "> 0",
                "action": "REDUCE_ONLY + emergency reduce (never cancel active stop first)",
            },
            "unknown_submit_or_reconcile_diff_or_disconnect": {
                "action": "RECOVERY_REQUIRED (blocks all new risk until 7-step zero-diff recovery)",
            },
            "unconfirmable_residual_or_ledger_non_conservation_or_dup_fill_nav_mutation": {
                "action": "HALTED (sticky; UTC midnight rollover NEVER auto-clears protection, unknown-position, or ledger halts)",
            },
        },
    }
