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
    OrderState,
    OrderType,
    ReconciliationAction,
    ReconciliationSeverity,
    RejectCode,
    SignalIntent,
    SinkOrderRequest,
    StateMachineViolationError,
    TermBasis,
    TimeInForce,
    TradeMode,
    canonical_jsonable,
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
    OrderEvent,
    ReconciliationEvent,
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

DAILY_LOSS_LIMIT_FRACTION = Decimal("0.035")  # 3.5% UTC daily loss kill switch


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

        self.positions: dict[str, Decimal] = {}
        self.last_marks: dict[str, Decimal] = {}
        self.position_unit_risk: dict[str, Decimal] = {}
        self.position_stop_px: dict[str, Decimal] = {}
        self.position_sleeve: dict[str, str] = {}
        self.required_protection_qty: dict[str, Decimal] = {}
        self.active_protection_by_symbol: dict[str, list[str]] = {}
        self.orders: dict[str, ManagedOrder] = {}

        self.daily_loss_triggered: bool = False
        self.sustained_mtm_breach_count: int = 0
        self.sticky_halt_reasons: set[str] = set()
        self.emergency_intents: list[dict[str, Any]] = []
        self.kill_switch_events: list[dict[str, Any]] = []

        self.duplicate_acks_ignored: int = 0
        self.duplicate_fills_ignored: int = 0
        self._event_counter: int = 0
        self._monotonic_ns: int = 1_000_000_000

    # --- Internal Utilities ---

    def _next_event_id(self, prefix: str) -> str:
        self._event_counter += 1
        return f"{prefix}_{self.config.sink.value.lower()}_{self._event_counter:06d}"

    def _next_monotonic_ns(self) -> int:
        self._monotonic_ns += 1_000
        return self._monotonic_ns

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
    ) -> OrderEvent:
        validate_utc_ns(local_utc_ns, name="local_utc_ns")
        if target != order.state:
            allowed = ALLOWED_ORDER_TRANSITIONS[order.state]
            if target not in allowed:
                raise StateMachineViolationError(
                    f"Illegal order transition for {order.client_order_id}: "
                    f"{order.state.value} -> {target.value} ({event_type})"
                )
            order.state = target
        event = OrderEvent(
            event_id=self._next_event_id("oe"),
            intent_id=order.intent_id,
            client_order_id=order.client_order_id,
            child_seq=order.child_seq,
            event_seq=self.ledger.next_order_event_seq(order.client_order_id),
            event_type=event_type,
            order_state=order.state.value,
            local_monotonic_ns=self._next_monotonic_ns(),
            local_utc_ns=local_utc_ns,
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
        )
        self.ledger.append_order(event)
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
    def expected_cash_from_ledger(self) -> Decimal:
        """Exact conservation oracle: initial + external + trade_cashflow - fees + funding."""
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
        """Halt immediately if cash conservation is ever broken."""
        diff = self.cash_conservation_diff()
        if diff != ZERO:
            self._trigger_halt(
                reason="LEDGER_NON_CONSERVATION",
                now_ns=now_ns,
                detail=f"Cash conservation violated: cash={self.cash}, expected={self.expected_cash_from_ledger()}, diff={diff}",
            )
            return False
        return True

    @exact_decimal
    def confirmed_protection_qty(self, symbol: str) -> Decimal:
        """Total quantity covered by ACKNOWLEDGED/PARTIAL reduce-only protective stops on ``symbol``."""
        coids = self.active_protection_by_symbol.get(symbol, [])
        total = ZERO
        for coid in coids:
            order = self.orders.get(coid)
            if order is not None and order.state in {
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIAL,
            }:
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
        """Deterministic state hash matching ObservedAccountSnapshot hashing."""
        norm_pos = {sym: str(qty) for sym, qty in sorted(self.positions.items()) if qty != ZERO}
        open_orders = sorted(
            (
                {
                    "client_order_id": o.client_order_id,
                    "symbol": o.symbol,
                    "side": o.side,
                    "order_state": o.state.value,
                    "remaining_qty": str(o.remaining_qty),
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
                    "order_state": o.order_state.value,
                    "remaining_qty": str(o.remaining_qty),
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
            return OrderAdmissionResult(
                admitted=False,
                reject_code=code,
                intent_id=resolved_intent,
                client_order_id=None,
                order_request=None,
                sizing=sizing,
                detail=detail,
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
            # EXEC-02: Persist intent BEFORE submit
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
            )
            self.orders[coid] = order
            self._transition_order(
                order, OrderState.CREATED, event_type="CREATED", local_utc_ns=now_ns
            )
            self._transition_order(
                order, OrderState.VALIDATED, event_type="VALIDATED", local_utc_ns=now_ns
            )
            self._transition_order(
                order, OrderState.RESERVED, event_type="RESERVED", local_utc_ns=now_ns
            )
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

        # --- ENTRY Admission Guards (EXEC-05, EXEC-07, Spec 3.4 & 3.5) ---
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
        ):
            return _reject(
                RejectCode.STATE_BLOCKED,
                f"EXEC-07: Entry blocked (state={self.account_state.value}, "
                f"conn_known={self.connection_known}, unres_recon={self.unresolved_reconciliation}, "
                f"unknown_orders={len(self.submit_unknown_order_ids())})",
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

        # EXEC-02: Persist intent + risk reservation BEFORE submit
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
        )
        self.orders[coid] = order
        self._transition_order(order, OrderState.CREATED, event_type="CREATED", local_utc_ns=now_ns)
        self._transition_order(
            order, OrderState.VALIDATED, event_type="VALIDATED", local_utc_ns=now_ns
        )
        self._transition_order(
            order, OrderState.RESERVED, event_type="RESERVED", local_utc_ns=now_ns
        )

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

    def mark_submitted(
        self,
        client_order_id: str,
        *,
        submit_ns: int,
        is_retry: bool = False,
    ) -> OrderEvent:
        """Record order submission (EXEC-01 retry reuse; EXEC-02 requires RESERVED first)."""
        validate_utc_ns(submit_ns, name="submit_ns")
        order = self.orders.get(client_order_id)
        if order is None:
            raise StateMachineViolationError(
                f"EXEC-02: Cannot submit unpersisted order {client_order_id!r}"
            )
        if order.state == OrderState.SUBMIT_UNKNOWN:
            raise StateMachineViolationError(
                f"SUBMIT_UNKNOWN order {client_order_id} must NEVER be auto-resent as failed; "
                "reconcile against observed account state first"
            )
        if order.state != OrderState.RESERVED:
            raise StateMachineViolationError(
                f"EXEC-02: Order {client_order_id} must be RESERVED before submit, "
                f"found {order.state.value}"
            )
        if self.ledger.get_intent(order.intent_id) is None:
            raise StateMachineViolationError(
                f"EXEC-02: Intent {order.intent_id} was not persisted prior to submit"
            )
        if is_retry:
            order.retry_count += 1
        order.submit_ns = submit_ns
        return self._transition_order(
            order,
            OrderState.RESERVED,
            event_type="SUBMIT_RETRY" if is_retry else "SUBMIT_SENT",
            local_utc_ns=submit_ns,
        )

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
    ) -> OrderEvent:
        """Process ACK idempotently (duplicate ACKs do not corrupt state)."""
        validate_utc_ns(ack_ns, name="ack_ns")
        validate_utc_ns(exchange_event_ns, name="exchange_event_ns")
        order = self.orders.get(client_order_id)
        if order is None:
            raise StateMachineViolationError(f"Unknown client_order_id on ACK: {client_order_id!r}")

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
            )

        order.ack_ns = ack_ns
        ev = self._transition_order(
            order,
            OrderState.ACKNOWLEDGED,
            event_type="ACK",
            local_utc_ns=ack_ns,
            exchange_event_ns=exchange_event_ns,
        )
        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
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
    ) -> OrderEvent:
        """Process order rejection; protective rejection triggers EXEC-05 REDUCE_ONLY + emergency reduce."""
        validate_utc_ns(event_ns, name="event_ns")
        order = self.orders.get(client_order_id)
        if order is None:
            raise StateMachineViolationError(
                f"Unknown client_order_id on reject: {client_order_id!r}"
            )
        order.fallback_reason = reason
        ev = self._transition_order(
            order,
            OrderState.REJECTED,
            event_type="REJECTED",
            local_utc_ns=event_ns,
            exchange_event_ns=exchange_event_ns,
        )
        # EXEC-05: Protective stop placement/update failure -> preserve existing active stop,
        # enter REDUCE_ONLY, and emit emergency reduce intent for uncovered qty!
        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
            uncovered = self.uncovered_protection_qty(order.symbol)
            if uncovered > ZERO:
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

        # EXEC-05 NO-NAKED-GAP INVARIANT: Never cancel active protection before replacement is active
        if order.intent_kind == IntentKind.PROTECTIVE_STOP:
            pos_abs = abs(self.positions.get(order.symbol, ZERO))
            if pos_abs > ZERO:
                other_covered = ZERO
                for other_id in self.active_protection_by_symbol.get(order.symbol, []):
                    if other_id == client_order_id:
                        continue
                    other_ord = self.orders.get(other_id)
                    if other_ord is not None and other_ord.state in {
                        OrderState.ACKNOWLEDGED,
                        OrderState.PARTIAL,
                    }:
                        other_covered += other_ord.remaining_qty
                if other_covered < pos_abs:
                    raise StateMachineViolationError(
                        f"EXEC-05: Refused canceling active protective stop {client_order_id} "
                        f"on {order.symbol} (pos={pos_abs}, other_active_coverage={other_covered}); "
                        "replacement stop must be ACKNOWLEDGED first"
                    )

        order.cancel_request_ns = cancel_request_ns
        return self._transition_order(
            order,
            OrderState.CANCEL_PENDING,
            event_type="CANCEL_REQUEST",
            local_utc_ns=cancel_request_ns,
        )

    def on_cancel_ack(
        self,
        client_order_id: str,
        *,
        cancel_ack_ns: int,
        exchange_event_ns: int,
        expired: bool = False,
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
            )

        order.cancel_ack_ns = cancel_ack_ns
        target = OrderState.EXPIRED if expired else OrderState.CANCELED
        ev = self._transition_order(
            order,
            target,
            event_type="EXPIRED" if expired else "CANCEL_ACK",
            local_utc_ns=cancel_ack_ns,
            exchange_event_ns=exchange_event_ns,
        )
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
    ) -> FillBookingResult:
        """Book a fill idempotently (`EXEC-03`), enforcing `EXEC-05` protection & `EXEC-06` reduce-only."""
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

        fill_qty = parse_decimal(fill.fill_qty, name="fill_qty")
        fill_px = parse_decimal(fill.fill_px, name="fill_px")
        fee_usdt = parse_decimal(fill.fee_usdt, name="fee_usdt")
        if fill_qty <= ZERO or fill_px <= ZERO:
            raise ExecLabError("Fill qty and price must be strictly positive")

        if fill_qty > order.remaining_qty:
            self._trigger_halt(
                reason="OVERFILL_OR_UNCONFIRMABLE_RESIDUAL",
                now_ns=fill.fill_ns,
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
                now_ns=fill.fill_ns,
                detail=f"EXEC-06: Reduce-only fill {fill.fill_id} flipped {order.symbol} from {prev_pos} to {new_pos}",
            )
            raise StateMachineViolationError(
                f"EXEC-06: Reduce-only fill {fill.fill_id} would flip {order.symbol} "
                f"from {prev_pos} to {new_pos}"
            )

        # Book exact Decimal cash & position mutation
        order.cumulative_filled_qty += fill_qty
        order.remaining_qty -= fill_qty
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

        target_state = OrderState.FILLED if order.remaining_qty == ZERO else OrderState.PARTIAL
        self._transition_order(
            order,
            target_state,
            event_type="FILLED" if target_state == OrderState.FILLED else "PARTIAL_FILL",
            local_utc_ns=fill.fill_ns,
            exchange_event_ns=fill.fill_ns,
        )

        if order.intent_kind == IntentKind.PROTECTIVE_STOP and target_state == OrderState.FILLED:
            prot_list = self.active_protection_by_symbol.get(order.symbol, [])
            if order.client_order_id in prot_list:
                prot_list.remove(order.client_order_id)

        ref_px = fill.reference_px if fill.reference_px is not None else order.reference_px
        slip_bps = compute_realized_slippage_bps(order.side, fill_px, ref_px)
        cov_qty = self.confirmed_protection_qty(order.symbol)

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
            fee_amount=fill.fee_amount,
            fee_asset=fill.fee_asset,
            fee_usdt=fee_usdt,
            arrival_mid=fill.arrival_mid,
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
            protection_covered_qty=cov_qty,
        )
        self.ledger.append_fill(fill_event)
        self.verify_cash_conservation(now_ns=fill.fill_ns)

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
        inserted = self.ledger.append_funding(ev)
        if not inserted:
            return False
        self.cash += record.observed_funding
        self.total_funding_usdt += record.observed_funding
        self.verify_cash_conservation(now_ns=record.settlement_ns)
        return True

    # --- Kill Switches, Disconnect, Halt & UTC Midnight Rollover (Spec 3.4) ---

    def _trigger_halt(self, *, reason: str, now_ns: int, detail: str) -> None:
        self.sticky_halt_reasons.add(reason)
        if self.account_state != AccountState.HALTED:
            self._transition_account(AccountState.HALTED, reason=reason)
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
        """EXEC-07: Disconnect blocks all new risk and enters ``RECOVERY_REQUIRED``."""
        validate_utc_ns(event_ns, name="event_ns")
        self.connection_known = False
        self.unresolved_reconciliation = True
        self.connection_epoch += 1
        if self.account_state != AccountState.HALTED:
            self._transition_account(AccountState.RECOVERY_REQUIRED, reason=reason)
        self.kill_switch_events.append(
            {
                "kind": "DISCONNECT",
                "reason": reason,
                "connection_epoch": self.connection_epoch,
                "event_ns": event_ns,
                "account_state": self.account_state.value,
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

        # 2. UTC daily loss >= 3.5% (adjusted for external cashflows)
        #    -> REDUCE_ONLY + cancel open new-risk orders + emit simulated flatten intents
        if self.day_start_nav > ZERO:
            adjusted_daily_pnl = nav - (self.day_start_nav + self.external_cashflows_today)
            daily_loss_frac = -adjusted_daily_pnl / self.day_start_nav
            if daily_loss_frac >= self.config.daily_loss_limit_fraction:
                self.daily_loss_triggered = True
                triggered.append("DAILY_LOSS_LIMIT_3_5PCT")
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
                                "reason": "DAILY_LOSS_LIMIT_3_5PCT",
                                "event_ns": now_ns,
                            }
                        )
                self.kill_switch_events.append(
                    {
                        "kind": "DAILY_LOSS_LIMIT_3_5PCT",
                        "daily_loss_fraction": str(daily_loss_frac),
                        "nav": str(nav),
                        "day_start_nav": str(self.day_start_nav),
                        "external_cashflows_today": str(self.external_cashflows_today),
                        "canceled_entry_orders": canceled_coids,
                        "event_ns": now_ns,
                        "account_state": self.account_state.value,
                    }
                )

        # 3. Sustained MTM cap breach -> block new risk + record + emit reduce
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
            self._transition_account(AccountState.REDUCE_ONLY, reason="UNCOVERED_PROTECTION")

        return triggered

    @exact_decimal
    def on_utc_midnight_rollover(
        self,
        *,
        new_day_ns: int,
        marks: Mapping[str, Decimal],
        external_cashflow: Decimal = ZERO,
    ) -> dict[str, Any]:
        """Advance UTC day baseline; NEVER auto-clears HALTED / protection / unknown / ledger halts."""
        validate_utc_ns(new_day_ns, name="new_day_ns")
        ext = parse_decimal(external_cashflow, name="external_cashflow")
        if ext != ZERO:
            self.cash += ext
            self.external_cashflows_total += ext
        self.external_cashflows_today = ZERO
        new_nav = self.marked_nav(marks)
        self.day_start_nav = new_nav

        preserved_block_reasons: list[str] = []
        if self.account_state == AccountState.HALTED or self.sticky_halt_reasons:
            preserved_block_reasons.extend(sorted(self.sticky_halt_reasons or {"HALTED"}))
        if self.has_uncovered_protection():
            preserved_block_reasons.append("UNCOVERED_PROTECTION")
        if self.has_submit_unknown_orders():
            preserved_block_reasons.append("SUBMIT_UNKNOWN_ORDERS")
        if self.unresolved_reconciliation or not self.connection_known:
            preserved_block_reasons.append("UNRESOLVED_RECONCILIATION")

        cleared_daily_loss = False
        if not preserved_block_reasons and self.daily_loss_triggered:
            self.daily_loss_triggered = False
            cleared_daily_loss = True
            if self.account_state == AccountState.REDUCE_ONLY:
                self._transition_account(AccountState.READY, reason="UTC_MIDNIGHT_DAILY_LOSS_RESET")

        return {
            "new_day_ns": new_day_ns,
            "new_day_start_nav": str(new_nav),
            "account_state": self.account_state.value,
            "cleared_daily_loss": cleared_daily_loss,
            "preserved_block_reasons": preserved_block_reasons,
        }

    # --- EXEC-08 Exact 7-Step Astra Restart Recovery & Reconciliation ---

    @classmethod
    def restore_from_jsonl(
        cls,
        config: SafetyEngineConfig,
        jsonl_path: Path,
    ) -> ExecutionSafetyEngine:
        """Instantiate a fresh engine restored from append-only JSONL in ``RECOVERY_REQUIRED``."""
        ledger = ExecutionEventLedger.from_jsonl(jsonl_path)
        engine = cls(config, ledger=ledger)
        engine._rebuild_state_from_ledger()
        engine.connection_known = False
        engine.unresolved_reconciliation = True
        engine._transition_account(AccountState.BOOTSTRAP, reason="RESTART_FROM_JSONL")
        engine._transition_account(AccountState.RECOVERY_REQUIRED, reason="PENDING_EXEC08_RECOVERY")
        return engine

    @exact_decimal
    def _rebuild_state_from_ledger(self) -> None:
        """Reconstruct local orders, positions, cash, fees, funding, and protection from ledger."""
        self.cash = self.config.initial_cash
        self.total_signed_trade_cashflow = ZERO
        self.total_fees_usdt = ZERO
        self.total_funding_usdt = ZERO
        self.positions.clear()
        self.position_unit_risk.clear()
        self.position_stop_px.clear()
        self.position_sleeve.clear()
        self.required_protection_qty.clear()
        self.active_protection_by_symbol.clear()
        self.orders.clear()

        intents_by_id = {ie.intent_id: ie for ie in self.ledger.intent_events}

        for oe in self.ledger.order_events:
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

        for coid, order in self.orders.items():
            if order.intent_kind == IntentKind.PROTECTIVE_STOP and order.state in {
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIAL,
            }:
                self.active_protection_by_symbol.setdefault(order.symbol, []).append(coid)

        for fe in self.ledger.fill_events:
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

        for fun in self.ledger.funding_events:
            self.cash += fun.observed_funding
            self.total_funding_usdt += fun.observed_funding

    @exact_decimal
    def run_restart_recovery(
        self,
        observed: ObservedAccountSnapshot,
    ) -> RecoveryResult:
        """Execute the exact 7-step Astra EXEC-08 restart & disconnect recovery sequence."""
        steps: list[RecoveryStepResult] = []
        checkpoint_ns = validate_utc_ns(observed.checkpoint_ns, name="checkpoint_ns")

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

        # Step 2: Restore/verify append-only ledger & sequence counters
        lineage = self.ledger.verify_lineage()
        steps.append(
            RecoveryStepResult(
                step_number=2,
                step_name="RESTORE_LEDGER_AND_SEQ",
                passed=lineage.lineage_complete,
                detail=(
                    f"intents={lineage.intent_count}, orders={lineage.order_event_count}, "
                    f"fills={lineage.fill_count}, non_mono={lineage.non_monotonic_order_seqs}"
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
        # First acknowledge any RESERVED/SUBMIT_UNKNOWN order confirmed on exchange
        for coid, obs_ord in obs_by_coid.items():
            local_ord = self.orders.get(coid)
            if local_ord is None:
                continue
            if local_ord.state in {OrderState.RESERVED, OrderState.SUBMIT_UNKNOWN}:
                if obs_ord.order_state in {
                    OrderState.ACKNOWLEDGED,
                    OrderState.PARTIAL,
                    OrderState.FILLED,
                    OrderState.CANCEL_PENDING,
                }:
                    self.on_order_ack(
                        coid,
                        ack_ns=checkpoint_ns,
                        exchange_event_ns=obs_ord.exchange_event_ns,
                    )
                elif obs_ord.order_state == OrderState.REJECTED:
                    self.on_order_reject(
                        coid,
                        event_ns=checkpoint_ns,
                        reason="RECONCILED_REJECTED",
                        exchange_event_ns=obs_ord.exchange_event_ns,
                    )
                elif obs_ord.order_state in {OrderState.CANCELED, OrderState.EXPIRED}:
                    self.on_cancel_ack(
                        coid,
                        cancel_ack_ns=checkpoint_ns,
                        exchange_event_ns=obs_ord.exchange_event_ns,
                        expired=(obs_ord.order_state == OrderState.EXPIRED),
                    )

        # Dedup & book late fills (EXEC-03)
        for fill in sorted(observed.fills, key=lambda f: (f.fill_ns, f.fill_id)):
            if fill.client_order_id in self.orders:
                res = self.on_fill(fill)
                if res.booked:
                    late_fills_booked += 1
                elif res.duplicate:
                    dup_fills_skipped += 1

        # Reconcile terminal cancels confirmed on exchange after fills are booked
        for coid, obs_ord in obs_by_coid.items():
            local_ord = self.orders.get(coid)
            if local_ord is None or local_ord.state in TERMINAL_ORDER_STATES:
                continue
            if obs_ord.order_state in {OrderState.CANCELED, OrderState.EXPIRED}:
                self.on_cancel_ack(
                    coid,
                    cancel_ack_ns=checkpoint_ns,
                    exchange_event_ns=obs_ord.exchange_event_ns,
                    expired=(obs_ord.order_state == OrderState.EXPIRED),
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

        # Step 5: Verify protection coverage on all open positions
        prot_diff_qty = self.total_uncovered_protection_qty()
        steps.append(
            RecoveryStepResult(
                step_number=5,
                step_name="VERIFY_PROTECTION_COVERAGE",
                passed=(prot_diff_qty == ZERO),
                detail=f"uncovered_protection_qty={prot_diff_qty}",
            )
        )

        # Step 6: Keep unconfirmed SUBMIT_UNKNOWN orders in SUBMIT_UNKNOWN (NEVER assume failed!)
        unknown_ids = self.submit_unknown_order_ids()
        steps.append(
            RecoveryStepResult(
                step_number=6,
                step_name="KEEP_UNKNOWN_ORDERS_UNKNOWN",
                passed=True,
                detail=f"remaining_submit_unknown_count={len(unknown_ids)}",
            )
        )

        # Step 7: Compute exact diffs, emit ReconciliationEvent, enter READY only on zero diffs
        all_syms = set(self.positions) | set(observed.positions)
        position_diff_qty = ZERO
        for sym in all_syms:
            loc_q = self.positions.get(sym, ZERO)
            obs_q = parse_decimal(observed.positions.get(sym, ZERO), name=f"obs_pos[{sym}]")
            position_diff_qty += abs(loc_q - obs_q)

        local_open_ids = {
            coid
            for coid, o in self.orders.items()
            if o.state
            in {
                OrderState.ACKNOWLEDGED,
                OrderState.PARTIAL,
                OrderState.CANCEL_PENDING,
                OrderState.SUBMIT_UNKNOWN,
            }
        }
        obs_open_ids = {
            o.client_order_id
            for o in observed.open_orders
            if o.order_state not in TERMINAL_ORDER_STATES
        }
        open_order_diff_count = len(local_open_ids ^ obs_open_ids)

        cash_diff = self.cash - parse_decimal(observed.cash, name="observed.cash")
        fee_diff = self.total_fees_usdt - parse_decimal(
            observed.total_fees_usdt, name="observed.total_fees_usdt"
        )
        conservation_ok = self.verify_cash_conservation(now_ns=checkpoint_ns)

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
        )

        if not conservation_ok or cash_diff != ZERO or fee_diff != ZERO or self.sticky_halt_reasons:
            severity = ReconciliationSeverity.FATAL
            action = ReconciliationAction.HALT
            if cash_diff != ZERO or fee_diff != ZERO:
                self._trigger_halt(
                    reason="RECONCILE_CASH_OR_FEE_NON_CONSERVATION",
                    now_ns=checkpoint_ns,
                    detail=f"cash_diff={cash_diff}, fee_diff={fee_diff}",
                )
            resolved = False
            resolution_ns = None
        elif prot_diff_qty > ZERO:
            severity = ReconciliationSeverity.CRITICAL
            action = ReconciliationAction.ENTER_REDUCE_ONLY
            if self.account_state != AccountState.REDUCE_ONLY:
                self._transition_account(
                    AccountState.REDUCE_ONLY, reason="EXEC08_UNCOVERED_PROTECTION"
                )
            resolved = False
            resolution_ns = None
        elif position_diff_qty != ZERO or open_order_diff_count > 0 or len(unknown_ids) > 0:
            severity = ReconciliationSeverity.CRITICAL
            action = ReconciliationAction.ENTER_RECOVERY_REQUIRED
            if self.account_state != AccountState.RECOVERY_REQUIRED:
                self._transition_account(
                    AccountState.RECOVERY_REQUIRED,
                    reason="EXEC08_UNRESOLVED_DIFF_OR_UNKNOWN",
                )
            resolved = False
            resolution_ns = None
        else:
            severity = ReconciliationSeverity.INFO
            action = ReconciliationAction.RESUME_READY
            self.connection_known = True
            self.unresolved_reconciliation = False
            if self.account_state != AccountState.READY:
                self._transition_account(AccountState.READY, reason="EXEC08_ZERO_DIFF_READY")
            resolved = True
            resolution_ns = checkpoint_ns

        recon_event = ReconciliationEvent(
            reconcile_id=self._next_event_id("rec"),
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
        self.ledger.append_reconciliation(recon_event)

        steps.append(
            RecoveryStepResult(
                step_number=7,
                step_name="ENTER_READY_ONLY_ON_ZERO_DIFF",
                passed=zero_diff,
                detail=(
                    f"zero_diff={zero_diff}, final_state={self.account_state.value}, "
                    f"pos_diff={position_diff_qty}, open_ord_diff={open_order_diff_count}, "
                    f"cash_diff={cash_diff}, fee_diff={fee_diff}, prot_diff={prot_diff_qty}"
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
