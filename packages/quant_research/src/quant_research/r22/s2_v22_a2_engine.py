"""Unified 5m Decimal Shared-Margin Replay Engine (R2.2 Stage 2 Deliverable A2).

Implements S2_HYBRID_ML_PLAN.md §3 A2 with a lean, first-principles chronological 5m loop:
  - Single authoritative Decimal posting stream for cash, positions, fees, impact, and funding
    (zero second shadow cash ledger feeding decisions).
  - Global chronological 5m bar interleaving across all symbols (open -> off-grid funding ->
    intrabar probes -> close/on-grid funding -> daily-loss check -> UTC midnight rollover ->
    decision) so intratrade interventions operate strictly causally without knowing future outcomes.
  - Direct integration with accepted ``exec_lab`` (``contracts``, ``filters``, ``ledger``,
    ``state_machine``) for effective-dated filter/lot/tick rounding, order state transitions,
    reduce-only and protective-stop coverage invariants, and persistent UTC daily-loss locks
    (``D0`` / ``D1`` / ``D2`` across ``3.5% / 6.0% / 8.0% / 10.0%``).
  - Explicit risk-tier bindings (``P`` / ``MOD_175``, ``O`` / Owner ``AGG_75``, ``AGG+Batch``)
    logging ``request -> grant -> rounded fill`` and ``held + pending`` exposure without ever
    rounding up to meet a minimum.
  - Minimal, direct policy callbacks (``entry``, ``exit``, ``fill``, ``risk``) ready for Stage 1
    mechanisms, Deliverable C1 causal Maker bounds, and Stage 4 L3 joint replay.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from .exec_lab.contracts import (
    NS_PER_MS,
    DataDomain,
    ExecutionDisabledError,
    ExecutionSinkKind,
    IntentKind,
    LiquidityRole,
    ObservedFillRecord,
    ObservedFundingRecord,
    OrderState,
    OrderType,
    RiskLockKind,
    SignalIntent,
    StateMachineViolationError,
    TimeInForce,
    TradeMode,
    resolve_trade_mode,
    validate_data_domain,
)
from .exec_lab.filters import (
    HISTORICAL_FILTER_SCHEDULES,
    EffectiveFilterSpec,
    FilterSchedule,
    floor_qty_to_grid,
    quantize_stop_adverse,
    resolve_effective_filter,
)
from .exec_lab.ledger import ExecutionEventLedger, RiskStateEvent
from .exec_lab.state_machine import (
    ALLOWED_ORDER_TRANSITIONS,
    UTC_DAY_NS,
    ExecutionSafetyEngine,
    SafetyEngineConfig,
)
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_START_MS,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import (
    COSTS,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    make_short72_paths,
)
from .s2_v20_port_engine import (
    CLOSE,
    FUND,
    HIGH,
    INITIAL,
    LOW,
    OPEN,
    PHASES,
    PortfolioResult,
    Ticket,
    Trade,
)
from .s2_v20_port_risk import (
    FLOOR,
    TIERS,
    Allocation,
    Exposure,
    PortfolioRiskSpec,
    Request,
    allocate_batch,
)

BASE, ADV = COSTS
_ONE = D("1")
_HALF = D("0.5")
_BPS = D("10000")
_FLOAT_GUARD = 1e-9

DailyLossMode = Literal["D0", "D1", "D2"]
DAILY_LOSS_FRONTIER: tuple[Decimal, ...] = (D("0.035"), D("0.06"), D("0.08"), D("0.10"))


# ---------------------------------------------------------------------------
# Explicit Risk-Tier Bindings & Engine Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskTierBinding:
    """Explicit portfolio risk tier binding (request -> grant -> rounded fill)."""

    name: str
    spec: PortfolioRiskSpec
    batch_weight: bool
    sync_risk: Decimal
    isolated_risk: Decimal

    def __post_init__(self) -> None:
        if self.sync_risk <= ZERO or self.isolated_risk <= ZERO:
            raise ResearchError(f"Non-positive tier risk on {self.name}")
        if self.isolated_risk > self.sync_risk:
            raise ResearchError(f"isolated_risk > sync_risk on {self.name}")

    def base_target_for_batch(self, same_side_batch: int) -> Decimal:
        if not self.batch_weight:
            return self.sync_risk
        return self.sync_risk if same_side_batch >= 2 else self.isolated_risk


RISK_TIERS: dict[str, RiskTierBinding] = {
    # P (MOD_175): 1.75% sync / 0.875% isolated, caps 5.25/5.25/8.75%, 5x gross
    "P": RiskTierBinding(
        name="P",
        spec=TIERS["PORT_MOD_175"],
        batch_weight=True,
        sync_risk=D("0.0175"),
        isolated_risk=D("0.00875"),
    ),
    "MOD_175": RiskTierBinding(
        name="P",
        spec=TIERS["PORT_MOD_175"],
        batch_weight=True,
        sync_risk=D("0.0175"),
        isolated_risk=D("0.00875"),
    ),
    # O (Owner reference): flat 2.5%, AGG_75 caps 7.5/7.5/10%, 5x gross
    "O": RiskTierBinding(
        name="O",
        spec=TIERS["PORT_AGG_75"],
        batch_weight=False,
        sync_risk=D("0.025"),
        isolated_risk=D("0.025"),
    ),
    "AGG_75": RiskTierBinding(
        name="O",
        spec=TIERS["PORT_AGG_75"],
        batch_weight=False,
        sync_risk=D("0.025"),
        isolated_risk=D("0.025"),
    ),
    # AGG+Batch: 2.5% sync / 1.25% isolated, AGG_75 caps 7.5/7.5/10%, 5x gross
    "AGG+Batch": RiskTierBinding(
        name="AGG+Batch",
        spec=TIERS["PORT_AGG_75"],
        batch_weight=True,
        sync_risk=D("0.025"),
        isolated_risk=D("0.0125"),
    ),
}


_DEFAULT_DAILY_LOSS_LIMIT = D("0.035")


@dataclass(frozen=True)
class DailyLossConfig:
    """Parameterized UTC daily-loss overlay (D0 / D1 / D2)."""

    mode: DailyLossMode = "D0"
    limit_fraction: Decimal = _DEFAULT_DAILY_LOSS_LIMIT
    lock_jsonl_path: Path | None = None
    adverse_intrabar_mark_check: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ("D0", "D1", "D2"):
            raise ResearchError(f"Unsupported daily_loss mode: {self.mode!r}")
        if not (ZERO < self.limit_fraction <= _ONE):
            raise ResearchError(f"Invalid daily_loss limit_fraction: {self.limit_fraction!r}")


@dataclass(frozen=True)
class UnifiedEngineConfig:
    """Configuration for one chronological 5m shared-margin replay."""

    tier: RiskTierBinding = field(default_factory=lambda: RISK_TIERS["P"])
    adverse: bool = True
    initial_cash: Decimal = INITIAL
    start_ms: int = OOS_START_MS
    daily_loss: DailyLossConfig = field(default_factory=DailyLossConfig)
    data_domain: DataDomain = DataDomain.DEV_REPLAY
    filter_schedules: Mapping[str, FilterSchedule] = HISTORICAL_FILTER_SCHEDULES
    sleeves: Mapping[str, str] | None = None
    enforce_purge_window: bool = True
    require_dev_calendar: bool = True
    verify_exec_lab_safety: bool = False
    external_cashflows: Mapping[int, tuple[Decimal, str]] | None = None
    initial_unrelated_locks: tuple[str, ...] = ()
    restore_locks_from_jsonl: Path | None = None
    asset_paths: Mapping[str, V15AssetPath] | None = None

    def __post_init__(self) -> None:
        if self.initial_cash <= ZERO:
            raise ResearchError(f"initial_cash must be positive, got {self.initial_cash!r}")
        if self.start_ms % MS_5M != 0:
            raise ResearchError(f"start_ms must be 5m-aligned, got {self.start_ms}")


# ---------------------------------------------------------------------------
# Authoritative Posting Stream & Order/Episode State
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UnifiedPosting:
    """One authoritative Decimal mutation in the single shared posting stream."""

    seq: int
    slot: int
    time_ms: int
    asset: str
    phase: str  # OPEN | EXIT | MAKER_EXIT | PROTECTIVE | FORCED | FUNDING | EXTERNAL_CASHFLOW
    dc: Decimal
    dq: Decimal
    cash_after: Decimal
    qty_after: Decimal
    reference: Decimal
    exec_price: Decimal
    fee: Decimal
    impact: Decimal
    funding: Decimal
    mark: Decimal
    order_key: str
    episode_id: str | None = None


@dataclass
class EngineOrder:
    """Live order tracked with ``exec_lab`` OrderState transitions and protection semantics."""

    key: str
    asset: str
    side: int
    intent_kind: IntentKind
    order_type: OrderType
    tif: TimeInForce
    reduce_only: bool
    post_only: bool
    original_qty: Decimal
    filled_qty: Decimal
    active_ms: int
    cancel_ms: int | None = None
    stop_px: Decimal | None = None
    limit_px: Decimal | None = None
    unit_risk: Decimal = ZERO
    sleeve: str = "A"
    state: OrderState = OrderState.CREATED
    episode_id: str = ""
    safety_coid: str | None = None
    reason: str = ""
    # Passive Maker metadata (used by C1 fill callback)
    anchor_bar_k0: int | None = None
    first_eligible_k: int | None = None
    ttl_bars: int = 0
    maker_fee_rate: Decimal = ZERO
    maker_cap_qty: Decimal | None = None  # optional queue/partial fill cap
    maker_filled_qty: Decimal = ZERO
    is_cancel_race_pending: bool = False
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def remaining(self) -> Decimal:
        return self.original_qty - self.filled_qty

    def transition(self, target: OrderState) -> None:
        if target == self.state:
            return
        if target not in ALLOWED_ORDER_TRANSITIONS[self.state]:
            raise StateMachineViolationError(
                f"Illegal order transition on {self.key}: {self.state.value} -> {target.value}"
            )
        self.state = target


@dataclass
class DeferredEntry:
    """Deferred signal waiting for exact t+5m confirmation (e.g. ALPHA-04 E)."""

    asset: str
    signal: L3Signal
    origin_ms: int
    confirm_ms: int
    same_side_batch: int
    raw_batch: int
    target_risk: Decimal
    frozen_stop: Decimal
    ch12_high: Decimal
    ch12_low: Decimal
    sleeve: str
    decision_row: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class ActiveEpisode:
    """Causal per-symbol open/pending trade state evolved strictly forward on the 5m clock."""

    ep_id: str
    asset: str
    signal: L3Signal
    path: V15AssetPath
    ticket: Ticket
    origin_ms: int
    submit_ms: int
    side: int
    planned_qty: Decimal
    stop_px: Decimal
    stop_px_float: float
    signal_close: Decimal
    entry_atr: Decimal
    cap_ms: int
    protect_after_ms: int | None
    x3_checkpoints: frozenset[int]
    first_eligible_bar_close_ms: int
    decision_row: dict[str, Any]
    ch12_high: Decimal | None = None
    ch12_low: Decimal | None = None
    # Dynamic causal state
    qty: Decimal = ZERO
    open_qty_sum: Decimal = ZERO
    open_ref_notional_sum: Decimal = ZERO
    late_fill_qty: Decimal = ZERO
    cancel_requested_ms: int | None = None
    first_fill_ms: int | None = None
    stopped: bool = False
    triggered: bool = False
    flattening: bool = False
    flatten_seq: int = 0
    exit_reason: str = ""
    blocked_slots: int = 0
    capacity_clipped: bool = False
    mark_gap_exposed: bool = False
    x3_last_4h_close: Decimal = ZERO
    prot_best_close: Decimal | None = None
    free_decision_ms: int = 0
    resolution_ms: int = -1
    # Exact Decimal attribution accumulated directly from authoritative postings
    gross_usdt: Decimal = ZERO
    fees_usdt: Decimal = ZERO
    impact_usdt: Decimal = ZERO
    funding_usdt: Decimal = ZERO
    turnover_usdt: Decimal = ZERO
    margin_ms: Decimal = ZERO
    last_margin_ts_ms: int = 0
    last_margin_usdt: Decimal = ZERO
    # Slices of the single authoritative posting stream tagged to this episode
    postings: list[tuple[int, Decimal, Decimal]] = field(default_factory=list)
    cash_qty_checkpoints: list[tuple[int, Decimal, Decimal]] = field(default_factory=list)
    # Protective stop coverage record (exec_lab P0-02 invariant)
    protective_stop_active: bool = False
    protective_stop_qty: Decimal = ZERO
    protective_stop_coid: str | None = None
    protective_stop_seq: int = 0
    # Per-episode callback scratch state (e.g. Xfast streak, C1 Maker telemetry)
    cb_state: dict[str, Any] = field(default_factory=dict)

    @property
    @exact
    def entry_vwap(self) -> Decimal | None:
        if self.open_qty_sum <= ZERO:
            return None
        return self.open_ref_notional_sum / self.open_qty_sum


# ---------------------------------------------------------------------------
# Composable Policy Callback Protocols (entry, exit, fill, risk)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntryDirective:
    action: Literal["ADMIT", "DEFER", "SKIP"] = "ADMIT"
    defer_until_ms: int | None = None
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EntryContext:
    now_ms: int
    asset: str
    signal: L3Signal
    tape: Tape5m
    same_side_batch: int
    raw_batch: int
    busy_assets: frozenset[str]
    nav: Decimal
    held_plus_pending: Exposure


@dataclass(frozen=True)
class DeferredConfirmContext:
    now_ms: int
    deferred: DeferredEntry
    tape: Tape5m
    path: V15AssetPath
    nav: Decimal
    held_plus_pending: Exposure
    eff_filter: EffectiveFilterSpec


@dataclass(frozen=True)
class RiskContext:
    now_ms: int
    batch_signals: Mapping[str, L3Signal]
    tapes: Mapping[str, Tape5m]
    same_side_counts: Mapping[int, int]
    tier: RiskTierBinding
    nav: Decimal
    held_plus_pending: Exposure


@dataclass(frozen=True)
class ExitContext:
    now_ms: int
    bar_idx: int
    bar_close: Decimal
    episode: ActiveEpisode
    tape: Tape5m
    prev_4h_close: Decimal


@dataclass(frozen=True)
class ExitDirective:
    should_exit: bool
    reason: str = ""
    passive_eligible: bool = True


@dataclass(frozen=True)
class ExitIntentContext:
    now_ms: int
    bar_idx: int
    episode: ActiveEpisode
    tape: Tape5m
    exit_reason: str
    eff_filter: EffectiveFilterSpec
    remaining_qty: Decimal


@dataclass(frozen=True)
class ExitFillPlan:
    mode: Literal["TAKER", "PASSIVE_MAKER"] = "TAKER"
    limit_px: Decimal | None = None
    anchor_bar_k0: int | None = None
    first_eligible_k: int | None = None
    ttl_bars: int = 0
    maker_fee_rate: Decimal = ZERO
    maker_cap_qty: Decimal | None = None
    skip_reason: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PassiveBarContext:
    k: int
    open_ms: int
    close_ms: int
    order: EngineOrder
    episode: ActiveEpisode
    tape: Tape5m
    rem_cap: Decimal
    tradable: bool
    stop_hit_this_bar: bool


@dataclass(frozen=True)
class PassiveAction:
    action: Literal[
        "CONTINUE",
        "POST_ONLY_REJECT_TAKER",
        "FILL_MAKER",
        "CANCEL_TO_TAKER",
        "RACE_FILL_THEN_TAKER",
    ] = "CONTINUE"
    fill_qty: Decimal = ZERO
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class EntryPolicy(Protocol):
    def on_clock(self, ctx: EntryContext) -> EntryDirective: ...

    def on_deferred_confirm(self, ctx: DeferredConfirmContext) -> EntryDirective: ...


class RiskPolicy(Protocol):
    def adjust_batch_targets(
        self, ctx: RiskContext, base_targets: dict[str, Decimal]
    ) -> dict[str, Decimal]: ...


class ExitPolicy(Protocol):
    def on_bar_close(self, ctx: ExitContext) -> ExitDirective | None: ...


class FillPolicy(Protocol):
    def on_exit_intent(self, ctx: ExitIntentContext) -> ExitFillPlan: ...

    def on_passive_open(self, ctx: PassiveBarContext) -> PassiveAction: ...

    def on_passive_probe(self, ctx: PassiveBarContext, probe_field: str) -> PassiveAction: ...

    def on_passive_close(self, ctx: PassiveBarContext) -> PassiveAction: ...


@dataclass(frozen=True)
class PolicyCallbacks:
    """Direct, optional policy hooks for Stage 1 alpha mechanisms, C1 Maker, and Stage 4 L3."""

    entry: EntryPolicy | None = None
    exit: ExitPolicy | None = None
    fill: FillPolicy | None = None
    risk: RiskPolicy | None = None


# ---------------------------------------------------------------------------
# Persistent UTC Daily-Loss & Safety Lock Controller (exec_lab integration)
# ---------------------------------------------------------------------------


class _DailyLossLockController:
    """Manages persistent UTC daily-loss locks, rollover & restart recovery via ``exec_lab``.

    Reads authoritative NAV strictly from the single shared posting stream (never maintains a
    divergent shadow cash ledger feeding decisions). Persists durable ``RiskStateEvent`` records
    to ``exec_lab.ledger.ExecutionEventLedger`` so locks, halts, external cashflows, and UTC day
    state survive process restarts and obey P0-03 monotonic UTC midnight rules.
    """

    def __init__(
        self,
        *,
        cfg: DailyLossConfig,
        initial_cash: Decimal,
        start_ms: int,
        initial_unrelated_locks: tuple[str, ...] = (),
        restore_from_jsonl: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.ledger = (
            ExecutionEventLedger.from_jsonl(restore_from_jsonl)
            if restore_from_jsonl is not None and restore_from_jsonl.exists()
            else ExecutionEventLedger(jsonl_path=cfg.lock_jsonl_path)
        )
        if restore_from_jsonl is not None and cfg.lock_jsonl_path is not None:
            # Ensure subsequent appends target the configured jsonl path
            self.ledger._jsonl_path = cfg.lock_jsonl_path

        self.day_start_nav: Decimal = initial_cash
        self.external_cashflows_total: Decimal = ZERO
        self.external_cashflows_today: Decimal = ZERO
        self.last_utc_day: int = (start_ms * NS_PER_MS) // UTC_DAY_NS
        self.active_risk_locks: dict[str, dict[str, Any]] = {}
        self.sticky_halt_reasons: set[str] = set()
        self.seen_cashflow_ids: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self._event_seq: int = 0
        self._monotonic_ns: int = 1_000_000_000

        if restore_from_jsonl is not None and restore_from_jsonl.exists():
            self._replay_persisted_risk_events()

        for lock_name in initial_unrelated_locks:
            if lock_name not in self.active_risk_locks:
                self.activate_lock(
                    lock_name,
                    now_ms=start_ms,
                    reason=f"INITIAL_{lock_name}",
                    detail="Injected unrelated fault lock",
                )

    def _replay_persisted_risk_events(self) -> None:
        for rse in self.ledger.risk_state_events:
            self._event_seq += 1
            if rse.local_monotonic_ns is not None:
                self._monotonic_ns = max(self._monotonic_ns, rse.local_monotonic_ns)
            if rse.utc_day is not None:
                self.last_utc_day = max(self.last_utc_day, rse.utc_day)
            if rse.day_start_nav is not None and rse.event_kind != "EXTERNAL_CASHFLOW":
                self.day_start_nav = rse.day_start_nav
            if rse.event_kind == "RISK_LOCK_SET" and rse.lock_name:
                self.active_risk_locks[rse.lock_name] = {
                    "lock_name": rse.lock_name,
                    "reason": rse.reason,
                    "detail": rse.detail,
                    "triggered_ms": rse.event_ns // NS_PER_MS,
                    "triggered_utc_day": rse.event_ns // UTC_DAY_NS,
                }
            elif rse.event_kind == "RISK_LOCK_CLEARED" and rse.lock_name:
                self.active_risk_locks.pop(rse.lock_name, None)
            elif rse.event_kind == "STICKY_HALT_SET" and rse.lock_name:
                self.sticky_halt_reasons.add(rse.lock_name)
            elif rse.event_kind == "EXTERNAL_CASHFLOW":
                if rse.cashflow_id is not None:
                    if rse.cashflow_id in self.seen_cashflow_ids:
                        continue
                    self.seen_cashflow_ids.add(rse.cashflow_id)
                self.external_cashflows_total += rse.amount
                self.external_cashflows_today += rse.amount
            elif rse.event_kind == "UTC_MIDNIGHT_ROLLOVER":
                self.external_cashflows_today = ZERO
                if rse.day_start_nav is not None:
                    self.day_start_nav = rse.day_start_nav

    @property
    def daily_loss_locked(self) -> bool:
        return RiskLockKind.DAILY_LOSS_LIMIT.value in self.active_risk_locks

    @property
    def blocks_new_risk(self) -> bool:
        return bool(self.active_risk_locks) or bool(self.sticky_halt_reasons)

    def _next_meta(self) -> tuple[str, int]:
        self._event_seq += 1
        self._monotonic_ns += 1_000
        return f"rsk_a2_{self._event_seq:07d}", self._monotonic_ns

    def activate_lock(
        self,
        lock_name: str,
        *,
        now_ms: int,
        reason: str,
        detail: str = "",
    ) -> bool:
        if lock_name in self.active_risk_locks:
            return False
        now_ns = now_ms * NS_PER_MS
        utc_day = now_ns // UTC_DAY_NS
        ev_id, mono_ns = self._next_meta()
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
                processing_ns=now_ns,
                utc_day=utc_day,
                connection_epoch=1,
            )
        )
        self.active_risk_locks[lock_name] = {
            "lock_name": lock_name,
            "reason": reason,
            "detail": detail,
            "triggered_ms": now_ms,
            "triggered_utc_day": utc_day,
        }
        self.events.append(
            {
                "kind": "RISK_LOCK_SET",
                "lock_name": lock_name,
                "time_ms": now_ms,
                "utc_day": utc_day,
                "reason": reason,
                "detail": detail,
                "day_start_nav": str(self.day_start_nav),
            }
        )
        return True

    def record_external_cashflow(
        self,
        amount: Decimal,
        *,
        now_ms: int,
        cashflow_id: str,
    ) -> bool:
        if cashflow_id in self.seen_cashflow_ids:
            return False
        now_ns = now_ms * NS_PER_MS
        utc_day = now_ns // UTC_DAY_NS
        ev_id, mono_ns = self._next_meta()
        new_total = self.external_cashflows_total + amount
        new_today = self.external_cashflows_today + amount
        inserted = self.ledger.append_risk_state(
            RiskStateEvent(
                event_id=ev_id,
                event_ns=now_ns,
                event_kind="EXTERNAL_CASHFLOW",
                reason="EXTERNAL_CASHFLOW",
                amount=amount,
                day_start_nav=self.day_start_nav,
                external_cashflows_total=new_total,
                external_cashflows_today=new_today,
                local_monotonic_ns=mono_ns,
                processing_ns=now_ns,
                utc_day=utc_day,
                connection_epoch=1,
                cashflow_id=cashflow_id,
            )
        )
        if not inserted:
            return False
        self.seen_cashflow_ids.add(cashflow_id)
        self.external_cashflows_total = new_total
        self.external_cashflows_today = new_today
        self.events.append(
            {
                "kind": "EXTERNAL_CASHFLOW",
                "time_ms": now_ms,
                "amount": str(amount),
                "cashflow_id": cashflow_id,
            }
        )
        return True

    @exact
    def check_daily_loss(self, *, nav: Decimal, now_ms: int) -> tuple[bool, Decimal]:
        """Evaluate UTC daily loss net of external cashflows; return (newly_triggered, loss_frac)."""
        if self.cfg.mode == "D0" or self.day_start_nav <= ZERO:
            return False, ZERO
        adjusted_pnl = nav - (self.day_start_nav + self.external_cashflows_today)
        loss_frac = -adjusted_pnl / self.day_start_nav
        if loss_frac >= self.cfg.limit_fraction and not self.daily_loss_locked:
            newly = self.activate_lock(
                RiskLockKind.DAILY_LOSS_LIMIT.value,
                now_ms=now_ms,
                reason=f"DAILY_LOSS_{self.cfg.mode}:{loss_frac:.6f}",
                detail=(
                    f"nav={nav}, day_start_nav={self.day_start_nav}, "
                    f"ext_today={self.external_cashflows_today}, limit={self.cfg.limit_fraction}"
                ),
            )
            return newly, loss_frac
        return False, loss_frac

    @exact
    def on_utc_midnight_rollover(
        self,
        *,
        new_day_ms: int,
        closing_nav: Decimal,
        has_uncovered_protection: bool = False,
    ) -> dict[str, Any]:
        """P0-03 monotonic UTC midnight rollover: settle closing day first, release only if clean."""
        new_day_ns = new_day_ms * NS_PER_MS
        new_utc_day = new_day_ns // UTC_DAY_NS
        if new_utc_day < self.last_utc_day:
            raise StateMachineViolationError(
                f"P0-03 stale UTC rollover rejected: {new_utc_day} < {self.last_utc_day}"
            )
        if new_utc_day == self.last_utc_day:
            return {
                "utc_day": new_utc_day,
                "day_start_nav": str(self.day_start_nav),
                "cleared_daily_loss": False,
                "idempotent_noop": True,
                "active_locks": sorted(self.active_risk_locks),
            }

        preserved: list[str] = []
        if self.sticky_halt_reasons:
            preserved.extend(sorted(self.sticky_halt_reasons))
        if has_uncovered_protection:
            preserved.append("UNCOVERED_PROTECTION")
        other_locks = sorted(
            k for k in self.active_risk_locks if k != RiskLockKind.DAILY_LOSS_LIMIT.value
        )
        preserved.extend(other_locks)

        dl_lock = self.active_risk_locks.get(RiskLockKind.DAILY_LOSS_LIMIT.value)
        if dl_lock is not None and new_utc_day <= int(dl_lock["triggered_utc_day"]):
            preserved.append("SAME_UTC_DAY_DAILY_LOSS_LOCK")

        will_clear = self.daily_loss_locked and (not preserved)
        tx_events: list[RiskStateEvent] = []
        if will_clear:
            ev_id, mono_ns = self._next_meta()
            tx_events.append(
                RiskStateEvent(
                    event_id=ev_id,
                    event_ns=new_day_ns,
                    event_kind="RISK_LOCK_CLEARED",
                    lock_name=RiskLockKind.DAILY_LOSS_LIMIT.value,
                    reason="UTC_MIDNIGHT_DAILY_LOSS_RESET",
                    day_start_nav=closing_nav,
                    external_cashflows_total=self.external_cashflows_total,
                    external_cashflows_today=ZERO,
                    local_monotonic_ns=mono_ns,
                    processing_ns=new_day_ns,
                    utc_day=new_utc_day,
                    connection_epoch=1,
                )
            )
        ev_id2, mono_ns2 = self._next_meta()
        tx_events.append(
            RiskStateEvent(
                event_id=ev_id2,
                event_ns=new_day_ns,
                event_kind="UTC_MIDNIGHT_ROLLOVER",
                reason="UTC_MIDNIGHT_ROLLOVER",
                detail=f"cleared_daily_loss={will_clear},preserved={preserved}",
                day_start_nav=closing_nav,
                external_cashflows_total=self.external_cashflows_total,
                external_cashflows_today=ZERO,
                local_monotonic_ns=mono_ns2,
                processing_ns=new_day_ns,
                utc_day=new_utc_day,
                connection_epoch=1,
            )
        )
        self.ledger.append_risk_state_transaction(tx_events)
        self.day_start_nav = closing_nav
        self.external_cashflows_today = ZERO
        self.last_utc_day = new_utc_day
        if will_clear:
            self.active_risk_locks.pop(RiskLockKind.DAILY_LOSS_LIMIT.value, None)

        rec = {
            "kind": "UTC_MIDNIGHT_ROLLOVER",
            "time_ms": new_day_ms,
            "utc_day": new_utc_day,
            "day_start_nav": str(closing_nav),
            "cleared_daily_loss": will_clear,
            "preserved_block_reasons": preserved,
            "active_locks": sorted(self.active_risk_locks),
            "idempotent_noop": False,
        }
        if will_clear or preserved or self.cfg.mode != "D0":
            self.events.append(rec)
        return rec


# ---------------------------------------------------------------------------
# Unified Replay Result
# ---------------------------------------------------------------------------


@dataclass
class UnifiedReplayResult:
    """Complete output of one chronological 5m unified replay."""

    trades: list[Trade]
    decisions: list[dict[str, Any]]
    postings: tuple[UnifiedPosting, ...]
    final_cash: Decimal
    final_nav: Decimal
    initial_cash: Decimal
    external_cashflows_total: Decimal
    gross_usdt: Decimal
    fees_usdt: Decimal
    impact_usdt: Decimal
    funding_usdt: Decimal
    turnover_usdt: Decimal
    start_ms: int
    bars: int
    insolvent: bool
    insolvency_ms: int | None
    daily_loss_events: list[dict[str, Any]]
    active_risk_locks_end: dict[str, dict[str, Any]]
    lock_ledger: ExecutionEventLedger
    safety_audit: dict[str, Any]
    daily_equity: list[dict[str, Any]]

    def actions(self) -> dict[tuple[int, str], bool]:
        return {(d["ms"], d["asset"]): d["status"] != "BLOCKED" for d in self.decisions}

    def to_portfolio_result(self) -> PortfolioResult:
        ordered_trades = sorted(
            self.trades, key=lambda tr: (tr.episode.decision_ms, tr.episode.asset)
        )
        return PortfolioResult(
            trades=ordered_trades,
            decisions=self.decisions,
            final_nav=self.final_nav,
            start_ms=self.start_ms,
            bars=self.bars,
        )


# ---------------------------------------------------------------------------
# Unified 5m Chronological Shared-Margin Replay Engine
# ---------------------------------------------------------------------------


@exact
def _prepare_entry_request(
    *,
    asset: str,
    decision_ms: int,
    perp_close: Decimal,
    mark_close: Decimal | None,
    atr_4h: Decimal | None,
    side: int,
    nav: Decimal,
    target: Decimal,
    sleeve: str,
    path: V15AssetPath,
    filter_schedules: Mapping[str, FilterSchedule],
    frozen_stop: Decimal | None = None,
) -> tuple[Decimal | None, Decimal, Request | None, EffectiveFilterSpec | None, str | None]:
    """Build exact Decimal entry stop, unit risk, and Request using ``exec_lab.filters``."""
    eff = resolve_effective_filter(asset, decision_ms, schedules=filter_schedules)
    if eff is None:
        return None, ZERO, None, None, "FILTER_UNAVAILABLE"
    if nav <= ZERO:
        return None, ZERO, None, eff, "NONPOSITIVE_NAV"
    if mark_close is None or mark_close <= ZERO:
        return None, ZERO, None, eff, "MISSING_MARK"
    if frozen_stop is not None:
        stop_px = frozen_stop
    else:
        if atr_4h is None or atr_4h <= ZERO:
            return None, ZERO, None, eff, "NO_ATR"
        raw_stop = perp_close - Decimal(side) * path.config.stop_atr_mult * atr_4h
        if raw_stop <= ZERO:
            return None, ZERO, None, eff, "NONPOSITIVE_STOP"
        try:
            stop_px = quantize_stop_adverse(raw_stop, eff.tick_size, side=side)
        except (ResearchError, ValueError, ArithmeticError):
            return None, ZERO, None, eff, "NONPOSITIVE_STOP"
        if stop_px <= ZERO:
            return None, ZERO, None, eff, "NONPOSITIVE_STOP"

    quote_px, _ = path.execution.quote(perp_close, side)
    if (mark_close - stop_px) * side <= ZERO or (quote_px - stop_px) * side <= ZERO:
        return stop_px, ZERO, None, eff, "INVALID_STOP_SIDE"

    unit = abs(quote_px - stop_px)
    if unit <= ZERO:
        return stop_px, ZERO, None, eff, "INVALID_STOP_SIDE"

    # Verify at least minimum legal lot clears 1x single-asset budget & margin at decision
    budget = nav * path.config.risk_fraction
    risk_qty = budget / unit
    lev_qty = nav * path.config.max_leverage / mark_close
    check_qty = floor_qty_to_grid(min(risk_qty, lev_qty), eff.effective_grid)
    if check_qty < eff.min_qty or check_qty * perp_close < eff.min_notional:
        return stop_px, unit, None, eff, "FILTER"

    m_price, m_fee = path.execution.quote(mark_close, side)
    req_per_coin = mark_close * path.terms.initial + abs(m_price - mark_close) + m_fee
    if check_qty * req_per_coin > nav:
        return stop_px, unit, None, eff, "REJECTED_MARGIN"

    step = eff.lot_step * unit / nav
    minimum = max(eff.min_qty, eff.min_notional / perp_close) * unit / nav
    request = Request(
        side=side,
        target=target,
        leverage_per_risk=mark_close / unit,
        sleeve=sleeve,
        step=step,
        minimum=minimum,
    )
    return stop_px, unit, request, eff, None


@exact
def run_unified_replay(
    tapes: Mapping[str, Tape5m],
    signals: Mapping[str, Sequence[L3Signal]],
    config: UnifiedEngineConfig | None = None,
    *,
    callbacks: PolicyCallbacks | None = None,
    pinned: PortfolioResult | UnifiedReplayResult | None = None,
) -> UnifiedReplayResult:
    """Run one chronological 5m Decimal shared-margin replay with single authoritative postings."""
    cfg = config or UnifiedEngineConfig()
    cbs = callbacks or PolicyCallbacks()

    # Fail-closed TRADE_MODE guard (offline R&D only)
    if resolve_trade_mode() == TradeMode.ENABLED:
        raise ExecutionDisabledError("Unified offline replay requires TRADE_MODE=DISABLED")

    if not tapes or set(signals) != set(tapes):
        raise ResearchError("Missing portfolio input or mismatched tape/signal keys")
    assets = tuple(sorted(tapes.keys()))
    ends = {t.last_close_ms for t in tapes.values()}
    if len(ends) != 1:
        raise ResearchError(f"Misaligned tape endpoints: {sorted(ends)}")
    end_ms = ends.pop()
    if cfg.data_domain == DataDomain.DEV_REPLAY:
        validate_data_domain(DataDomain.DEV_REPLAY, available_ms=end_ms - 1)
    elif cfg.data_domain == DataDomain.SEALED_HOLDOUT:
        validate_data_domain(DataDomain.SEALED_HOLDOUT)

    start_ms = cfg.start_ms
    total_bars = (end_ms - start_ms) // MS_5M
    if total_bars < 2:
        raise ResearchError("Tape window requires at least 2 bars after start_ms")

    paths: dict[str, V15AssetPath] = {}
    start_bars: dict[str, int] = {}
    schedule: dict[int, dict[str, L3Signal]] = defaultdict(dict)
    for a in assets:
        tape = tapes[a]
        if tape.asset != a:
            raise ResearchError(f"Tape asset mismatch: {tape.asset} != {a}")
        k0 = tape.bar_index_for_open(start_ms)
        if k0 < 1:
            raise ResearchError(f"Asset {a} requires at least 1 warmup bar before start_ms")
        start_bars[a] = k0
        if cfg.asset_paths is not None and a in cfg.asset_paths:
            paths[a] = cfg.asset_paths[a]
        else:
            paths[a] = make_short72_paths(a)[int(cfg.adverse)]
        for sig in signals[a]:
            t = int(sig.decision_ms)
            if cfg.data_domain == DataDomain.DEV_REPLAY:
                validate_data_domain(DataDomain.DEV_REPLAY, available_ms=t)
            if cfg.require_dev_calendar and not (
                start_ms <= t < OOS_72H_FULL_DAY_END_EXCL_MS and t % MS_4H == 0
            ):
                raise ResearchError(f"Out-of-calendar signal {a} at {t}")
            if cfg.enforce_purge_window and t + PURGE_72H_MS >= DEV_CUTOFF_MS:
                raise ResearchError(f"Purge violation on {a} at {t}")
            if tape.bar_index_for_open(t) != sig.bar_idx or a in schedule[t]:
                raise ResearchError(f"Duplicate or misaligned signal {a} at {t}")
            schedule[t][a] = sig

    # Precompute funding cursors per asset strictly > start_ms
    f_cursors: dict[str, int] = {}
    f_lens: dict[str, int] = {}
    for a in assets:
        ft = tapes[a].ft
        f_cursors[a] = int(np.searchsorted(ft, start_ms, side="right"))
        f_lens[a] = len(ft)

    plans: dict[tuple[int, str], dict[str, Any]] = {}
    if pinned is not None:
        plans = {(int(d["ms"]), str(d["asset"])): d for d in pinned.decisions}

    # --- Single Authoritative Accounting State ---
    cash: Decimal = cfg.initial_cash
    positions: dict[str, Decimal] = {a: ZERO for a in assets}
    gross_total = ZERO
    fees_total = ZERO
    impact_total = ZERO
    funding_total = ZERO
    turnover_total = ZERO
    run_external_cashflows_total = ZERO
    postings: list[UnifiedPosting] = []
    posting_seq = 0

    active_episodes: dict[str, ActiveEpisode] = {}
    live_orders: dict[str, list[EngineOrder]] = {a: [] for a in assets}
    completed_trades: list[Trade] = []
    decisions: list[dict[str, Any]] = []
    deferred_by_ms: dict[int, list[DeferredEntry]] = defaultdict(list)
    daily_equity: list[dict[str, Any]] = []

    insolvent = False
    insolvency_ms: int | None = None
    order_seq = 0
    fill_seq = 0

    lock_ctrl = _DailyLossLockController(
        cfg=cfg.daily_loss,
        initial_cash=cfg.initial_cash,
        start_ms=start_ms,
        initial_unrelated_locks=cfg.initial_unrelated_locks,
        restore_from_jsonl=cfg.restore_locks_from_jsonl,
    )

    # Optional lockstep exec_lab ExecutionSafetyEngine audit (same authoritative fills/funding)
    safety_engine: ExecutionSafetyEngine | None = None
    if cfg.verify_exec_lab_safety:
        safety_engine = ExecutionSafetyEngine(
            SafetyEngineConfig(
                run_id=f"a2_{cfg.tier.name}_{'adv' if cfg.adverse else 'base'}",
                sink=ExecutionSinkKind.OFFLINE_REPLAY,
                initial_cash=cfg.initial_cash,
                strategy_hash="r22_a2_unified",
                config_hash=f"{cfg.tier.name}_{cfg.daily_loss.mode}",
                daily_loss_limit_fraction=cfg.daily_loss.limit_fraction,
                max_gross_leverage=cfg.tier.spec.max_gross_leverage,
                sleeve_a_gross_cap_fraction=cfg.tier.spec.sleeve_a_gross_cap,
                combined_ab_gross_cap_fraction=cfg.tier.spec.combined_ab_gross_cap,
                max_lot_distortion=_ONE - FLOOR,
            ),
            ledger=ExecutionEventLedger(),
        )
        safety_engine.bootstrap_and_reconcile(checkpoint_ns=start_ms * NS_PER_MS)

    def _safety_sync_ns(ts_ms: int) -> int:
        assert safety_engine is not None
        return max(ts_ms * NS_PER_MS, safety_engine._last_processing_ns + 1_000)

    def _safety_admit_and_ack(order: EngineOrder, *, now_ms: int, ref_px: Decimal, mark_px: Decimal) -> None:
        if safety_engine is None:
            return
        eff = resolve_effective_filter(order.asset, now_ms, schedules=cfg.filter_schedules)
        t_ns = _safety_sync_ns(now_ms)
        sig_int = SignalIntent(
            strategy_hash="r22_a2_unified",
            signal_id=order.key,
            symbol=order.asset,
            side=order.side,
            origin_ms=now_ms,
            feature_asof_ms=now_ms,
            decision_reference_px=ref_px,
            decision_mid=ref_px,
            decision_mark=mark_px,
            requested_risk_usdt=(
                order.original_qty * order.unit_risk if order.intent_kind == IntentKind.ENTRY else ZERO
            ),
            target_qty=order.original_qty,
            stop_px=order.stop_px if order.stop_px is not None else ZERO,
            exit_policy_id=order.episode_id or "EXIT",
            sizing_policy_hash=cfg.tier.name,
            intent_kind=order.intent_kind,
            order_type=order.order_type,
            tif=order.tif,
            reduce_only=order.reduce_only,
            data_domain=cfg.data_domain,
            sleeve=order.sleeve,
            ttl_ms=None,
        )
        path = paths[order.asset]
        adm = safety_engine.admit_and_reserve_order(
            signal=sig_int,
            filter_spec=eff,
            now_ns=t_ns,
            order_px=order.limit_px,
            marks=current_marks,
            entry_impact_bps=path.cost.total_impact_bps,
            entry_fee_bps=path.cost.taker_fee_bps,
            quantize_stop=False,
        )
        if not adm.admitted or adm.client_order_id is None:
            raise StateMachineViolationError(
                f"exec_lab safety rejected {order.key} ({order.intent_kind.value}): "
                f"{adm.reject_code} {adm.detail}"
            )
        if (
            order.intent_kind == IntentKind.ENTRY
            and adm.order_request is not None
            and adm.order_request.qty != order.original_qty
        ):
            raise StateMachineViolationError(
                f"exec_lab safety qty mismatch on {order.key}: "
                f"safety={adm.order_request.qty} != engine={order.original_qty} "
                f"(ref_px={ref_px}, stop_px={order.stop_px}, unit_risk={order.unit_risk})"
            )
        order.safety_coid = adm.client_order_id
        safety_engine.mark_submitted(adm.client_order_id, submit_ns=t_ns + 100)
        safety_engine.on_order_ack(
            adm.client_order_id, ack_ns=t_ns + 200, exchange_event_ns=t_ns + 200
        )

    def _safety_sync_protection(ep: ActiveEpisode, *, now_ms: int, ref_px: Decimal) -> None:
        """Enforce exec_lab P0-02 zero-naked-residual protective stop invariant."""
        abs_qty = abs(ep.qty)
        if abs_qty == ZERO:
            ep.protective_stop_active = False
            ep.protective_stop_qty = ZERO
            if safety_engine is not None and ep.protective_stop_coid is not None:
                coid = ep.protective_stop_coid
                ep.protective_stop_coid = None
                ord_obj = safety_engine.orders.get(coid)
                if ord_obj is not None and ord_obj.state in {
                    OrderState.ACKNOWLEDGED,
                    OrderState.PARTIAL,
                }:
                    t_ns = _safety_sync_ns(now_ms)
                    safety_engine.request_cancel(coid, cancel_request_ns=t_ns)
                    safety_engine.on_cancel_ack(coid, cancel_ack_ns=t_ns + 100, exchange_event_ns=t_ns + 100)
            return

        # Position > 0 MUST have valid opposing protective stop covering full abs(qty)
        if ep.stop_px <= ZERO:
            raise StateMachineViolationError(f"P0-02: Unprotected position on {ep.asset}: stop_px={ep.stop_px}")
        ep.protective_stop_active = True
        ep.protective_stop_qty = abs_qty

        if safety_engine is None:
            return
        old_coid = ep.protective_stop_coid
        if old_coid is not None:
            old_ord = safety_engine.orders.get(old_coid)
            if old_ord is not None and old_ord.remaining_qty == abs_qty and old_ord.state == OrderState.ACKNOWLEDGED:
                return
        # P0-02: Admit & ACK replacement protective stop BEFORE canceling old stop!
        ep.protective_stop_seq += 1
        eff = resolve_effective_filter(ep.asset, now_ms, schedules=cfg.filter_schedules)
        t_ns = _safety_sync_ns(now_ms)
        prot_sig = SignalIntent(
            strategy_hash="r22_a2_unified",
            signal_id=f"{ep.ep_id}:prot",
            symbol=ep.asset,
            side=-ep.side,
            origin_ms=now_ms,
            feature_asof_ms=now_ms,
            decision_reference_px=ref_px,
            decision_mark=current_marks.get(ep.asset, ref_px),
            requested_risk_usdt=ZERO,
            target_qty=abs_qty,
            stop_px=ep.stop_px,
            exit_policy_id=ep.ep_id,
            sizing_policy_hash=cfg.tier.name,
            intent_kind=IntentKind.PROTECTIVE_STOP,
            order_type=OrderType.STOP_MARKET,
            tif=TimeInForce.GTC,
            reduce_only=True,
            data_domain=cfg.data_domain,
            sleeve=ep.ticket.request.sleeve,
            ttl_ms=None,
        )
        adm = safety_engine.admit_and_reserve_order(
            signal=prot_sig,
            filter_spec=eff,
            now_ns=t_ns,
            child_seq=ep.protective_stop_seq,
            replaces_order_id=old_coid,
            marks=current_marks,
            quantize_stop=False,
        )
        if not adm.admitted or adm.client_order_id is None:
            raise StateMachineViolationError(
                f"P0-02: Failed protective stop admission on {ep.asset}: {adm.reject_code} {adm.detail}"
            )
        new_coid = adm.client_order_id
        safety_engine.mark_submitted(new_coid, submit_ns=t_ns + 100)
        safety_engine.on_order_ack(new_coid, ack_ns=t_ns + 200, exchange_event_ns=t_ns + 200)
        ep.protective_stop_coid = new_coid
        if old_coid is not None:
            old_ord = safety_engine.orders.get(old_coid)
            if old_ord is not None and old_ord.state in {OrderState.ACKNOWLEDGED, OrderState.PARTIAL}:
                safety_engine.request_cancel(old_coid, cancel_request_ns=t_ns + 300)
                safety_engine.on_cancel_ack(
                    old_coid, cancel_ack_ns=t_ns + 400, exchange_event_ns=t_ns + 400
                )
        if safety_engine.uncovered_protection_qty(ep.asset) != ZERO:
            raise StateMachineViolationError(f"P0-02: Uncovered protection residual on {ep.asset}")

    # Current authoritative marks per symbol (updated chronologically at every phase)
    current_marks: dict[str, Decimal] = {}
    for a in assets:
        m0 = tapes[a].mark_price(start_bars[a] - 1, "close", allow_perp_proxy=True)
        assert m0 is not None
        current_marks[a] = m0

    def _portfolio_nav(marks: Mapping[str, Decimal] | None = None) -> Decimal:
        m = current_marks if marks is None else marks
        nav = cash
        for a in assets:
            q = positions[a]
            if q != ZERO:
                nav += q * m[a]
        return nav

    def _portfolio_notional(marks: Mapping[str, Decimal] | None = None) -> Decimal:
        m = current_marks if marks is None else marks
        tot = ZERO
        for a in assets:
            q = positions[a]
            if q != ZERO:
                tot += abs(q) * m[a]
        return tot

    def _compute_exposures(
        nav: Decimal,
        marks: Mapping[str, Decimal],
    ) -> tuple[Exposure, Exposure, Exposure]:
        """Compute exact (held, pending, held_plus_pending) exposures on authoritative NAV."""
        if nav <= ZERO:
            raise ResearchError(f"Nonpositive portfolio NAV: {nav}")
        h_ga = h_g = h_s = h_n = ZERO
        for a in assets:
            q = positions[a]
            if q != ZERO:
                ep = active_episodes[a]
                u = ep.ticket.unit
                mk = marks[a]
                h_n += abs(q) * mk
                h_g += abs(q) * u
                h_s += q * u
                if ep.ticket.request.sleeve == "A":
                    h_ga += abs(q) * u
        p_ga = p_g = p_s = p_n = ZERO
        for a in assets:
            mk = marks[a]
            for ord_obj in live_orders[a]:
                if ord_obj.intent_kind != IntentKind.ENTRY or ord_obj.remaining <= ZERO:
                    continue
                if ord_obj.state not in {
                    OrderState.RESERVED,
                    OrderState.ACKNOWLEDGED,
                    OrderState.PARTIAL,
                    OrderState.CANCEL_PENDING,
                }:
                    continue
                rem = ord_obj.remaining
                p_n += rem * mk
                p_g += rem * ord_obj.unit_risk
                p_s += Decimal(ord_obj.side) * rem * ord_obj.unit_risk
                if ord_obj.sleeve == "A":
                    p_ga += rem * ord_obj.unit_risk
        held = Exposure(h_ga / nav, h_g / nav, h_s / nav, h_n / nav)
        pend = Exposure(p_ga / nav, p_g / nav, p_s / nav, p_n / nav)
        comb = Exposure(
            (h_ga + p_ga) / nav,
            (h_g + p_g) / nav,
            (h_s + p_s) / nav,
            (h_n + p_n) / nav,
        )
        return held, pend, comb

    def _used_and_reserved_margin(marks: Mapping[str, Decimal]) -> Decimal:
        tot = ZERO
        for a in assets:
            mk = marks[a]
            q = positions[a]
            if q != ZERO:
                tot += abs(q) * mk * paths[a].terms.initial
            for ord_obj in live_orders[a]:
                if ord_obj.intent_kind == IntentKind.ENTRY and ord_obj.remaining > ZERO:
                    px_est, fee_est = paths[a].execution.quote(mk, ord_obj.side)
                    req_coin = mk * paths[a].terms.initial + abs(px_est - mk) + fee_est
                    tot += ord_obj.remaining * req_coin
        return tot

    def _commit_posting(
        *,
        slot: int,
        time_ms: int,
        asset: str,
        phase: str,
        dc: Decimal,
        dq: Decimal,
        reference: Decimal,
        exec_price: Decimal,
        fee: Decimal,
        impact: Decimal,
        funding: Decimal,
        mark: Decimal,
        order_key: str,
        ep: ActiveEpisode | None,
    ) -> UnifiedPosting:
        nonlocal cash, gross_total, fees_total, impact_total, funding_total, turnover_total, run_external_cashflows_total, posting_seq
        cash += dc
        if phase == "EXTERNAL_CASHFLOW":
            run_external_cashflows_total += dc
        if dq != ZERO:
            positions[asset] += dq
        if ep is not None:
            ep.qty += dq
            if ep.qty != positions[asset]:
                raise ResearchError(f"Position desync on {asset}: ep={ep.qty} != book={positions[asset]}")
            ep.postings.append((slot, dc, dq))
            ep.cash_qty_checkpoints.append((time_ms, cash, ep.qty))
            if dq != ZERO:
                abs_d = abs(dq)
                g_d = -(dq * reference)
                ep.gross_usdt += g_d
                ep.impact_usdt += impact
                ep.fees_usdt += fee
                ep.turnover_usdt += abs_d * reference
                gross_total += g_d
                impact_total += impact
                fees_total += fee
                turnover_total += abs_d * reference
            if funding != ZERO:
                ep.funding_usdt += funding
                funding_total += funding
        else:
            if funding != ZERO:
                funding_total += funding

        posting_seq += 1
        rec = UnifiedPosting(
            seq=posting_seq,
            slot=slot,
            time_ms=time_ms,
            asset=asset,
            phase=phase,
            dc=dc,
            dq=dq,
            cash_after=cash,
            qty_after=positions.get(asset, ZERO),
            reference=reference,
            exec_price=exec_price,
            fee=fee,
            impact=impact,
            funding=funding,
            mark=mark,
            order_key=order_key,
            episode_id=ep.ep_id if ep is not None else None,
        )
        postings.append(rec)
        return rec

    def _book_fill(
        *,
        slot: int,
        time_ms: int,
        asset: str,
        phase: str,
        delta: Decimal,
        reference: Decimal,
        exec_price: Decimal,
        unit_fee: Decimal,
        mark: Decimal,
        order_key: str,
        ep: ActiveEpisode,
        free_ms: int,
        liquidity_role: LiquidityRole = LiquidityRole.TAKER,
        safety_coid: str | None = None,
    ) -> None:
        nonlocal fill_seq
        if delta == ZERO:
            return
        # EXEC-06 reduce-only anti-flip guard on all closing fills
        if phase != "OPEN" and (ep.qty == ZERO or ep.qty * delta > ZERO or abs(delta) > abs(ep.qty)):
            raise StateMachineViolationError(
                f"EXEC-06 reduce-only violation on {asset} {phase}: qty={ep.qty}, delta={delta}"
            )
        abs_d = abs(delta)
        fee_tot = abs_d * unit_fee
        impact_tot = delta * (exec_price - reference)
        dc = -(delta * exec_price + fee_tot)

        # Update margin-time integral up to time_ms
        if time_ms > ep.last_margin_ts_ms and ep.last_margin_usdt > ZERO:
            ep.margin_ms += ep.last_margin_usdt * Decimal(time_ms - ep.last_margin_ts_ms)
        ep.last_margin_ts_ms = time_ms

        _commit_posting(
            slot=slot,
            time_ms=time_ms,
            asset=asset,
            phase=phase,
            dc=dc,
            dq=delta,
            reference=reference,
            exec_price=exec_price,
            fee=fee_tot,
            impact=impact_tot,
            funding=ZERO,
            mark=mark,
            order_key=order_key,
            ep=ep,
        )

        if phase == "OPEN":
            ep.open_qty_sum += abs_d
            ep.open_ref_notional_sum += abs_d * reference
            if ep.first_fill_ms is None:
                ep.first_fill_ms = time_ms
            if ep.cancel_requested_ms is not None:
                ep.late_fill_qty += abs_d
        elif phase in ("PROTECTIVE", "FORCED"):
            ep.stopped = True
            if not ep.exit_reason or phase == "FORCED":
                ep.exit_reason = phase

        ep.last_margin_usdt = abs(ep.qty) * mark * ep.path.terms.initial

        if safety_engine is not None and safety_coid is not None:
            fill_seq += 1
            t_ns = _safety_sync_ns(time_ms)
            fill_side = 1 if delta > ZERO else -1
            safety_engine.on_fill(
                ObservedFillRecord(
                    fill_id=f"fill_{fill_seq:07d}",
                    client_order_id=safety_coid,
                    symbol=asset,
                    side=fill_side,
                    fill_ns=t_ns,
                    fill_px=exec_price,
                    fill_qty=abs_d,
                    aggressor_side=fill_side if liquidity_role == LiquidityRole.TAKER else -fill_side,
                    liquidity_role=liquidity_role,
                    fee_amount=fee_tot,
                    fee_asset="USDT",
                    fee_usdt=fee_tot,
                    arrival_mid=reference,
                    reference_px=reference,
                    exchange_event_ns=t_ns,
                    receive_ns=t_ns,
                )
            )
            if safety_engine.cash != cash or safety_engine.positions.get(asset, ZERO) != positions[asset]:
                raise StateMachineViolationError(
                    f"exec_lab safety cash/pos mismatch on {asset} at {time_ms}: "
                    f"safety=({safety_engine.cash}, {safety_engine.positions.get(asset, ZERO)}) "
                    f"!= book=({cash}, {positions[asset]})"
                )

        # Immediately enforce P0-02 protective stop coverage after every fill (partial or full!)
        _safety_sync_protection(ep, now_ms=time_ms, ref_px=reference)

        if ep.qty == ZERO and not live_orders[asset]:
            ep.resolution_ms = time_ms
            if ep.free_decision_ms == 0:
                ep.free_decision_ms = free_ms

    def _finish_order(asset: str, order: EngineOrder, target: OrderState, *, now_ms: int) -> None:
        order.transition(target)
        if order in live_orders[asset]:
            live_orders[asset].remove(order)
        if safety_engine is not None and order.safety_coid is not None:
            s_ord = safety_engine.orders.get(order.safety_coid)
            if s_ord is not None and s_ord.state not in {
                OrderState.FILLED,
                OrderState.CANCELED,
                OrderState.REJECTED,
                OrderState.EXPIRED,
            }:
                t_ns = _safety_sync_ns(now_ms)
                if target in (OrderState.CANCELED, OrderState.EXPIRED):
                    if s_ord.state != OrderState.CANCEL_PENDING:
                        safety_engine.request_cancel(order.safety_coid, cancel_request_ns=t_ns)
                    safety_engine.on_cancel_ack(
                        order.safety_coid, cancel_ack_ns=t_ns + 100, exchange_event_ns=t_ns + 100
                    )
                elif target == OrderState.REJECTED:
                    safety_engine.on_order_rejected(
                        order.safety_coid,
                        reject_ns=t_ns,
                        reason=order.reason or "REJECTED",
                        exchange_event_ns=t_ns,
                    )

    def _expire_orders(asset: str, target: OrderState, *, now_ms: int, keep_flatten: bool = False) -> None:
        for ord_obj in list(live_orders[asset]):
            if keep_flatten and ord_obj.intent_kind == IntentKind.FLATTEN:
                continue
            _finish_order(asset, ord_obj, target, now_ms=now_ms)

    def _process_cancellations(asset: str, through_ms: int) -> None:
        for ord_obj in list(live_orders[asset]):
            if ord_obj.cancel_ms is not None and ord_obj.cancel_ms <= through_ms:
                _finish_order(asset, ord_obj, OrderState.CANCELED, now_ms=through_ms)

    def _submit_reduce_taker(
        ep: ActiveEpisode,
        *,
        now_ms: int,
        reason: str,
        intent_kind: IntentKind,
        active_ms_override: int | None = None,
    ) -> EngineOrder | None:
        nonlocal order_seq
        a = ep.asset
        pending_red = sum(
            (o.remaining for o in live_orders[a] if o.reduce_only and o.remaining > ZERO),
            ZERO,
        )
        uncovered = abs(ep.qty) - pending_red
        if uncovered <= ZERO:
            return None
        ep.flatten_seq += 1
        order_seq += 1
        ord_key = f"{ep.ep_id}:f{ep.flatten_seq}"
        ord_side = -1 if ep.qty > ZERO else 1
        act_ms = (
            active_ms_override
            if active_ms_override is not None
            else now_ms + ep.path.terms.activation_ms
        )
        ord_obj = EngineOrder(
            key=ord_key,
            asset=a,
            side=ord_side,
            intent_kind=intent_kind,
            order_type=OrderType.MARKET,
            tif=TimeInForce.IOC,
            reduce_only=True,
            post_only=False,
            original_qty=uncovered,
            filled_qty=ZERO,
            active_ms=act_ms,
            sleeve=ep.ticket.request.sleeve,
            episode_id=ep.ep_id,
            reason=reason,
        )
        ord_obj.transition(OrderState.VALIDATED)
        ord_obj.transition(OrderState.RESERVED)
        ord_obj.transition(OrderState.ACKNOWLEDGED)
        _safety_admit_and_ack(
            ord_obj,
            now_ms=now_ms,
            ref_px=current_marks[a],
            mark_px=current_marks[a],
        )
        live_orders[a].append(ord_obj)
        return ord_obj

    def _request_cancel(order: EngineOrder, *, now_ms: int) -> None:
        if order.cancel_ms is not None:
            return
        cancel_lat = paths[order.asset].terms.cancel_ms
        order.cancel_ms = now_ms + cancel_lat
        if order.state in {OrderState.ACKNOWLEDGED, OrderState.PARTIAL}:
            order.transition(OrderState.CANCEL_PENDING)
        if safety_engine is not None and order.safety_coid is not None:
            s_ord = safety_engine.orders.get(order.safety_coid)
            if s_ord is not None and s_ord.state in {OrderState.ACKNOWLEDGED, OrderState.PARTIAL}:
                safety_engine.request_cancel(order.safety_coid, cancel_request_ns=_safety_sync_ns(now_ms))
        if cancel_lat == 0:
            _finish_order(order.asset, order, OrderState.CANCELED, now_ms=now_ms)

    def _handle_daily_loss_trigger(*, now_ms: int) -> None:
        """Apply D1 or D2 actions immediately upon UTC daily-loss breach."""
        if cfg.daily_loss.mode == "D0":
            return
        nav_now = _portfolio_nav()
        newly, _ = lock_ctrl.check_daily_loss(nav=nav_now, now_ms=now_ms)
        if not newly:
            return
        # Both D1 & D2 cancel all live pending entry orders (with 3s cancel latency)
        for a in assets:
            for ord_obj in list(live_orders[a]):
                if ord_obj.intent_kind == IntentKind.ENTRY and ord_obj.cancel_ms is None:
                    _request_cancel(ord_obj, now_ms=now_ms)
                    ep = active_episodes.get(a)
                    if ep is not None:
                        ep.cancel_requested_ms = now_ms
                elif (
                    cfg.daily_loss.mode == "D2"
                    and ord_obj.post_only
                    and ord_obj.reduce_only
                    and ord_obj.cancel_ms is None
                ):
                    _request_cancel(ord_obj, now_ms=now_ms)
        # D2 additionally submits reduce-only FLATTEN orders for all open positions
        if cfg.daily_loss.mode == "D2":
            for a in assets:
                ep = active_episodes.get(a)
                if ep is not None and ep.qty != ZERO:
                    ep.flattening = True
                    if not ep.exit_reason:
                        ep.exit_reason = "DAILY_LOSS_D2_FLATTEN"
                    _submit_reduce_taker(
                        ep,
                        now_ms=now_ms,
                        reason="DAILY_LOSS_D2_FLATTEN",
                        intent_kind=IntentKind.FLATTEN,
                    )

    def _check_maintenance_and_insolvency(*, slot: int, time_ms: int) -> bool:
        """Check shared-margin maintenance & insolvency across all open positions."""
        nonlocal insolvent, insolvency_ms
        nav_now = _portfolio_nav()
        tot_notional = _portfolio_notional()
        if tot_notional > ZERO:
            maint_req = ZERO
            for a in assets:
                q = positions[a]
                if q != ZERO:
                    maint_req += abs(q) * current_marks[a] * paths[a].terms.maintenance
            if nav_now <= maint_req:
                # Forced liquidation across all open positions in deterministic asset order
                for a in assets:
                    ep = active_episodes.get(a)
                    if ep is None:
                        continue
                    _expire_orders(a, OrderState.EXPIRED, now_ms=time_ms)
                    if ep.qty != ZERO:
                        mk = current_marks[a]
                        f_side = -1 if ep.qty > ZERO else 1
                        f_px, f_fee = ep.path.execution.quote(mk, f_side, forced=True)
                        # Admit forced flatten on safety_engine if active
                        forced_coid: str | None = None
                        if safety_engine is not None:
                            _submit_reduce_taker(
                                ep,
                                now_ms=time_ms,
                                reason="FORCED",
                                intent_kind=IntentKind.FLATTEN,
                            )
                            forced_ord = live_orders[a][-1]
                            forced_coid = forced_ord.safety_coid
                            live_orders[a].remove(forced_ord)
                        _book_fill(
                            slot=slot,
                            time_ms=time_ms,
                            asset=a,
                            phase="FORCED",
                            delta=-ep.qty,
                            reference=mk,
                            exec_price=f_px,
                            unit_fee=f_fee,
                            mark=mk,
                            order_key=f"{ep.ep_id}:FORCED",
                            ep=ep,
                            free_ms=time_ms,
                            safety_coid=forced_coid,
                        )
                        _finalize_episode_if_flat(a, now_ms=time_ms)
                nav_now = _portfolio_nav()
        if nav_now <= ZERO:
            insolvent = True
            insolvency_ms = time_ms
            for a in assets:
                _expire_orders(a, OrderState.EXPIRED, now_ms=time_ms)
            lock_ctrl.sticky_halt_reasons.add("INSOLVENT")
            return True
        return False

    def _finalize_episode_if_flat(asset: str, *, now_ms: int) -> None:
        ep = active_episodes.get(asset)
        if ep is None or ep.qty != ZERO or live_orders[asset]:
            return
        # Finalize margin integral & exact Decimal conservation check
        if ep.resolution_ms < 0:
            ep.resolution_ms = now_ms
        if ep.free_decision_ms == 0:
            ep.free_decision_ms = ep.resolution_ms
        net_ep = ep.gross_usdt - ep.fees_usdt - ep.impact_usdt + ep.funding_usdt
        post_sum = sum((dc for _, dc, _ in ep.postings), ZERO)
        if post_sum != net_ep:
            raise ResearchError(
                f"Episode Decimal conservation failed on {ep.ep_id}: "
                f"post_sum={post_sum} != gross-fees-impact+funding={net_ep}"
            )
        filled = ep.open_qty_sum > ZERO
        holding_ms = (
            (ep.resolution_ms - ep.first_fill_ms)
            if (filled and ep.first_fill_ms is not None)
            else 0
        )
        budget = ep.ticket.nav * ep.path.config.risk_fraction
        exit_reason = ep.exit_reason or ("NONFILL" if not filled else "EXIT")
        if ep.open_qty_sum < ep.planned_qty and filled and "CAPACITY" not in ep.decision_row["reasons"]:
            ep.decision_row["reasons"].append("CAPACITY")
        if filled:
            ep.decision_row["status"] = "CLIPPED" if ep.decision_row["reasons"] else "ADMITTED"
        else:
            ep.decision_row["status"] = "BLOCKED"
            if exit_reason not in ep.decision_row["reasons"]:
                ep.decision_row["reasons"].append(exit_reason)

        committed = ep.ticket.unit * ep.open_qty_sum
        ep.decision_row.update(
            qty=float(ep.open_qty_sum),
            planned_qty=float(ep.planned_qty),
            stop=float(ep.stop_px),
            committed=float(committed),
            initial_risk_ratio=float(committed / ep.ticket.nav),
            exit_ms=ep.resolution_ms,
            entry_ms=ep.first_fill_ms,
            exit=exit_reason,
            net_pnl=float(net_ep),
            funding=float(ep.funding_usdt),
            mark_gap=ep.mark_gap_exposed,
        )
        ep_res = EpisodeResult(
            asset=asset,
            decision_ms=ep.origin_ms,
            side=ep.side,
            exit_label=ep.signal.exit_spec.label,
            cost_name=ep.path.cost.name,
            feasible=True,
            filled=filled,
            stopped=ep.stopped,
            unresolved_tail=False,
            mark_gap_exposed=ep.mark_gap_exposed,
            unsupported_reason=None,
            exit_reason=exit_reason,
            budget=budget,
            planned_qty=ep.planned_qty,
            filled_qty=ep.open_qty_sum,
            entry_ref=ep.signal_close,
            entry_vwap=ep.entry_vwap,
            stop=ep.stop_px,
            first_fill_ms=ep.first_fill_ms,
            resolution_ms=ep.resolution_ms,
            holding_ms=holding_ms,
            blocked_slots=ep.blocked_slots,
            gross_usdt=ep.gross_usdt,
            fees_usdt=ep.fees_usdt,
            impact_usdt=ep.impact_usdt,
            funding_usdt=ep.funding_usdt,
            net_usdt=net_ep,
            gross_r=ep.gross_usdt / budget if budget > ZERO else ZERO,
            net_r=net_ep / budget if budget > ZERO else ZERO,
            turnover_usdt=ep.turnover_usdt,
            margin_ms=ep.margin_ms,
            max_adverse_usdt=ZERO,
            late_fill_qty=ep.late_fill_qty,
            capacity_clipped=ep.capacity_clipped,
            x2_diag=None,
            free_decision_ms=ep.free_decision_ms,
            cash_qty_checkpoints=tuple(ep.cash_qty_checkpoints),
        )
        completed_trades.append(Trade(ep.ticket, ep_res, tuple(ep.postings)))
        del active_episodes[asset]

    def _trigger_discretionary_exit(ep: ActiveEpisode, *, now_ms: int, bar_idx: int, reason: str) -> None:
        a = ep.asset
        ep.flattening = True
        if not ep.exit_reason:
            ep.exit_reason = reason
        # Cancel any live non-flatten orders (e.g., pending entry slice)
        for ord_obj in list(live_orders[a]):
            if not ord_obj.reduce_only and ord_obj.cancel_ms is None:
                _request_cancel(ord_obj, now_ms=now_ms)
                ep.cancel_requested_ms = now_ms
        if ep.qty == ZERO:
            return
        if cbs.fill is not None:
            eff = resolve_effective_filter(a, now_ms, schedules=cfg.filter_schedules)
            assert eff is not None
            plan = cbs.fill.on_exit_intent(
                ExitIntentContext(
                    now_ms=now_ms,
                    bar_idx=bar_idx,
                    episode=ep,
                    tape=tapes[a],
                    exit_reason=reason,
                    eff_filter=eff,
                    remaining_qty=abs(ep.qty),
                )
            )
            if plan.mode == "PASSIVE_MAKER":
                ep.flatten_seq += 1
                ord_side = -1 if ep.qty > ZERO else 1
                m_ord = EngineOrder(
                    key=f"{ep.ep_id}:mk{ep.flatten_seq}",
                    asset=a,
                    side=ord_side,
                    intent_kind=IntentKind.EXIT,
                    order_type=OrderType.LIMIT_POST_ONLY,
                    tif=TimeInForce.GTX,
                    reduce_only=True,
                    post_only=True,
                    original_qty=abs(ep.qty),
                    filled_qty=ZERO,
                    active_ms=now_ms + ep.path.terms.activation_ms,
                    limit_px=plan.limit_px,
                    sleeve=ep.ticket.request.sleeve,
                    episode_id=ep.ep_id,
                    reason=reason,
                    anchor_bar_k0=plan.anchor_bar_k0,
                    first_eligible_k=plan.first_eligible_k,
                    ttl_bars=plan.ttl_bars,
                    maker_fee_rate=plan.maker_fee_rate,
                    maker_cap_qty=plan.maker_cap_qty,
                    meta=dict(plan.meta),
                )
                m_ord.transition(OrderState.VALIDATED)
                m_ord.transition(OrderState.RESERVED)
                m_ord.transition(OrderState.ACKNOWLEDGED)
                _safety_admit_and_ack(
                    m_ord,
                    now_ms=now_ms,
                    ref_px=plan.limit_px if plan.limit_px is not None else current_marks[a],
                    mark_px=current_marks[a],
                )
                live_orders[a].append(m_ord)
                return
        _submit_reduce_taker(ep, now_ms=now_ms, reason=reason, intent_kind=IntentKind.EXIT)

    def _run_episode_close_decision(a: str, *, now_ms: int, bar_idx: int) -> None:
        """Causal per-symbol exit/order management at completed 5m close ``now_ms``."""
        ep = active_episodes.get(a)
        if ep is None:
            return
        if ep.qty == ZERO and not live_orders[a]:
            _finalize_episode_if_flat(a, now_ms=now_ms)
            return

        if (
            now_ms > ep.origin_ms
            and (now_ms - ep.origin_ms) % MS_4H == 0
            and (ep.qty != ZERO or bool(live_orders[a]))
        ):
            ep.blocked_slots += 1

        # Cancel unmatched entry order after its first eligible 5m bar (3s cancel latency)
        for ord_obj in list(live_orders[a]):
            if (
                ord_obj.intent_kind == IntentKind.ENTRY
                and ord_obj.cancel_ms is None
                and now_ms >= ep.first_eligible_bar_close_ms
            ):
                _request_cancel(ord_obj, now_ms=now_ms)
                ep.cancel_requested_ms = now_ms

        # D2 daily-loss lock takes priority on any surviving/late-filled position
        if cfg.daily_loss.mode == "D2" and lock_ctrl.daily_loss_locked:
            if ep.qty != ZERO:
                ep.flattening = True
                if not ep.exit_reason:
                    ep.exit_reason = "DAILY_LOSS_D2_FLATTEN"
                for ord_obj in list(live_orders[a]):
                    if ord_obj.post_only and ord_obj.cancel_ms is None:
                        _request_cancel(ord_obj, now_ms=now_ms)
                _submit_reduce_taker(
                    ep,
                    now_ms=now_ms,
                    reason="DAILY_LOSS_D2_FLATTEN",
                    intent_kind=IntentKind.FLATTEN,
                )
            return

        if ep.flattening:
            # Handle active passive Maker exit close hook (Hybrid cancel-on-adverse / TTL expiry)
            passive_ords = [o for o in live_orders[a] if o.post_only and o.reduce_only]
            if passive_ords and cbs.fill is not None:
                p_ord = passive_ords[0]
                act = cbs.fill.on_passive_close(
                    PassiveBarContext(
                        k=bar_idx,
                        open_ms=int(tapes[a].time[bar_idx]),
                        close_ms=now_ms,
                        order=p_ord,
                        episode=ep,
                        tape=tapes[a],
                        rem_cap=ZERO,
                        tradable=bool(tapes[a].volume[bar_idx] > 0.0),
                        stop_hit_this_bar=False,
                    )
                )
                if act.action == "CANCEL_TO_TAKER":
                    fb_reason = act.reason or "MAKER_TIMEOUT_FALLBACK"
                    if act.meta.get("instant_cancel"):
                        _finish_order(a, p_ord, OrderState.CANCELED, now_ms=now_ms)
                        if ep.qty != ZERO:
                            _submit_reduce_taker(
                                ep,
                                now_ms=now_ms,
                                reason=fb_reason,
                                intent_kind=IntentKind.EXIT,
                                active_ms_override=now_ms,
                            )
                    else:
                        _request_cancel(p_ord, now_ms=now_ms)
                        p_ord.is_cancel_race_pending = True
                        # Cancel completes at now_ms + cancel_ms (> open_{k+1}), so Taker residual
                        # activates at now_ms + cancel_ms + activation_ms and executes at open_{k+2}.
                        ep.cb_state["taker_fallback_after_ms"] = now_ms + ep.path.terms.cancel_ms
                        ep.cb_state["taker_fallback_reason"] = fb_reason
                return

            # If a passive order was cancelled and cancel_ms elapsed, submit Taker for residual!
            fb_after = ep.cb_state.get("taker_fallback_after_ms")
            if fb_after is not None:
                if now_ms >= fb_after and ep.qty != ZERO and not passive_ords:
                    ep.cb_state.pop("taker_fallback_after_ms", None)
                    _submit_reduce_taker(
                        ep,
                        now_ms=now_ms,
                        reason=str(ep.cb_state.get("taker_fallback_reason", "MAKER_FALLBACK")),
                        intent_kind=IntentKind.EXIT,
                        active_ms_override=int(fb_after) + ep.path.terms.activation_ms,
                    )
                return

            if ep.qty != ZERO:
                _submit_reduce_taker(
                    ep,
                    now_ms=now_ms,
                    reason=ep.exit_reason or "FLATTEN",
                    intent_kind=IntentKind.EXIT,
                )
            return

        # Priority 1: Hard time cap ALWAYS takes priority over all soft triggers
        if now_ms >= ep.cap_ms:
            if ep.qty != ZERO:
                _trigger_discretionary_exit(ep, now_ms=now_ms, bar_idx=bar_idx, reason="TIME")
            return

        bar_close_px = to_dec(tapes[a].close[bar_idx])
        prev_4h_close = ep.x3_last_4h_close
        if now_ms > ep.origin_ms and (now_ms - ep.origin_ms) % MS_4H == 0:
            ep.x3_last_4h_close = bar_close_px

        if ep.qty == ZERO:
            return

        s = Decimal(ep.side)
        hit_x3 = False
        if now_ms in ep.x3_checkpoints:
            hit_x3 = (
                s * (bar_close_px - ep.signal_close) <= ZERO
                and s * (bar_close_px - prev_4h_close) <= ZERO
            )

        # Priority 2: Post-24H X3_PROT floor & trail
        if ep.protect_after_ms is not None and now_ms > ep.protect_after_ms:
            if ep.side == 1:
                ep.prot_best_close = (
                    bar_close_px
                    if ep.prot_best_close is None
                    else max(ep.prot_best_close, bar_close_px)
                )
            else:
                ep.prot_best_close = (
                    bar_close_px
                    if ep.prot_best_close is None
                    else min(ep.prot_best_close, bar_close_px)
                )
            trail_dist = ep.signal.exit_spec.trail_atr_mult * ep.entry_atr
            floor_thresh = ep.entry_vwap
            assert floor_thresh is not None
            if ep.side == 1:
                hit_floor = bar_close_px <= floor_thresh
                hit_trail = bar_close_px <= ep.prot_best_close - trail_dist
            else:
                hit_floor = bar_close_px >= floor_thresh
                hit_trail = bar_close_px >= ep.prot_best_close + trail_dist
            if hit_floor or hit_trail or hit_x3:
                if hit_floor and hit_trail:
                    reason = "X3P_FLOOR_TRAIL"
                elif hit_floor:
                    reason = "X3P_FLOOR"
                elif hit_trail:
                    reason = "X3P_TRAIL"
                else:
                    age_h = (now_ms - ep.origin_ms) // MS_1H
                    reason = f"X3_INVAL_{age_h}H"
                _trigger_discretionary_exit(ep, now_ms=now_ms, bar_idx=bar_idx, reason=reason)
                return
        else:
            # Priority 3: Standard 4H X3 checkpoints (0..24H or X3@24H)
            if hit_x3:
                age_h = (now_ms - ep.origin_ms) // MS_1H
                _trigger_discretionary_exit(
                    ep, now_ms=now_ms, bar_idx=bar_idx, reason=f"X3_INVAL_{age_h}H"
                )
                return
            if ep.protect_after_ms is not None and now_ms == ep.protect_after_ms:
                ep.prot_best_close = bar_close_px

        # Priority 4: Optional causal exit callback (e.g. ALPHA-02 Xfast 2x5m)
        if cbs.exit is not None:
            ex_dir = cbs.exit.on_bar_close(
                ExitContext(
                    now_ms=now_ms,
                    bar_idx=bar_idx,
                    bar_close=bar_close_px,
                    episode=ep,
                    tape=tapes[a],
                    prev_4h_close=prev_4h_close,
                )
            )
            if ex_dir is not None and ex_dir.should_exit:
                _trigger_discretionary_exit(
                    ep,
                    now_ms=now_ms,
                    bar_idx=bar_idx,
                    reason=ex_dir.reason or "CALLBACK_EXIT",
                )

    def _admit_entry_episode(
        *,
        a: str,
        sig: L3Signal,
        now_ms: int,
        origin_ms: int,
        nav: Decimal,
        stop_px: Decimal,
        unit: Decimal,
        mark_px: Decimal,
        req: Request,
        grant: Allocation,
        eff: EffectiveFilterSpec,
        row: dict[str, Any],
        ch12_h: Decimal | None = None,
        ch12_l: Decimal | None = None,
    ) -> None:
        nonlocal order_seq
        path = paths[a]
        # Exact ROUND_FLOOR onto effective lot grid; NEVER round up to meet minimum
        raw_qty = (grant.ceiling * nav / unit) if grant.ceiling > ZERO else ZERO
        qty = (grant.risk / req.step).to_integral_value() * eff.lot_step
        grid_cap = floor_qty_to_grid(raw_qty, eff.effective_grid)
        qty = min(qty, grid_cap)
        # Enforce P1-01: grant <= request in both units & risk after rounding
        if qty <= ZERO or qty < eff.min_qty:
            row["reasons"].append("BELOW_MIN_QTY")
            return
        if qty * unit > grant.risk * nav + D("1e-25") or grant.risk > req.target + D("1e-25"):
            raise StateMachineViolationError(
                f"P1-01 grant breach on {a} at {now_ms}: qty*unit={qty*unit}, "
                f"grant={grant.risk*nav}, req={req.target*nav}"
            )

        # Lifecycle margin commitment check against shared used + reserved margin
        m_px, m_fee = path.execution.quote(mark_px, sig.side)
        req_coin = mark_px * path.terms.initial + abs(m_px - mark_px) + m_fee
        if _used_and_reserved_margin(current_marks) + qty * req_coin > nav:
            row["reasons"].append("REJECTED_MARGIN")
            return

        ticket = Ticket(sig, path, nav, stop_px, unit, mark_px, req)
        ep_id = f"{a}:{origin_ms}:{sig.side}:{sig.exit_spec.label}"
        sig_close = to_dec(tapes[a].close[sig.bar_idx - 1])
        cap_ms = origin_ms + sig.exit_spec.cap_hours * MS_1H
        prot_ms = (
            origin_ms + sig.exit_spec.protect_after_hours * MS_1H
            if sig.exit_spec.kind == "X3_PROT"
            else None
        )
        x3_cps = (
            frozenset(origin_ms + h * MS_1H for h in sig.exit_spec.x3_checkpoints_hours)
            if sig.exit_spec.kind in ("X3", "X3_PROT")
            else frozenset()
        )
        ep = ActiveEpisode(
            ep_id=ep_id,
            asset=a,
            signal=sig,
            path=path,
            ticket=ticket,
            origin_ms=origin_ms,
            submit_ms=now_ms,
            side=sig.side,
            planned_qty=qty,
            stop_px=stop_px,
            stop_px_float=float(stop_px),
            signal_close=sig_close,
            entry_atr=sig.atr_4h,
            cap_ms=cap_ms,
            protect_after_ms=prot_ms,
            x3_checkpoints=x3_cps,
            first_eligible_bar_close_ms=now_ms + 2 * MS_5M,
            decision_row=row,
            ch12_high=ch12_h if ch12_h is not None else sig.ch12_high,
            ch12_low=ch12_l if ch12_l is not None else sig.ch12_low,
            mark_gap_exposed=not bool(tapes[a].mark_valid[sig.bar_idx - 1]),
            x3_last_4h_close=sig_close,
            last_margin_ts_ms=now_ms,
        )

        order_seq += 1
        entry_ord = EngineOrder(
            key=f"{ep_id}:entry",
            asset=a,
            side=sig.side,
            intent_kind=IntentKind.ENTRY,
            order_type=OrderType.MARKET,
            tif=TimeInForce.GTC,
            reduce_only=False,
            post_only=False,
            original_qty=qty,
            filled_qty=ZERO,
            active_ms=now_ms + path.terms.activation_ms,
            stop_px=stop_px,
            unit_risk=unit,
            sleeve=req.sleeve,
            episode_id=ep_id,
            reason="ENTRY",
        )
        entry_ord.transition(OrderState.VALIDATED)
        entry_ord.transition(OrderState.RESERVED)
        entry_ord.transition(OrderState.ACKNOWLEDGED)
        decision_close = to_dec(tapes[a].close[tapes[a].bar_index_for_open(now_ms) - 1])
        _safety_admit_and_ack(entry_ord, now_ms=now_ms, ref_px=decision_close, mark_px=mark_px)

        active_episodes[a] = ep
        live_orders[a].append(entry_ord)
        row.update(
            raw_qty=float(raw_qty),
            planned_qty=float(qty),
            rounded_risk_frac=float(qty * unit / nav),
            rounded_risk_usdt=float(qty * unit),
            filter_version=eff.filter_version,
            status="ADMITTED",
        )

    def _run_deferred_confirmations(*, now_ms: int) -> None:
        pending_defs = deferred_by_ms.pop(now_ms, None)
        if not pending_defs:
            return
        nav = _portfolio_nav()
        held, pend, comb = _compute_exposures(nav, current_marks)

        if lock_ctrl.blocks_new_risk:
            for d_ent in pending_defs:
                d_ent.decision_row["status"] = "BLOCKED"
                d_ent.decision_row["reasons"] = ["DAILY_LOSS_LOCK"]
            return

        survivors: dict[
            str, tuple[DeferredEntry, Decimal, Decimal, Decimal, Request, EffectiveFilterSpec]
        ] = {}
        for d_ent in sorted(pending_defs, key=lambda x: x.asset):
            a = d_ent.asset
            row = d_ent.decision_row
            row.update(
                confirm_ms=now_ms,
                confirm_nav=float(nav),
                confirm_held_gross=float(held.gross),
                confirm_pending_gross=float(pend.gross),
                confirm_held_plus_pending_gross=float(comb.gross),
                confirm_held_plus_pending_leverage=float(comb.leverage),
            )
            if a in active_episodes:
                row["status"] = "BLOCKED"
                row["reasons"] = ["SAME_SYMBOL"]
                continue
            eff = resolve_effective_filter(a, now_ms, schedules=cfg.filter_schedules)
            if eff is None:
                row["status"] = "BLOCKED"
                row["reasons"] = ["FILTER_UNAVAILABLE"]
                continue
            assert cbs.entry is not None
            c_dir = cbs.entry.on_deferred_confirm(
                DeferredConfirmContext(
                    now_ms=now_ms,
                    deferred=d_ent,
                    tape=tapes[a],
                    path=paths[a],
                    nav=nav,
                    held_plus_pending=comb,
                    eff_filter=eff,
                )
            )
            if c_dir.action != "ADMIT":
                row["status"] = "BLOCKED"
                row["reasons"] = [c_dir.reason or "DEFERRED_EXPIRED"]
                continue

            # Resize at actionable t+5m close quote against frozen initial stop
            k_wait = d_ent.signal.bar_idx
            w_close = to_dec(tapes[a].close[k_wait])
            w_mark = tapes[a].mark_price(k_wait, "close", allow_perp_proxy=False)
            stop_px, unit, req, eff_res, rej = _prepare_entry_request(
                asset=a,
                decision_ms=now_ms,
                perp_close=w_close,
                mark_close=w_mark,
                atr_4h=d_ent.signal.atr_4h,
                side=d_ent.signal.side,
                nav=nav,
                target=d_ent.target_risk,
                sleeve=d_ent.sleeve,
                path=paths[a],
                filter_schedules=cfg.filter_schedules,
                frozen_stop=d_ent.frozen_stop,
            )
            if req is None or stop_px is None or eff_res is None or w_mark is None:
                row["status"] = "BLOCKED"
                row["reasons"] = [rej or "DEFERRED_INFEASIBLE"]
                continue
            survivors[a] = (d_ent, stop_px, unit, w_mark, req, eff_res)

        if not survivors:
            return
        grants = allocate_batch(cfg.tier.spec, comb, {a: tup[4] for a, tup in survivors.items()})
        admit = {a: g.risk for a, g in grants.items() if g.risk}
        projected = Exposure(
            comb.gross_a + sum(v for a, v in admit.items() if survivors[a][4].sleeve == "A"),
            comb.gross + sum(admit.values()),
            comb.signed + sum(survivors[a][0].signal.side * v for a, v in admit.items()),
            comb.leverage + sum(survivors[a][4].leverage_per_risk * v for a, v in admit.items()),
        )
        spec = cfg.tier.spec
        if admit and (
            projected.gross_a > spec.sleeve_a_gross_cap
            or projected.gross > spec.combined_ab_gross_cap
            or abs(projected.signed) > spec.net_same_dir_cap
            or projected.leverage > spec.max_gross_leverage
        ):
            raise ResearchError(f"Deferred admission cap violation at {now_ms}: {projected}")

        for a, (d_ent, stop_px, unit, w_mark, req, eff_res) in survivors.items():
            row = d_ent.decision_row
            grant = grants[a]
            row["allocated_risk"] = float(grant.risk)
            row["granted_risk_usdt"] = float(grant.risk * nav)
            row["ceiling"] = str(grant.ceiling)
            row["reasons"] = list(grant.reasons)
            if not grant.risk:
                row["status"] = "BLOCKED"
                continue
            row.update(
                order_gross=float(projected.gross),
                order_net=float(abs(projected.signed)),
                order_leverage=float(projected.leverage),
            )
            _admit_entry_episode(
                a=a,
                sig=d_ent.signal,
                now_ms=now_ms,
                origin_ms=d_ent.origin_ms,
                nav=nav,
                stop_px=stop_px,
                unit=unit,
                mark_px=w_mark,
                req=req,
                grant=grant,
                eff=eff_res,
                row=row,
                ch12_h=d_ent.ch12_high,
                ch12_l=d_ent.ch12_low,
            )

    def _run_signal_clock(*, now_ms: int) -> None:
        batch = schedule.get(now_ms)
        if not batch:
            return
        nav = _portfolio_nav()
        held, pend, comb = _compute_exposures(nav, current_marks)
        raw_batch = len(batch)
        side_counts = Counter(s.side for s in batch.values())
        spec = cfg.tier.spec

        base_targets = {
            a: cfg.tier.base_target_for_batch(side_counts[sig.side])
            for a, sig in sorted(batch.items())
        }
        if cbs.risk is not None:
            targets = cbs.risk.adjust_batch_targets(
                RiskContext(
                    now_ms=now_ms,
                    batch_signals=batch,
                    tapes=tapes,
                    same_side_counts=side_counts,
                    tier=cfg.tier,
                    nav=nav,
                    held_plus_pending=comb,
                ),
                dict(base_targets),
            )
        else:
            targets = base_targets

        rows: dict[str, dict[str, Any]] = {}
        prepared: dict[
            str, tuple[L3Signal, Decimal, Decimal, Decimal, Request, EffectiveFilterSpec]
        ] = {}
        busy_set = frozenset(active_episodes.keys())

        for a, sig in sorted(batch.items()):
            same_side_batch = side_counts[sig.side]
            target = targets[a]
            batch_mult = target / spec.per_trade_risk if spec.per_trade_risk > ZERO else _ONE
            row: dict[str, Any] = {
                "ms": now_ms,
                "asset": a,
                "side": sig.side,
                "policy": sig.exit_spec.label,
                "tier": cfg.tier.name,
                "pre_nav": float(nav),
                "pre_gross": float(held.gross),
                "pre_signed": float(held.signed),
                "pre_leverage": float(held.leverage),
                "pending_gross": float(pend.gross),
                "pending_signed": float(pend.signed),
                "pending_leverage": float(pend.leverage),
                "held_plus_pending_gross": float(comb.gross),
                "held_plus_pending_leverage": float(comb.leverage),
                "open_before": sum(positions[x] != ZERO for x in assets),
                "target": float(target),
                "target_exact": str(target),
                "requested_risk_usdt": float(target * nav),
                "half": batch_mult < _ONE,
                "batch": raw_batch,
                "raw_batch": raw_batch,
                "same_side_batch": same_side_batch,
                "batch_mult": float(batch_mult),
                "dd_mult": 1.0,
                "dd_throttled": False,
                "status": "BLOCKED",
                "reasons": [],
            }
            rows[a] = row
            decisions.append(row)

            if lock_ctrl.blocks_new_risk:
                row["reasons"] = ["DAILY_LOSS_LOCK" if lock_ctrl.daily_loss_locked else "RISK_LOCK"]
                continue
            if a in active_episodes:
                row["reasons"] = ["SAME_SYMBOL"]
                continue

            sleeve = (cfg.sleeves or {}).get(a, "A")
            close_px = to_dec(tapes[a].close[sig.bar_idx - 1])
            mark_strict = tapes[a].mark_price(sig.bar_idx - 1, "close", allow_perp_proxy=False)
            stop_px, unit, req, eff, rej = _prepare_entry_request(
                asset=a,
                decision_ms=now_ms,
                perp_close=close_px,
                mark_close=mark_strict,
                atr_4h=sig.atr_4h,
                side=sig.side,
                nav=nav,
                target=target,
                sleeve=sleeve,
                path=paths[a],
                filter_schedules=cfg.filter_schedules,
            )
            if req is None or stop_px is None or eff is None or mark_strict is None:
                row.update(reasons=["CAPACITY"], detail=rej)
                continue

            # Optional causal entry callback (e.g. ALPHA-04 E 1-bar rejection confirmation)
            if cbs.entry is not None:
                e_dir = cbs.entry.on_clock(
                    EntryContext(
                        now_ms=now_ms,
                        asset=a,
                        signal=sig,
                        tape=tapes[a],
                        same_side_batch=same_side_batch,
                        raw_batch=raw_batch,
                        busy_assets=busy_set,
                        nav=nav,
                        held_plus_pending=comb,
                    )
                )
                if e_dir.action == "SKIP":
                    row["reasons"] = [e_dir.reason or "ENTRY_CALLBACK_SKIP"]
                    continue
                if e_dir.action == "DEFER":
                    if e_dir.defer_until_ms is None or e_dir.defer_until_ms <= now_ms:
                        raise ResearchError(f"Invalid defer_until_ms: {e_dir.defer_until_ms}")
                    row["deferred_until_ms"] = e_dir.defer_until_ms
                    row["defer_reason"] = e_dir.reason
                    deferred_by_ms[e_dir.defer_until_ms].append(
                        DeferredEntry(
                            asset=a,
                            signal=sig,
                            origin_ms=now_ms,
                            confirm_ms=e_dir.defer_until_ms,
                            same_side_batch=same_side_batch,
                            raw_batch=raw_batch,
                            target_risk=target,
                            frozen_stop=stop_px,
                            ch12_high=e_dir.meta.get("ch12_high", sig.ch12_high),
                            ch12_low=e_dir.meta.get("ch12_low", sig.ch12_low),
                            sleeve=sleeve,
                            decision_row=row,
                            meta=dict(e_dir.meta),
                        )
                    )
                    continue

            if pinned is not None:
                ref_row = plans[now_ms, a]
                if ref_row["status"] == "BLOCKED":
                    row["reasons"] = list(ref_row["reasons"])
                    continue
                req = Request(
                    side=req.side,
                    target=D(ref_row["ceiling"]),
                    leverage_per_risk=req.leverage_per_risk,
                    sleeve=req.sleeve,
                    step=req.step,
                    minimum=max(req.minimum, FLOOR * target),
                )
            prepared[a] = (sig, stop_px, unit, mark_strict, req, eff)

        if not prepared:
            return
        grants = allocate_batch(spec, comb, {a: tup[4] for a, tup in prepared.items()})
        admit = {a: g.risk for a, g in grants.items() if g.risk}
        projected = Exposure(
            comb.gross_a + sum(v for a, v in admit.items() if prepared[a][4].sleeve == "A"),
            comb.gross + sum(admit.values()),
            comb.signed + sum(prepared[a][0].side * v for a, v in admit.items()),
            comb.leverage + sum(prepared[a][4].leverage_per_risk * v for a, v in admit.items()),
        )
        if admit and (
            projected.gross_a > spec.sleeve_a_gross_cap
            or projected.gross > spec.combined_ab_gross_cap
            or abs(projected.signed) > spec.net_same_dir_cap
            or projected.leverage > spec.max_gross_leverage
        ):
            raise ResearchError(f"Admission cap violation at {now_ms}: {projected}")

        sides = {1 if positions[x] > ZERO else -1 for x in assets if positions[x] != ZERO}
        for a, (sig, stop_px, unit, mark_strict, req, eff) in prepared.items():
            row = rows[a]
            grant = grants[a]
            row["allocated_risk"] = float(grant.risk)
            row["granted_risk_usdt"] = float(grant.risk * nav)
            row["ceiling"] = str(grant.ceiling)
            row["reasons"] = list(grant.reasons)
            if pinned is not None:
                row["reasons"] = list(dict.fromkeys(plans[now_ms, a]["reasons"] + row["reasons"]))
            if not grant.risk:
                continue
            row.update(
                order_gross=float(projected.gross),
                order_net=float(abs(projected.signed)),
                order_leverage=float(projected.leverage),
            )
            _admit_entry_episode(
                a=a,
                sig=sig,
                now_ms=now_ms,
                origin_ms=now_ms,
                nav=nav,
                stop_px=stop_px,
                unit=unit,
                mark_px=mark_strict,
                req=req,
                grant=grant,
                eff=eff,
                row=row,
            )

        admitted_rows = [r for r in rows.values() if r["status"] != "BLOCKED"]
        sides.update(r["side"] for r in admitted_rows)
        for r in admitted_rows:
            r["simultaneous"] = len(admitted_rows)
            r["hedged_third"] = r["open_before"] + len(admitted_rows) == 3 and len(sides) == 2

    # --- Initial decision phase at t = start_ms (before bar 0 opens) ---
    if cfg.external_cashflows and start_ms in cfg.external_cashflows:
        cf_amt, cf_id = cfg.external_cashflows[start_ms]
        if lock_ctrl.record_external_cashflow(cf_amt, now_ms=start_ms, cashflow_id=cf_id):
            _commit_posting(
                slot=0,
                time_ms=start_ms,
                asset="PORTFOLIO",
                phase="EXTERNAL_CASHFLOW",
                dc=cf_amt,
                dq=ZERO,
                reference=_ONE,
                exec_price=_ONE,
                fee=ZERO,
                impact=ZERO,
                funding=ZERO,
                mark=_ONE,
                order_key=cf_id,
                ep=None,
            )
            if safety_engine is not None:
                safety_engine.record_external_cashflow(
                    cf_amt, now_ns=_safety_sync_ns(start_ms), cashflow_id=cf_id
                )
    _run_signal_clock(now_ms=start_ms)

    # Pre-bind hot-loop arrays for speed (exact Decimal used on every event/boundary)
    ext_cf_times = set(cfg.external_cashflows.keys()) if cfg.external_cashflows else set()
    probe_order_by_asset = {
        a: ("low", "high") if paths[a].config.probes == "LOW_THEN_HIGH" else ("high", "low")
        for a in assets
    }
    maint_rate_max = max(float(paths[a].terms.maintenance) for a in assets)
    dl_enabled = cfg.daily_loss.mode != "D0"
    dl_limit_f = float(cfg.daily_loss.limit_fraction)

    # --- Global Chronological 5m Bar Loop ---
    for k_rel in range(total_bars):
        open_k = start_ms + k_rel * MS_5M
        close_k = open_k + MS_5M
        is_midnight = close_k % MS_DAY == 0
        has_active = bool(active_episodes)
        has_signal_next = close_k in schedule
        has_deferred_next = close_k in deferred_by_ms
        has_cf = open_k in ext_cf_times or close_k in ext_cf_times

        # Advance funding cursors cleanly on flat bars (zero exposure => zero funding)
        if not has_active:
            for a in assets:
                ft = tapes[a].ft
                fc = f_cursors[a]
                fl = f_lens[a]
                while fc < fl and int(ft[fc]) <= close_k:
                    fc += 1
                f_cursors[a] = fc

            if has_cf and cfg.external_cashflows:
                for cf_ts in (open_k, close_k):
                    if cf_ts in cfg.external_cashflows and cf_ts != start_ms:
                        cf_amt, cf_id = cfg.external_cashflows[cf_ts]
                        if lock_ctrl.record_external_cashflow(
                            cf_amt, now_ms=cf_ts, cashflow_id=cf_id
                        ):
                            _commit_posting(
                                slot=k_rel * PHASES + (OPEN if cf_ts == open_k else CLOSE),
                                time_ms=cf_ts,
                                asset="PORTFOLIO",
                                phase="EXTERNAL_CASHFLOW",
                                dc=cf_amt,
                                dq=ZERO,
                                reference=_ONE,
                                exec_price=_ONE,
                                fee=ZERO,
                                impact=ZERO,
                                funding=ZERO,
                                mark=_ONE,
                                order_key=cf_id,
                                ep=None,
                            )
                            if safety_engine is not None:
                                safety_engine.record_external_cashflow(
                                    cf_amt, now_ns=_safety_sync_ns(cf_ts), cashflow_id=cf_id
                                )

            if dl_enabled and not lock_ctrl.daily_loss_locked:
                _handle_daily_loss_trigger(now_ms=close_k)

            if is_midnight:
                day_str = datetime.fromtimestamp((close_k - MS_DAY) / 1000.0, UTC).date().isoformat()
                daily_equity.append({"date": day_str, "nav": str(cash), "slots": 0})
                lock_ctrl.on_utc_midnight_rollover(
                    new_day_ms=close_k, closing_nav=cash, has_uncovered_protection=False
                )
                if safety_engine is not None:
                    safety_engine.on_utc_midnight_rollover(
                        new_day_ns=_safety_sync_ns(close_k), marks={}
                    )

            if has_deferred_next:
                for a in assets:
                    m_c = tapes[a].mark_price(start_bars[a] + k_rel, "close", allow_perp_proxy=True)
                    assert m_c is not None
                    current_marks[a] = m_c
                _run_deferred_confirmations(now_ms=close_k)
            if has_signal_next:
                for a in assets:
                    m_c = tapes[a].mark_price(start_bars[a] + k_rel, "close", allow_perp_proxy=True)
                    assert m_c is not None
                    current_marks[a] = m_c
                _run_signal_clock(now_ms=close_k)
            continue

        # --- Active Bar: Full Chronological 5m Execution Across All Active Symbols ---
        if open_k in ext_cf_times and open_k != start_ms and cfg.external_cashflows:
            cf_amt, cf_id = cfg.external_cashflows[open_k]
            if lock_ctrl.record_external_cashflow(cf_amt, now_ms=open_k, cashflow_id=cf_id):
                _commit_posting(
                    slot=k_rel * PHASES + OPEN,
                    time_ms=open_k,
                    asset="PORTFOLIO",
                    phase="EXTERNAL_CASHFLOW",
                    dc=cf_amt,
                    dq=ZERO,
                    reference=_ONE,
                    exec_price=_ONE,
                    fee=ZERO,
                    impact=ZERO,
                    funding=ZERO,
                    mark=_ONE,
                    order_key=cf_id,
                    ep=None,
                )
                if safety_engine is not None:
                    safety_engine.record_external_cashflow(
                        cf_amt, now_ns=_safety_sync_ns(open_k), cashflow_id=cf_id
                    )

        active_syms = tuple(a for a in assets if a in active_episodes)
        bar_idx_by_asset = {a: start_bars[a] + k_rel for a in active_syms}
        tradable_by_asset: dict[str, bool] = {}
        rem_cap_by_asset: dict[str, Decimal] = {}

        # Track mark-gap exposure & compute bar capacity strictly from prior completed bar k-1
        for a in active_syms:
            k_a = bar_idx_by_asset[a]
            tape = tapes[a]
            trad = bool(tape.volume[k_a] > 0.0)
            tradable_by_asset[a] = trad
            if not tape.mark_valid[k_a]:
                active_episodes[a].mark_gap_exposed = True
            rem_cap_by_asset[a] = (
                tape.bar_capacity(
                    k_a, lot=paths[a].terms.lot, capacity_fraction=paths[a].config.capacity_fraction
                )
                if trad
                else ZERO
            )

        # ---- PHASE 1: OPEN at open_k ----
        # Fast-path check whether OPEN phase needs exact Decimal work (live orders or maintenance risk)
        any_orders_open = any(live_orders[a] for a in active_syms)
        need_open_maint = False
        if not any_orders_open:
            nav_f = float(cash)
            not_f = 0.0
            for a in active_syms:
                q_f = float(positions[a])
                if q_f != 0.0:
                    k_a = bar_idx_by_asset[a]
                    tp = tapes[a]
                    mo_f = float(tp.m_open[k_a]) if tp.mark_valid[k_a] else float(tp.open[k_a])
                    nav_f += q_f * mo_f
                    not_f += abs(q_f) * mo_f
            if nav_f <= not_f * maint_rate_max * (1.0 + _FLOAT_GUARD) or nav_f <= 1e-6:
                need_open_maint = True
            elif cfg.daily_loss.adverse_intrabar_mark_check and dl_enabled and not lock_ctrl.daily_loss_locked:
                ds_f = float(lock_ctrl.day_start_nav)
                ext_f = float(lock_ctrl.external_cashflows_today)
                if ds_f > 0.0 and (-(nav_f - (ds_f + ext_f)) / ds_f) >= dl_limit_f * (1.0 - _FLOAT_GUARD):
                    need_open_maint = True

        if any_orders_open or need_open_maint:
            for a in active_syms:
                _process_cancellations(a, open_k)
                m_open = tapes[a].mark_price(bar_idx_by_asset[a], "open", allow_perp_proxy=True)
                assert m_open is not None
                current_marks[a] = m_open

            if _check_maintenance_and_insolvency(slot=k_rel * PHASES + OPEN, time_ms=open_k):
                break

            any_fill_open = False
            for a in active_syms:
                ep = active_episodes.get(a)
                if ep is None or not live_orders[a]:
                    continue
                k_a = bar_idx_by_asset[a]
                trad = tradable_by_asset[a]
                open_px = to_dec(tapes[a].open[k_a]) if trad else None
                m_open = current_marks[a]

                for ord_obj in list(live_orders[a]):
                    if ord_obj not in live_orders[a]:
                        continue
                    # Passive Maker exit open handling (post-only reject / 3s cancel race)
                    if ord_obj.post_only and ord_obj.reduce_only and cbs.fill is not None:
                        p_act = cbs.fill.on_passive_open(
                            PassiveBarContext(
                                k=k_a,
                                open_ms=open_k,
                                close_ms=close_k,
                                order=ord_obj,
                                episode=ep,
                                tape=tapes[a],
                                rem_cap=rem_cap_by_asset[a],
                                tradable=trad,
                                stop_hit_this_bar=False,
                            )
                        )
                        if p_act.action == "POST_ONLY_REJECT_TAKER" and trad and open_px is not None:
                            _finish_order(a, ord_obj, OrderState.REJECTED, now_ms=open_k)
                            fb_ord = _submit_reduce_taker(
                                ep,
                                now_ms=open_k,
                                reason=p_act.reason or "POST_ONLY_REJECT",
                                intent_kind=IntentKind.EXIT,
                                active_ms_override=open_k,
                            )
                            rem_q = min(abs(ep.qty), rem_cap_by_asset[a])
                            if fb_ord is not None and rem_q > ZERO:
                                t_px, t_fee = ep.path.execution.quote(open_px, fb_ord.side)
                                fb_ord.filled_qty += rem_q
                                if fb_ord.remaining == ZERO:
                                    _finish_order(a, fb_ord, OrderState.FILLED, now_ms=open_k)
                                else:
                                    fb_ord.transition(OrderState.PARTIAL)
                                _book_fill(
                                    slot=k_rel * PHASES + OPEN,
                                    time_ms=open_k,
                                    asset=a,
                                    phase="EXIT",
                                    delta=Decimal(fb_ord.side) * rem_q,
                                    reference=open_px,
                                    exec_price=t_px,
                                    unit_fee=t_fee,
                                    mark=m_open,
                                    order_key=fb_ord.key,
                                    ep=ep,
                                    free_ms=close_k,
                                    safety_coid=fb_ord.safety_coid,
                                )
                                rem_cap_by_asset[a] = max(ZERO, rem_cap_by_asset[a] - rem_q)
                                any_fill_open = True
                                if _check_maintenance_and_insolvency(
                                    slot=k_rel * PHASES + OPEN, time_ms=open_k
                                ):
                                    break
                            continue
                        if (
                            p_act.action == "RACE_FILL_THEN_TAKER"
                            and p_act.fill_qty > ZERO
                            and ord_obj.limit_px is not None
                        ):
                            fill_q = min(p_act.fill_qty, abs(ep.qty), rem_cap_by_asset[a])
                            if fill_q > ZERO:
                                ord_obj.filled_qty += fill_q
                                ord_obj.maker_filled_qty += fill_q
                                if ord_obj.remaining == ZERO:
                                    _finish_order(a, ord_obj, OrderState.FILLED, now_ms=open_k)
                                else:
                                    ord_obj.transition(OrderState.PARTIAL)
                                _book_fill(
                                    slot=k_rel * PHASES + OPEN,
                                    time_ms=open_k,
                                    asset=a,
                                    phase="MAKER_EXIT",
                                    delta=Decimal(ord_obj.side) * fill_q,
                                    reference=ord_obj.limit_px,
                                    exec_price=ord_obj.limit_px,
                                    unit_fee=ord_obj.limit_px * ord_obj.maker_fee_rate,
                                    mark=m_open,
                                    order_key=ord_obj.key,
                                    ep=ep,
                                    free_ms=close_k,
                                    liquidity_role=LiquidityRole.MAKER,
                                    safety_coid=ord_obj.safety_coid,
                                )
                                rem_cap_by_asset[a] = max(ZERO, rem_cap_by_asset[a] - fill_q)
                                any_fill_open = True
                                if _check_maintenance_and_insolvency(
                                    slot=k_rel * PHASES + OPEN, time_ms=open_k
                                ):
                                    break
                        continue

                    # Standard Taker discretionary matching (entry, exit, flatten)
                    if not trad or open_px is None or rem_cap_by_asset[a] <= ZERO:
                        continue
                    if ord_obj.active_ms > open_k:
                        continue
                    size = min(rem_cap_by_asset[a], ord_obj.remaining)
                    if ord_obj.reduce_only:
                        size = min(size, abs(ep.qty))
                    if size <= ZERO:
                        continue
                    delta = Decimal(ord_obj.side) * size

                    if ord_obj.intent_kind == IntentKind.ENTRY:
                        # lifecycle.py:390 check: reject if open gaps through stop or margin fails
                        price, fee = ep.path.execution.quote(open_px, ord_obj.side)
                        est_px, est_fee = ep.path.execution.quote(m_open, ord_obj.side)
                        extra = (price - est_px) * Decimal(ord_obj.side) + fee - est_fee
                        nav_now = _portfolio_nav()
                        if (open_px - ep.stop_px) * ord_obj.side <= ZERO or (
                            _used_and_reserved_margin(current_marks) + size * extra > nav_now
                        ):
                            ord_obj.reason = "REJECTED_OPEN_GAP_OR_MARGIN"
                            _finish_order(a, ord_obj, OrderState.REJECTED, now_ms=open_k)
                            continue
                    else:
                        price, fee = ep.path.execution.quote(open_px, ord_obj.side)

                    if size >= rem_cap_by_asset[a] and size < ord_obj.remaining:
                        ep.capacity_clipped = True
                    rem_cap_by_asset[a] = max(ZERO, rem_cap_by_asset[a] - size)
                    ord_obj.filled_qty += size
                    if ord_obj.remaining == ZERO:
                        _finish_order(a, ord_obj, OrderState.FILLED, now_ms=open_k)
                    else:
                        ord_obj.transition(OrderState.PARTIAL)

                    _book_fill(
                        slot=k_rel * PHASES + OPEN,
                        time_ms=open_k,
                        asset=a,
                        phase="OPEN" if ord_obj.intent_kind == IntentKind.ENTRY else "EXIT",
                        delta=delta,
                        reference=open_px,
                        exec_price=price,
                        unit_fee=fee,
                        mark=m_open,
                        order_key=ord_obj.key,
                        ep=ep,
                        free_ms=close_k,
                        safety_coid=ord_obj.safety_coid,
                    )
                    any_fill_open = True
                    if _check_maintenance_and_insolvency(
                        slot=k_rel * PHASES + OPEN, time_ms=open_k
                    ):
                        break
                if insolvent:
                    break
                _process_cancellations(a, open_k)
                _finalize_episode_if_flat(a, now_ms=open_k)

            if insolvent:
                break
            if (any_fill_open or cfg.daily_loss.adverse_intrabar_mark_check) and dl_enabled:
                _handle_daily_loss_trigger(now_ms=open_k)

        # ---- PHASE 2: OFF-GRID FUNDING strictly in (open_k, close_k) ----
        off_grid_events: list[tuple[int, str, Decimal]] = []
        on_grid_rates: dict[str, Decimal] = {}
        for a in assets:
            ft = tapes[a].ft
            fc = f_cursors[a]
            fl = f_lens[a]
            while fc < fl and int(ft[fc]) <= close_k:
                ft_ms = int(ft[fc])
                rate_d = to_dec(tapes[a].f_rate[fc])
                fc += 1
                if ft_ms == close_k:
                    on_grid_rates[a] = rate_d
                elif a in active_episodes:
                    off_grid_events.append((ft_ms, a, rate_d))
            f_cursors[a] = fc

        if off_grid_events:
            off_grid_events.sort(key=lambda item: (item[0], item[1]))
            for ft_ms, a, rate_d in off_grid_events:
                ep = active_episodes.get(a)
                if ep is None:
                    continue
                k_a = bar_idx_by_asset[a]
                _process_cancellations(a, ft_ms)
                m_prev = tapes[a].mark_price(k_a - 1, "close", allow_perp_proxy=True)
                assert m_prev is not None
                if not tapes[a].mark_valid[k_a - 1]:
                    ep.mark_gap_exposed = True
                current_marks[a] = m_prev
                if _check_maintenance_and_insolvency(slot=k_rel * PHASES + FUND, time_ms=ft_ms):
                    break

                trad = tradable_by_asset[a]
                scen = ep.path.config.priority
                slot_f = k_rel * PHASES + FUND

                if scen == "PROTECTIVE_FIRST":
                    if ep.qty != ZERO and trad:
                        p_probe = to_dec(tapes[a].low[k_a]) if ep.qty > ZERO else to_dec(tapes[a].high[k_a])
                        if ep.triggered or (p_probe - ep.stop_px) * ep.qty <= ZERO:
                            ep.triggered = True
                            _expire_orders(a, OrderState.EXPIRED, now_ms=ft_ms)
                            fill_q = min(abs(ep.qty), rem_cap_by_asset[a])
                            if fill_q > ZERO:
                                p_side = -1 if ep.qty > ZERO else 1
                                p_px, p_fee = ep.path.execution.quote(p_probe, p_side)
                                _book_fill(
                                    slot=slot_f,
                                    time_ms=ft_ms,
                                    asset=a,
                                    phase="PROTECTIVE",
                                    delta=Decimal(p_side) * fill_q,
                                    reference=p_probe,
                                    exec_price=p_px,
                                    unit_fee=p_fee,
                                    mark=m_prev,
                                    order_key=f"{ep.ep_id}:PROTECTIVE:{ft_ms}",
                                    ep=ep,
                                    free_ms=close_k,
                                    safety_coid=ep.protective_stop_coid,
                                )
                                rem_cap_by_asset[a] = max(ZERO, rem_cap_by_asset[a] - fill_q)
                                if _check_maintenance_and_insolvency(slot=slot_f, time_ms=ft_ms):
                                    break
                    if ep.qty != ZERO:
                        fund_amt = -ep.qty * m_prev * rate_d
                        _commit_posting(
                            slot=slot_f,
                            time_ms=ft_ms,
                            asset=a,
                            phase="FUNDING",
                            dc=fund_amt,
                            dq=ZERO,
                            reference=m_prev,
                            exec_price=m_prev,
                            fee=ZERO,
                            impact=ZERO,
                            funding=fund_amt,
                            mark=m_prev,
                            order_key=f"fund@{ft_ms}",
                            ep=ep,
                        )
                        if safety_engine is not None:
                            t_ns = _safety_sync_ns(ft_ms)
                            safety_engine.on_funding_settlement(
                                ObservedFundingRecord(
                                    settlement_id=f"fund_{a}_{ft_ms}",
                                    symbol=a,
                                    settlement_ns=t_ns,
                                    signed_position_qty=ep.qty,
                                    funding_rate=rate_d,
                                    mark_px=m_prev,
                                    mark_available_ns=t_ns,
                                    observed_funding=fund_amt,
                                )
                            )
                else:
                    if ep.qty != ZERO:
                        fund_amt = -ep.qty * m_prev * rate_d
                        _commit_posting(
                            slot=slot_f,
                            time_ms=ft_ms,
                            asset=a,
                            phase="FUNDING",
                            dc=fund_amt,
                            dq=ZERO,
                            reference=m_prev,
                            exec_price=m_prev,
                            fee=ZERO,
                            impact=ZERO,
                            funding=fund_amt,
                            mark=m_prev,
                            order_key=f"fund@{ft_ms}",
                            ep=ep,
                        )
                        if safety_engine is not None:
                            t_ns = _safety_sync_ns(ft_ms)
                            safety_engine.on_funding_settlement(
                                ObservedFundingRecord(
                                    settlement_id=f"fund_{a}_{ft_ms}",
                                    symbol=a,
                                    settlement_ns=t_ns,
                                    signed_position_qty=ep.qty,
                                    funding_rate=rate_d,
                                    mark_px=m_prev,
                                    mark_available_ns=t_ns,
                                    observed_funding=fund_amt,
                                )
                            )
                    if _check_maintenance_and_insolvency(slot=slot_f, time_ms=ft_ms):
                        break
                    if ep.qty != ZERO and trad:
                        p_probe = to_dec(tapes[a].low[k_a]) if ep.qty > ZERO else to_dec(tapes[a].high[k_a])
                        if ep.triggered or (p_probe - ep.stop_px) * ep.qty <= ZERO:
                            ep.triggered = True
                            _expire_orders(a, OrderState.EXPIRED, now_ms=ft_ms)
                            fill_q = min(abs(ep.qty), rem_cap_by_asset[a])
                            if fill_q > ZERO:
                                p_side = -1 if ep.qty > ZERO else 1
                                p_px, p_fee = ep.path.execution.quote(p_probe, p_side)
                                _book_fill(
                                    slot=slot_f,
                                    time_ms=ft_ms,
                                    asset=a,
                                    phase="PROTECTIVE",
                                    delta=Decimal(p_side) * fill_q,
                                    reference=p_probe,
                                    exec_price=p_px,
                                    unit_fee=p_fee,
                                    mark=m_prev,
                                    order_key=f"{ep.ep_id}:PROTECTIVE:{ft_ms}",
                                    ep=ep,
                                    free_ms=close_k,
                                    safety_coid=ep.protective_stop_coid,
                                )
                                rem_cap_by_asset[a] = max(ZERO, rem_cap_by_asset[a] - fill_q)

                if _check_maintenance_and_insolvency(slot=slot_f, time_ms=ft_ms):
                    break
                if dl_enabled:
                    _handle_daily_loss_trigger(now_ms=ft_ms)
                _finalize_episode_if_flat(a, now_ms=ft_ms)
            if insolvent:
                break

        # ---- PHASE 3: INTRABAR PROBES (LOW / HIGH) ----
        active_syms = tuple(a for a in active_syms if a in active_episodes)
        if active_syms:
            # Fast-path check: do we have pending cancels, stop crossings, passive Maker orders, or maint risk?
            need_probe_work = False
            worst_nav_f = float(cash)
            worst_not_f = 0.0
            for a in active_syms:
                ep = active_episodes[a]
                k_a = bar_idx_by_asset[a]
                tp = tapes[a]
                if any(o.cancel_ms is not None or o.post_only for o in live_orders[a]):
                    need_probe_work = True
                    break
                if ep.qty != ZERO:
                    if ep.triggered:
                        need_probe_work = True
                        break
                    if tradable_by_asset[a]:
                        if ep.qty > ZERO and float(tp.low[k_a]) <= ep.stop_px_float * (1.0 + _FLOAT_GUARD):
                            need_probe_work = True
                            break
                        if ep.qty < ZERO and float(tp.high[k_a]) >= ep.stop_px_float * (1.0 - _FLOAT_GUARD):
                            need_probe_work = True
                            break
                    w_px = float(tp.worst_long[k_a]) if ep.qty > ZERO else float(tp.worst_short[k_a])
                    q_f = float(ep.qty)
                    worst_nav_f += q_f * w_px
                    worst_not_f += abs(q_f) * max(
                        float(tp.m_high[k_a]) if tp.mark_valid[k_a] else float(tp.high[k_a]),
                        float(tp.high[k_a]),
                    )
            if not need_probe_work:
                if worst_nav_f <= worst_not_f * maint_rate_max * (1.0 + _FLOAT_GUARD) or worst_nav_f <= 1e-6:
                    need_probe_work = True
                elif cfg.daily_loss.adverse_intrabar_mark_check and dl_enabled and not lock_ctrl.daily_loss_locked:
                    ds_f = float(lock_ctrl.day_start_nav)
                    ext_f = float(lock_ctrl.external_cashflows_today)
                    if ds_f > 0.0 and (-(worst_nav_f - (ds_f + ext_f)) / ds_f) >= dl_limit_f * (1.0 - _FLOAT_GUARD):
                        need_probe_work = True

            if need_probe_work:
                # Pre-check PROTECTIVE_FIRST stop hit on bar k per symbol (prevents SHORT low-Maker beating high-stop!)
                stop_hit_bar: dict[str, bool] = {}
                for a in active_syms:
                    _process_cancellations(a, close_k)
                    ep = active_episodes[a]
                    k_a = bar_idx_by_asset[a]
                    if ep.qty != ZERO and tradable_by_asset[a]:
                        if ep.qty > ZERO:
                            stop_hit_bar[a] = ep.triggered or to_dec(tapes[a].low[k_a]) <= ep.stop_px
                        else:
                            stop_hit_bar[a] = ep.triggered or to_dec(tapes[a].high[k_a]) >= ep.stop_px
                    else:
                        stop_hit_bar[a] = False

                # Step probes in canonical order across active symbols
                probe_seq = probe_order_by_asset[active_syms[0]]
                for field in probe_seq:
                    probe_slot = k_rel * PHASES + (LOW if field == "low" else HIGH)
                    for a in active_syms:
                        ep = active_episodes.get(a)
                        if ep is None:
                            continue
                        k_a = bar_idx_by_asset[a]
                        m_ext = tapes[a].mark_price(k_a, field, allow_perp_proxy=True)
                        assert m_ext is not None
                        current_marks[a] = m_ext
                    if _check_maintenance_and_insolvency(slot=probe_slot, time_ms=close_k):
                        break

                    any_probe_fill = False
                    for a in active_syms:
                        ep = active_episodes.get(a)
                        if ep is None or ep.qty == ZERO or not tradable_by_asset[a]:
                            continue
                        k_a = bar_idx_by_asset[a]
                        p_ext = to_dec(getattr(tapes[a], field)[k_a])

                        # 1) Protective hard stop (strict priority)
                        is_stop_probe = (ep.qty > ZERO and field == "low") or (
                            ep.qty < ZERO and field == "high"
                        )
                        if is_stop_probe and (ep.triggered or (p_ext - ep.stop_px) * ep.qty <= ZERO):
                            ep.triggered = True
                            _expire_orders(a, OrderState.EXPIRED, now_ms=close_k)
                            fill_q = min(abs(ep.qty), rem_cap_by_asset[a])
                            if fill_q > ZERO:
                                p_side = -1 if ep.qty > ZERO else 1
                                p_px, p_fee = ep.path.execution.quote(p_ext, p_side)
                                prot_coid = ep.protective_stop_coid
                                _book_fill(
                                    slot=probe_slot,
                                    time_ms=close_k,
                                    asset=a,
                                    phase="PROTECTIVE",
                                    delta=Decimal(p_side) * fill_q,
                                    reference=p_ext,
                                    exec_price=p_px,
                                    unit_fee=p_fee,
                                    mark=current_marks[a],
                                    order_key=f"{ep.ep_id}:PROTECTIVE:{field}@{k_a}",
                                    ep=ep,
                                    free_ms=close_k,
                                    safety_coid=prot_coid,
                                )
                                rem_cap_by_asset[a] = max(ZERO, rem_cap_by_asset[a] - fill_q)
                                any_probe_fill = True
                                if _check_maintenance_and_insolvency(
                                    slot=probe_slot, time_ms=close_k
                                ):
                                    break
                            _finalize_episode_if_flat(a, now_ms=close_k)
                            continue

                        # 2) Passive Maker exit probe (STRICTLY ONLY if hard stop NOT hit on bar k!)
                        if not stop_hit_bar.get(a, False) and cbs.fill is not None:
                            for ord_obj in list(live_orders[a]):
                                if not (ord_obj.post_only and ord_obj.reduce_only):
                                    continue
                                act = cbs.fill.on_passive_probe(
                                    PassiveBarContext(
                                        k=k_a,
                                        open_ms=open_k,
                                        close_ms=close_k,
                                        order=ord_obj,
                                        episode=ep,
                                        tape=tapes[a],
                                        rem_cap=rem_cap_by_asset[a],
                                        tradable=True,
                                        stop_hit_this_bar=False,
                                    ),
                                    field,
                                )
                                if act.action == "FILL_MAKER" and act.fill_qty > ZERO:
                                    assert ord_obj.limit_px is not None
                                    fill_q = min(
                                        act.fill_qty,
                                        ord_obj.remaining,
                                        abs(ep.qty),
                                        rem_cap_by_asset[a],
                                    )
                                    if fill_q > ZERO:
                                        ord_obj.filled_qty += fill_q
                                        ord_obj.maker_filled_qty += fill_q
                                        if ord_obj.remaining == ZERO:
                                            _finish_order(a, ord_obj, OrderState.FILLED, now_ms=close_k)
                                        else:
                                            ord_obj.transition(OrderState.PARTIAL)
                                        _book_fill(
                                            slot=probe_slot,
                                            time_ms=close_k,
                                            asset=a,
                                            phase="MAKER_EXIT",
                                            delta=Decimal(ord_obj.side) * fill_q,
                                            reference=ord_obj.limit_px,
                                            exec_price=ord_obj.limit_px,
                                            unit_fee=ord_obj.limit_px * ord_obj.maker_fee_rate,
                                            mark=current_marks[a],
                                            order_key=ord_obj.key,
                                            ep=ep,
                                            free_ms=close_k,
                                            liquidity_role=LiquidityRole.MAKER,
                                            safety_coid=ord_obj.safety_coid,
                                        )
                                        rem_cap_by_asset[a] = max(ZERO, rem_cap_by_asset[a] - fill_q)
                                        any_probe_fill = True
                                        if _check_maintenance_and_insolvency(
                                            slot=probe_slot, time_ms=close_k
                                        ):
                                            break
                                        _finalize_episode_if_flat(a, now_ms=close_k)
                        if insolvent:
                            break
                    if insolvent:
                        break
                    if (any_probe_fill or cfg.daily_loss.adverse_intrabar_mark_check) and dl_enabled:
                        _handle_daily_loss_trigger(now_ms=close_k)
                if insolvent:
                    break

        # ---- PHASE 4: CLOSE & ON-GRID FUNDING at close_k ----
        if close_k in ext_cf_times and close_k != start_ms and cfg.external_cashflows:
            cf_amt, cf_id = cfg.external_cashflows[close_k]
            if lock_ctrl.record_external_cashflow(cf_amt, now_ms=close_k, cashflow_id=cf_id):
                _commit_posting(
                    slot=k_rel * PHASES + CLOSE,
                    time_ms=close_k,
                    asset="PORTFOLIO",
                    phase="EXTERNAL_CASHFLOW",
                    dc=cf_amt,
                    dq=ZERO,
                    reference=_ONE,
                    exec_price=_ONE,
                    fee=ZERO,
                    impact=ZERO,
                    funding=ZERO,
                    mark=_ONE,
                    order_key=cf_id,
                    ep=None,
                )
                if safety_engine is not None:
                    safety_engine.record_external_cashflow(
                        cf_amt, now_ns=_safety_sync_ns(close_k), cashflow_id=cf_id
                    )

        active_syms = tuple(a for a in assets if a in active_episodes)
        need_close_marks = (
            is_midnight
            or has_signal_next
            or has_deferred_next
            or bool(on_grid_rates)
            or any(live_orders[a] for a in active_syms)
        )
        if not need_close_marks and active_syms:
            # Fast-path close maintenance & daily-loss check
            nav_cf = float(cash)
            not_cf = 0.0
            for a in active_syms:
                q_f = float(positions[a])
                if q_f != 0.0:
                    k_a = start_bars[a] + k_rel
                    tp = tapes[a]
                    mc_f = float(tp.m_close[k_a]) if tp.mark_valid[k_a] else float(tp.close[k_a])
                    nav_cf += q_f * mc_f
                    not_cf += abs(q_f) * mc_f
            if nav_cf <= not_cf * maint_rate_max * (1.0 + _FLOAT_GUARD) or nav_cf <= 1e-6:
                need_close_marks = True
            elif dl_enabled and not lock_ctrl.daily_loss_locked:
                ds_f = float(lock_ctrl.day_start_nav)
                ext_f = float(lock_ctrl.external_cashflows_today)
                if ds_f > 0.0 and (-(nav_cf - (ds_f + ext_f)) / ds_f) >= dl_limit_f * (1.0 - _FLOAT_GUARD):
                    need_close_marks = True

        if need_close_marks:
            for a in assets:
                if a in active_episodes or has_signal_next or has_deferred_next or is_midnight:
                    m_close = tapes[a].mark_price(start_bars[a] + k_rel, "close", allow_perp_proxy=True)
                    assert m_close is not None
                    current_marks[a] = m_close
            for a in active_syms:
                _process_cancellations(a, close_k)
            if _check_maintenance_and_insolvency(slot=k_rel * PHASES + CLOSE, time_ms=close_k):
                break

            # On-grid funding at close_k (settled BEFORE closing-day daily-loss check & midnight rollover!)
            for a in active_syms:
                rate_d = on_grid_rates.get(a)
                if rate_d is None:
                    continue
                ep = active_episodes.get(a)
                if ep is None or ep.qty == ZERO:
                    continue
                m_close = current_marks[a]
                fund_amt = -ep.qty * m_close * rate_d
                _commit_posting(
                    slot=k_rel * PHASES + CLOSE,
                    time_ms=close_k,
                    asset=a,
                    phase="FUNDING",
                    dc=fund_amt,
                    dq=ZERO,
                    reference=m_close,
                    exec_price=m_close,
                    fee=ZERO,
                    impact=ZERO,
                    funding=fund_amt,
                    mark=m_close,
                    order_key=f"fund@{close_k}",
                    ep=ep,
                )
                if safety_engine is not None:
                    t_ns = _safety_sync_ns(close_k)
                    safety_engine.on_funding_settlement(
                        ObservedFundingRecord(
                            settlement_id=f"fund_{a}_{close_k}",
                            symbol=a,
                            settlement_ns=t_ns,
                            signed_position_qty=ep.qty,
                            funding_rate=rate_d,
                            mark_px=m_close,
                            mark_available_ns=t_ns,
                            observed_funding=fund_amt,
                        )
                    )
                if _check_maintenance_and_insolvency(
                    slot=k_rel * PHASES + CLOSE, time_ms=close_k
                ):
                    break
            if insolvent:
                break

            # Completed 5m mark daily-loss check (BEFORE UTC midnight rollover & BEFORE new risk!)
            if dl_enabled:
                _handle_daily_loss_trigger(now_ms=close_k)

            # UTC midnight rollover AFTER settling closing day!
            if is_midnight:
                closing_nav = _portfolio_nav()
                day_str = datetime.fromtimestamp((close_k - MS_DAY) / 1000.0, UTC).date().isoformat()
                daily_equity.append(
                    {
                        "date": day_str,
                        "nav": str(closing_nav),
                        "slots": sum(positions[x] != ZERO for x in assets),
                    }
                )
                has_uncov = any(
                    ep.qty != ZERO and (not ep.protective_stop_active or ep.protective_stop_qty != abs(ep.qty))
                    for ep in active_episodes.values()
                )
                lock_ctrl.on_utc_midnight_rollover(
                    new_day_ms=close_k,
                    closing_nav=closing_nav,
                    has_uncovered_protection=has_uncov,
                )
                if safety_engine is not None:
                    safety_engine.on_utc_midnight_rollover(
                        new_day_ns=_safety_sync_ns(close_k),
                        marks={a: current_marks[a] for a in active_syms if positions[a] != ZERO},
                    )

        # ---- PHASE 5: DECISION at close_k (= open_{k+1}) ----
        # 5a. Active episode exit/order management (run on all active symbols at every completed 5m close)
        if active_episodes:
            for a in tuple(sorted(active_episodes.keys())):
                ep = active_episodes.get(a)
                if ep is None:
                    continue
                if ep.qty == ZERO and not live_orders[a]:
                    _finalize_episode_if_flat(a, now_ms=close_k)
                    continue
                k_a = start_bars[a] + k_rel
                # Fast-path skip quiet 5m bars for pure X3 without exit callback when no orders/triggers due
                if (
                    cbs.exit is None
                    and not live_orders[a]
                    and not ep.flattening
                    and close_k < ep.cap_ms
                    and (close_k - ep.origin_ms) % MS_4H != 0
                    and (ep.protect_after_ms is None or close_k <= ep.protect_after_ms)
                    and not (cfg.daily_loss.mode == "D2" and lock_ctrl.daily_loss_locked)
                ):
                    continue
                _run_episode_close_decision(a, now_ms=close_k, bar_idx=k_a)
                _finalize_episode_if_flat(a, now_ms=close_k)

        # 5b. Exact t+5m deferred entry confirmations (e.g. ALPHA-04 E)
        if has_deferred_next and not insolvent:
            _run_deferred_confirmations(now_ms=close_k)

        # 5c. New 4H signal clocks (strictly before tape end; never forced cutoff liquidation!)
        if has_signal_next and not insolvent:
            _run_signal_clock(now_ms=close_k)

    # --- Final Accounting Conservation Verification ---
    final_nav = _portfolio_nav()
    if not insolvent:
        # Verify single posting stream conservation
        post_cash = cfg.initial_cash + sum((p.dc for p in postings), ZERO)
        if post_cash != cash:
            raise ResearchError(f"Posting stream cash conservation failed: {post_cash} != {cash}")
        if not active_episodes and all(positions[a] == ZERO for a in assets):
            expected_cash = (
                cfg.initial_cash
                + run_external_cashflows_total
                + gross_total
                - fees_total
                - impact_total
                + funding_total
            )
            if cash != expected_cash:
                raise ResearchError(
                    f"Exact Decimal conservation failed: cash={cash} != expected={expected_cash}"
                )
        for a in assets:
            if a in active_episodes and active_episodes[a].qty != ZERO:
                # No forced cutoff liquidation; open tail reported honestly
                pass

    safety_audit: dict[str, Any] = {
        "trade_mode": resolve_trade_mode().value,
        "data_domain": cfg.data_domain.value,
        "verify_exec_lab_safety": cfg.verify_exec_lab_safety,
        "posting_count": len(postings),
        "single_posting_stream_conserved": (
            cfg.initial_cash + sum((p.dc for p in postings), ZERO) == cash
        ),
        "all_positions_flat": all(positions[a] == ZERO for a in assets),
        "daily_loss_mode": cfg.daily_loss.mode,
        "daily_loss_limit_fraction": str(cfg.daily_loss.limit_fraction),
        "risk_lock_events_count": len(lock_ctrl.events),
    }
    if safety_engine is not None and not insolvent:
        cons = safety_engine.verify_ledger_conservation(
            now_ns=_safety_sync_ns(end_ms), halt_on_violation=False
        )
        safety_audit.update(
            {
                "exec_lab_conserved": cons.conserved,
                "exec_lab_cash_diff": str(cons.cash_diff),
                "exec_lab_fee_diff": str(cons.fee_diff),
                "exec_lab_funding_diff": str(cons.funding_diff),
                "exec_lab_position_diff_qty": str(cons.position_diff_qty),
                "exec_lab_uncovered_protection_qty": str(
                    safety_engine.total_uncovered_protection_qty()
                ),
                "exec_lab_cash_matches_book": safety_engine.cash == cash,
            }
        )
        if not cons.conserved or safety_engine.cash != cash:
            raise StateMachineViolationError(f"exec_lab conservation mismatch: {safety_audit}")

    # Match V20/V21 reporting bar horizon (exclude unused purge-buffer days if flat before cutoff)
    bars_out = total_bars
    last_res = max((tr.episode.resolution_ms for tr in completed_trades), default=start_ms)
    if (
        cfg.require_dev_calendar
        and last_res < OOS_72H_FULL_DAY_END_EXCL_MS
        and OOS_72H_FULL_DAY_END_EXCL_MS > start_ms
    ):
        bars_out = min(bars_out, (OOS_72H_FULL_DAY_END_EXCL_MS - start_ms) // MS_5M)

    return UnifiedReplayResult(
        trades=completed_trades,
        decisions=decisions,
        postings=tuple(postings),
        final_cash=cash,
        final_nav=final_nav,
        initial_cash=cfg.initial_cash,
        external_cashflows_total=run_external_cashflows_total,
        gross_usdt=gross_total,
        fees_usdt=fees_total,
        impact_usdt=impact_total,
        funding_usdt=funding_total,
        turnover_usdt=turnover_total,
        start_ms=start_ms,
        bars=bars_out,
        insolvent=insolvent,
        insolvency_ms=insolvency_ms,
        daily_loss_events=lock_ctrl.events,
        active_risk_locks_end=dict(lock_ctrl.active_risk_locks),
        lock_ledger=lock_ctrl.ledger,
        safety_audit=safety_audit,
        daily_equity=daily_equity,
    )


# ---------------------------------------------------------------------------
# Exact Zero-Diff Parity Comparator vs simulate_v21
# ---------------------------------------------------------------------------


def verify_p_zero_diff_parity(
    unified: UnifiedReplayResult,
    reference: PortfolioResult,
    tapes: Mapping[str, Tape5m],
    spec: PortfolioRiskSpec,
    *,
    cost_label: str,
) -> dict[str, Any]:
    """Compare unified A2 engine against ``simulate_v21`` on origins, qtys, exits, costs, curve, NAV."""
    from .s2_v21_a_port import score_v21

    u_port = unified.to_portfolio_result()
    u_stats, u_curve = score_v21(u_port, dict(tapes), spec)
    r_stats, r_curve = score_v21(reference, dict(tapes), spec)

    u_fills = sorted(
        (tr for tr in unified.trades if tr.episode.filled),
        key=lambda tr: (tr.episode.decision_ms, tr.episode.asset),
    )
    r_fills = sorted(
        (tr for tr in reference.trades if tr.episode.filled),
        key=lambda tr: (tr.episode.decision_ms, tr.episode.asset),
    )

    mismatches: list[dict[str, Any]] = []
    if len(u_fills) != len(r_fills):
        mismatches.append({"field": "filled_count", "unified": len(u_fills), "ref": len(r_fills)})

    max_qty_diff = ZERO
    max_net_diff = ZERO
    max_fee_diff = ZERO
    max_impact_diff = ZERO
    max_funding_diff = ZERO
    exit_ts_diffs = 0
    exit_reason_diffs = 0
    origin_diffs = 0

    for ut, rt in zip(u_fills, r_fills, strict=False):
        ue, re = ut.episode, rt.episode
        if (ue.asset, ue.decision_ms, ue.side) != (re.asset, re.decision_ms, re.side):
            origin_diffs += 1
            mismatches.append(
                {
                    "field": "origin",
                    "unified": (ue.asset, ue.decision_ms, ue.side),
                    "ref": (re.asset, re.decision_ms, re.side),
                }
            )
            continue
        if ue.resolution_ms != re.resolution_ms or ue.first_fill_ms != re.first_fill_ms:
            exit_ts_diffs += 1
            mismatches.append(
                {
                    "field": "timestamps",
                    "asset": ue.asset,
                    "ms": ue.decision_ms,
                    "unified": (ue.first_fill_ms, ue.resolution_ms),
                    "ref": (re.first_fill_ms, re.resolution_ms),
                }
            )
        if ue.exit_reason != re.exit_reason:
            exit_reason_diffs += 1
            mismatches.append(
                {
                    "field": "exit_reason",
                    "asset": ue.asset,
                    "ms": ue.decision_ms,
                    "unified": ue.exit_reason,
                    "ref": re.exit_reason,
                }
            )
        qd = abs(ue.filled_qty - re.filled_qty)
        nd = abs(ue.net_usdt - re.net_usdt)
        fd = abs(ue.fees_usdt - re.fees_usdt)
        id_ = abs(ue.impact_usdt - re.impact_usdt)
        fnd = abs(ue.funding_usdt - re.funding_usdt)
        max_qty_diff = max(max_qty_diff, qd)
        max_net_diff = max(max_net_diff, nd)
        max_fee_diff = max(max_fee_diff, fd)
        max_impact_diff = max(max_impact_diff, id_)
        max_funding_diff = max(max_funding_diff, fnd)
        if any(x != ZERO for x in (qd, nd, fd, id_, fnd)) and len(mismatches) < 20:
            mismatches.append(
                {
                    "field": "economics",
                    "asset": ue.asset,
                    "ms": ue.decision_ms,
                    "qty_diff": str(qd),
                    "net_diff": str(nd),
                    "fee_diff": str(fd),
                    "impact_diff": str(id_),
                    "funding_diff": str(fnd),
                }
            )

    # Daily equity curve exact comparison
    curve_len_match = len(u_curve) == len(r_curve)
    max_daily_nav_diff = 0.0
    max_daily_ret_diff = 0.0
    daily_date_diffs = 0
    for uc, rc in zip(u_curve, r_curve, strict=False):
        if uc["date"] != rc["date"]:
            daily_date_diffs += 1
        max_daily_nav_diff = max(max_daily_nav_diff, abs(uc["nav"] - rc["nav"]))
        max_daily_ret_diff = max(max_daily_ret_diff, abs(uc["daily_return"] - rc["daily_return"]))

    nav_diff_exact = abs(unified.final_nav - reference.final_nav)
    zero_diff = (
        len(u_fills) == len(r_fills)
        and origin_diffs == 0
        and exit_ts_diffs == 0
        and exit_reason_diffs == 0
        and max_qty_diff == ZERO
        and max_net_diff == ZERO
        and max_fee_diff == ZERO
        and max_impact_diff == ZERO
        and max_funding_diff == ZERO
        and nav_diff_exact == ZERO
        and curve_len_match
        and daily_date_diffs == 0
        and max_daily_nav_diff == 0.0
        and max_daily_ret_diff == 0.0
    )

    return {
        "cost_profile": cost_label,
        "zero_diff_passed": zero_diff,
        "filled_origins_unified": len(u_fills),
        "filled_origins_ref": len(r_fills),
        "origin_diffs": origin_diffs,
        "exit_ts_diffs": exit_ts_diffs,
        "exit_reason_diffs": exit_reason_diffs,
        "max_qty_diff_exact": str(max_qty_diff),
        "max_net_diff_exact": str(max_net_diff),
        "max_fee_diff_exact": str(max_fee_diff),
        "max_impact_diff_exact": str(max_impact_diff),
        "max_funding_diff_exact": str(max_funding_diff),
        "final_nav_unified_exact": str(unified.final_nav),
        "final_nav_ref_exact": str(reference.final_nav),
        "final_nav_diff_exact": str(nav_diff_exact),
        "net_return_unified": u_stats["net_return"],
        "net_return_ref": r_stats["net_return"],
        "max_dd_unified": u_stats["max_dd"],
        "max_dd_ref": r_stats["max_dd"],
        "cagr_unified": u_stats["cagr"],
        "cagr_ref": r_stats["cagr"],
        "sharpe_unified": u_stats["sharpe"],
        "sharpe_ref": r_stats["sharpe"],
        "gross_usdt_unified": u_stats["gross_usdt"],
        "gross_usdt_ref": r_stats["gross_usdt"],
        "fees_usdt_unified": u_stats["fees_usdt"],
        "fees_usdt_ref": r_stats["fees_usdt"],
        "impact_usdt_unified": u_stats["impact_usdt"],
        "impact_usdt_ref": r_stats["impact_usdt"],
        "funding_usdt_unified": u_stats["funding_usdt"],
        "funding_usdt_ref": r_stats["funding_usdt"],
        "daily_curve_len_unified": len(u_curve),
        "daily_curve_len_ref": len(r_curve),
        "daily_date_diffs": daily_date_diffs,
        "max_daily_nav_diff": max_daily_nav_diff,
        "max_daily_ret_diff": max_daily_ret_diff,
        "mismatches_sample": mismatches[:20],
        "safety_audit": unified.safety_audit,
    }


__all__ = [
    "DAILY_LOSS_FRONTIER",
    "RISK_TIERS",
    "ActiveEpisode",
    "DailyLossConfig",
    "DailyLossMode",
    "DeferredConfirmContext",
    "DeferredEntry",
    "EngineOrder",
    "EntryContext",
    "EntryDirective",
    "EntryPolicy",
    "ExitContext",
    "ExitDirective",
    "ExitFillPlan",
    "ExitIntentContext",
    "ExitPolicy",
    "FillPolicy",
    "PassiveAction",
    "PassiveBarContext",
    "PolicyCallbacks",
    "RiskContext",
    "RiskPolicy",
    "RiskTierBinding",
    "UnifiedEngineConfig",
    "UnifiedPosting",
    "UnifiedReplayResult",
    "run_unified_replay",
    "verify_p_zero_diff_parity",
]
