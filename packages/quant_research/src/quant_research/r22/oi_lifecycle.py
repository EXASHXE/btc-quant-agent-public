"""Candidate-specific S1 lifecycle bridge & synthetic full-lifecycle evaluator for R22 S2-D.

Reuses accepted S1 ``quant_research.r22.lifecycle`` directly (no dependency on
unmerged S2-A branches). Ships synthetic ``InMemoryTapeSource`` fixtures only;
no real DEV outcome reader or empirical execution license ships in this offline
engineering package.

R2 economic and causal semantics:
  - Recovered intrabar stop touches on an already-open position route directly
    into S1 protective execution at the adverse observed perpetual extreme
    (``low`` for longs, ``high`` for shorts) using shared bar-volume capacity
    without double-counting and without fabricating observed timestamps.
  - Pre-entry intrabar wicks are never applied retrospectively to orders that
    activate at bar close.
  - Unresolved intrabar stop/funding collisions preserve independent
    ``PROTECTIVE_FIRST`` and ``FUNDING_FIRST`` paths, exact original funding
    timestamps, and explicit bar-close availability.
  - Missing mark and missing perpetual bars on the 5m execution clock are
    independently detected; any gap intersecting an open position or live order
    (or an unpriceable terminal bar) invalidates and terminates that account
    path as unsupported with its exact pre-gap prefix preserved and excluded
    from primary economic comparisons. Flat gaps are distinguished cleanly.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import MappingProxyType
from typing import Literal, Protocol

from .._common import DAY, HOUR, ZERO, ResearchError, decimal, exact, timestamp
from .lifecycle import (
    Cancel,
    Execution,
    Intent,
    Observation,
    Record,
    Scenario,
    State,
    Step,
    Terms,
    replay,
)
from .market import DEV_CUTOFF_MS
from .oi_deleveraging import (
    BAR_MS,
    CORE3_SPECS,
    DECISION_MS,
    DEFAULT_POLICY_CONFIG,
    DEV_CALENDAR,
    MECHANISM_ID,
    AssetSpec,
    Bar5m,
    CausalDecisionState,
    DevCalendar,
    PolicyConfig,
    PolicyKind,
    PolicySignal,
    build_causal_states,
    detect_policy_signals,
    rebuild_oi_samples,
)

CostRegime = Literal["BASE", "ADVERSE"]
IntrabarMarkOrder = Literal["LOW_FIRST", "HIGH_FIRST"]

DEFAULT_INITIAL_CASH: Decimal = Decimal("10000")

BASE_EXECUTION = Execution(
    fee_rate=Decimal("0.0005"),  # 5.0 bps taker
    impact=Decimal("0.00015"),  # 1.5 bps half-spread + slippage
    forced_gap=Decimal("0.03"),  # 3.0% forced maintenance gap impact
)

ADVERSE_EXECUTION = Execution(
    fee_rate=Decimal("0.00075"),  # 7.5 bps taker
    impact=Decimal("0.0004"),  # 4.0 bps half-spread + slippage
    forced_gap=Decimal("0.03"),  # 3.0% forced maintenance gap impact
)


@dataclass(frozen=True, slots=True)
class FundingEvent:
    """Exact millisecond funding settlement event (never snapped to an 8h grid)."""

    time_ms: int
    rate: Decimal
    interval_hours: int = 8

    def __post_init__(self) -> None:
        timestamp(self.time_ms)
        decimal(self.rate)
        if self.interval_hours not in (1, 2, 4, 8):
            raise ResearchError(f"Unsupported funding interval_hours: {self.interval_hours}")


@dataclass(frozen=True, slots=True)
class ExtraPrint:
    """Optional sub-bar synthetic execution print (e.g. for cancel-race adversarial tests)."""

    time_ms: int
    mark: Decimal
    trade: Decimal
    capacity: Decimal

    def __post_init__(self) -> None:
        timestamp(self.time_ms)
        if decimal(self.mark) <= 0 or decimal(self.trade) <= 0 or decimal(self.capacity) < 0:
            raise ResearchError("Invalid ExtraPrint values")


@dataclass(frozen=True, slots=True)
class SyntheticMarketTape:
    """Synthetic fixture tape conforming to the S1/S2-D boundary.

    Strictly synthetic in this offline engineering package; historical DEV rows
    must never be relabeled as ``SYNTHETIC``.
    """

    symbol: str
    perp_bars: tuple[Bar5m, ...]
    spot_bars: tuple[Bar5m, ...]
    mark_bars: tuple[Bar5m, ...]
    oi_raw: tuple[
        tuple[int, float, int], ...
    ]  # (create_time_ms, sum_open_interest, stored_avail_ms)
    funding_events: tuple[FundingEvent, ...] = ()
    capacity_override: Mapping[int, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    extra_prints: tuple[ExtraPrint, ...] = ()
    quality: str = "SYNTHETIC"
    provenance: str = "SYNTHETIC_FIXTURE"

    def __post_init__(self) -> None:
        if self.quality != "SYNTHETIC":
            raise ResearchError(
                "Offline S2-D engineering evaluator accepts SYNTHETIC fixtures only; "
                "never relabel historical data as SYNTHETIC"
            )
        if self.symbol not in CORE3_SPECS:
            raise ResearchError(f"Unsupported Core-3 symbol: {self.symbol!r}")
        if not self.perp_bars or not self.mark_bars:
            raise ResearchError("Tape requires non-empty perp_bars and mark_bars")
        object.__setattr__(
            self, "capacity_override", MappingProxyType(dict(self.capacity_override))
        )


class TapeSource(Protocol):
    """Abstract source boundary for synthetic fixtures or future QA-bound DEV adapters."""

    def get_tape(self, symbol: str, start_ms: int, end_ms: int) -> SyntheticMarketTape: ...


class InMemoryTapeSource:
    """Pure in-memory synthetic tape source enforcing pre-cutoff slicing."""

    def __init__(self, tapes: Mapping[str, SyntheticMarketTape]) -> None:
        self._tapes = dict(tapes)

    def get_tape(self, symbol: str, start_ms: int, end_ms: int) -> SyntheticMarketTape:
        s = timestamp(start_ms)
        e = timestamp(end_ms)
        if not (s < e <= DEV_CUTOFF_MS):
            raise ResearchError(
                f"Requested tape window [{s}, {e}) violates cutoff ({DEV_CUTOFF_MS})"
            )
        if symbol not in self._tapes:
            raise ResearchError(f"Symbol {symbol!r} not in InMemoryTapeSource")
        tape = self._tapes[symbol]
        return SyntheticMarketTape(
            symbol=tape.symbol,
            perp_bars=tuple(b for b in tape.perp_bars if s <= b.open_ms and b.close_ms < e),
            spot_bars=tuple(b for b in tape.spot_bars if s <= b.open_ms and b.close_ms < e),
            mark_bars=tuple(b for b in tape.mark_bars if s <= b.open_ms and b.close_ms < e),
            oi_raw=tuple(r for r in tape.oi_raw if s <= r[0] < e),
            funding_events=tuple(f for f in tape.funding_events if s <= f.time_ms < e),
            capacity_override={k: v for k, v in tape.capacity_override.items() if s <= k < e},
            extra_prints=tuple(p for p in tape.extra_prints if s <= p.time_ms < e),
            quality=tape.quality,
            provenance=tape.provenance,
        )


@dataclass(frozen=True, slots=True)
class EvalPath:
    """One complete execution, OI-lag, cost, and funding-ordering scenario path."""

    oi_lag_ms: int
    cost_regime: CostRegime = "BASE"
    funding_ordering: Scenario = "PROTECTIVE_FIRST"
    include_intrabar_mark_stress: bool = True
    intrabar_mark_order: IntrabarMarkOrder = "LOW_FIRST"
    initial_cash: Decimal = DEFAULT_INITIAL_CASH
    activation_ms_override: int | None = None
    cancel_ms_override: int | None = None
    volume_capacity_frac_override: Decimal | None = None
    execution_override: Execution | None = None
    enforce_oi_stored_floor: bool = True

    def __post_init__(self) -> None:
        if type(self.oi_lag_ms) is not int or self.oi_lag_ms < 0 or self.oi_lag_ms % BAR_MS != 0:
            raise ResearchError(
                f"oi_lag_ms must be a non-negative 5m multiple, got {self.oi_lag_ms}"
            )
        if decimal(self.initial_cash) <= 0:
            raise ResearchError("initial_cash must be positive")
        if self.activation_ms_override is not None:
            timestamp(self.activation_ms_override)
        if self.cancel_ms_override is not None:
            timestamp(self.cancel_ms_override)

    @property
    def execution(self) -> Execution:
        if self.execution_override is not None:
            return self.execution_override
        return BASE_EXECUTION if self.cost_regime == "BASE" else ADVERSE_EXECUTION

    @property
    def activation_ms(self) -> int:
        if self.activation_ms_override is not None:
            return self.activation_ms_override
        return BAR_MS if self.cost_regime == "BASE" else 2 * BAR_MS

    @property
    def cancel_ms(self) -> int:
        if self.cancel_ms_override is not None:
            return self.cancel_ms_override
        return 0

    @property
    def volume_capacity_frac(self) -> Decimal:
        if self.volume_capacity_frac_override is not None:
            return self.volume_capacity_frac_override
        return Decimal("0.001") if self.cost_regime == "BASE" else Decimal("0.0005")


@dataclass(frozen=True, slots=True)
class EpisodeSummary:
    """Full-lifecycle attribution for one submitted originating episode."""

    episode_id: str
    origin_ms: int
    side: int
    spot_regime: str
    reason: str
    requested_qty: Decimal
    filled_qty: Decimal
    planned_risk: Decimal
    filled_risk: Decimal
    peak_risk: Decimal
    net_pnl: Decimal | None
    net_r: Decimal | None
    fees: Decimal
    funding: Decimal
    exit_status: str
    opened_ms: int | None
    closed_ms: int | None
    holding_ms: int
    suppressed_children: int


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """Complete deterministic accounting and diagnostics for one policy & path run."""

    mechanism_id: str
    symbol: str
    policy_kind: PolicyKind
    path: EvalPath
    initial_cash: Decimal
    final_cash: Decimal
    final_nav: Decimal
    total_return: Decimal | None
    total_fees: Decimal
    total_funding: Decimal
    max_drawdown: Decimal
    insolvent: bool
    reconciliation_error: Decimal
    decision_slots: int
    ready_slots: int
    distinct_episodes: int
    submitted_episodes: int
    filled_episodes: int
    partial_episodes: int
    unfilled_cancelled_episodes: int
    rejected_episodes: int
    displaced_occupied_count: int
    suppressed_cooldown_count: int
    declined_count: int
    declined_reasons: Mapping[str, int]
    net_r_per_origin: Decimal | None
    net_r_per_filled: Decimal | None
    capital_time_margin_hours: Decimal
    capital_time_notional_hours: Decimal
    unsampled_stop_crossings: int
    intrabar_stop_triggers: int
    forced_liquidations: int
    funding_coupons_seen: int
    missing_mark_bars: int
    missing_perp_bars: int
    flat_gap_bars: int
    exposed_gap_bars: int
    path_supported: bool
    excluded_from_primary: bool
    unsupported_reason: str | None
    unsupported_gap_ms: int | None
    states: tuple[CausalDecisionState, ...]
    signals: tuple[PolicySignal, ...]
    episodes: tuple[EpisodeSummary, ...]
    daily_nav: Mapping[str, Decimal]
    steps: tuple[Step, ...]


@dataclass(frozen=True, slots=True)
class PairedComparisonResult:
    """Paired common-state & independent-account comparison of candidate vs controls."""

    symbol: str
    path: EvalPath
    candidate: EvaluationResult
    price_displacement_only: EvaluationResult
    oi_shock_revert: EvaluationResult
    oi_shock_continue: EvaluationResult
    cash: EvaluationResult

    @property
    def excluded_policies(self) -> tuple[str, ...]:
        pairs = (
            ("candidate", self.candidate),
            ("price_displacement_only", self.price_displacement_only),
            ("oi_shock_revert", self.oi_shock_revert),
            ("oi_shock_continue", self.oi_shock_continue),
            ("cash", self.cash),
        )
        return tuple(name for name, res in pairs if res.excluded_from_primary)

    @property
    def primary_comparison_valid(self) -> bool:
        return len(self.excluded_policies) == 0


@exact
def _floor_step(value: Decimal, step: Decimal) -> Decimal:
    units = (decimal(value) / decimal(step)).to_integral_value(rounding=ROUND_FLOOR)
    return units * decimal(step)


@exact
def _ceil_step(value: Decimal, step: Decimal) -> Decimal:
    units = (decimal(value) / decimal(step)).to_integral_value(rounding=ROUND_CEILING)
    return units * decimal(step)


def _compute_stop_price(
    *,
    mark: Decimal,
    side: int,
    perp_vol: float,
    asset: AssetSpec,
    config: PolicyConfig,
) -> Decimal:
    vol_dec = Decimal(f"{perp_vol:.10f}")
    raw_frac = config.stop_vol_mult * vol_dec
    stop_frac = min(config.max_stop_frac, max(config.min_stop_frac, raw_frac))
    if side == 1:
        raw_stop = mark * (Decimal("1") - stop_frac)
        return _floor_step(raw_stop, asset.order_tick)
    raw_stop = mark * (Decimal("1") + stop_frac)
    return _ceil_step(raw_stop, asset.order_tick)


def _bar_capacity(
    bar: Bar5m,
    *,
    asset: AssetSpec,
    path: EvalPath,
    capacity_override: Mapping[int, Decimal],
) -> Decimal:
    if bar.close_ms in capacity_override:
        cap = decimal(capacity_override[bar.close_ms])
        if cap < 0 or (cap > 0 and cap % asset.lot != 0):
            raise ResearchError(f"Invalid capacity_override at {bar.close_ms}: {cap}")
        return cap
    if bar.volume <= 0:
        return ZERO
    return _floor_step(bar.volume * path.volume_capacity_frac, asset.lot)


@dataclass(frozen=True, slots=True)
class _ExecutionClockAudit:
    expected_closes: tuple[int, ...]
    perp_by_close: Mapping[int, Bar5m]
    mark_by_close: Mapping[int, Bar5m]
    all_mark_sorted: tuple[Bar5m, ...]
    execution_gaps: Mapping[int, str]
    missing_mark_bars: int
    missing_perp_bars: int
    funding_events: tuple[FundingEvent, ...]
    extra_prints: tuple[ExtraPrint, ...]
    terminal_is_gap: bool


def _audit_execution_clock(
    tape: SyntheticMarketTape,
    *,
    start_ms: int,
    terminal_ms: int,
) -> _ExecutionClockAudit:
    """Audit paired 5m mark/perp execution-clock integrity across ``[start_ms, terminal_ms]``."""
    perp_by_close: dict[int, Bar5m] = {}
    for b in tape.perp_bars:
        if start_ms <= b.close_ms <= terminal_ms:
            if b.close_ms in perp_by_close:
                raise ResearchError(f"Duplicate perp bar close_ms {b.close_ms}")
            perp_by_close[b.close_ms] = b

    mark_by_close: dict[int, Bar5m] = {}
    for b in tape.mark_bars:
        if start_ms <= b.close_ms <= terminal_ms:
            if b.close_ms in mark_by_close:
                raise ResearchError(f"Duplicate mark bar close_ms {b.close_ms}")
            mark_by_close[b.close_ms] = b

    all_mark_sorted = tuple(sorted(tape.mark_bars, key=lambda b: b.close_ms))

    first_close = ((start_ms + BAR_MS - 1) // BAR_MS) * BAR_MS
    expected_closes = tuple(range(first_close, terminal_ms + 1, BAR_MS))

    execution_gaps: dict[int, str] = {}
    missing_mark = 0
    missing_perp = 0
    for close_ms in expected_closes:
        has_mark = close_ms in mark_by_close
        has_perp = close_ms in perp_by_close
        if not has_mark:
            missing_mark += 1
        if not has_perp:
            missing_perp += 1
        if not has_mark and not has_perp:
            execution_gaps[close_ms] = "MISSING_MARK_AND_PERP"
        elif not has_mark:
            execution_gaps[close_ms] = "MISSING_MARK"
        elif not has_perp:
            execution_gaps[close_ms] = "MISSING_PERP"

    funding_by_ms: dict[int, FundingEvent] = {}
    for fe in tape.funding_events:
        if start_ms <= fe.time_ms <= terminal_ms:
            if fe.time_ms in funding_by_ms:
                raise ResearchError(f"Duplicate funding timestamp {fe.time_ms}")
            funding_by_ms[fe.time_ms] = fe

    extra_by_ms: dict[int, ExtraPrint] = {}
    for ep in tape.extra_prints:
        if start_ms <= ep.time_ms <= terminal_ms:
            if ep.time_ms in extra_by_ms or ep.time_ms in perp_by_close:
                raise ResearchError(f"Colliding extra_print timestamp {ep.time_ms}")
            extra_by_ms[ep.time_ms] = ep

    return _ExecutionClockAudit(
        expected_closes=expected_closes,
        perp_by_close=MappingProxyType(perp_by_close),
        mark_by_close=MappingProxyType(mark_by_close),
        all_mark_sorted=all_mark_sorted,
        execution_gaps=MappingProxyType(execution_gaps),
        missing_mark_bars=missing_mark,
        missing_perp_bars=missing_perp,
        funding_events=tuple(funding_by_ms[k] for k in sorted(funding_by_ms)),
        extra_prints=tuple(extra_by_ms[k] for k in sorted(extra_by_ms)),
        terminal_is_gap=terminal_ms in execution_gaps,
    )


def _latest_closed_mark(all_mark_sorted: Sequence[Bar5m], ts_ms: int) -> Decimal | None:
    latest: Decimal | None = None
    for mb in all_mark_sorted:
        if mb.close_ms <= ts_ms:
            latest = mb.close
        else:
            break
    return latest


class _ActiveEpisodeTracker:
    """Mutable per-run policy memory (always created fresh per scenario path)."""

    def __init__(
        self,
        *,
        asset: AssetSpec,
        execution: Execution,
        config: PolicyConfig,
        signals_by_ms: Mapping[int, PolicySignal],
        last_origin_ms: int,
    ) -> None:
        self.asset = asset
        self.execution = execution
        self.config = config
        self.signals_by_ms = signals_by_ms
        self.last_origin_ms = last_origin_ms

        self.active_episode_id: str | None = None
        self.active_entry_key: str | None = None
        self.active_exit_due_ms: int | None = None
        self.exit_seq: int = 0

        self.last_seen_state: State | None = None
        self.last_seen_source: str | None = None

        self.displaced_occupied: list[PolicySignal] = []
        self.declined_reasons: dict[str, int] = {}
        self.submitted_meta: dict[str, dict[str, object]] = {}

    def _decline(self, reason: str) -> None:
        self.declined_reasons[reason] = self.declined_reasons.get(reason, 0) + 1

    def __call__(self, row: Record, state: State) -> list[Intent | Cancel]:
        # Track exact committed state on every callback so the lazy causal record
        # generator knows exposure entering the next interval with zero shadowing.
        self.last_seen_state = state
        self.last_seen_source = row.source

        # Policy acts only on 5m bar closes, never on intrabar stops, mark extremes, or off-grid funding.
        if not row.source.startswith("BAR:"):
            return []

        now = row.available_ms
        actions: list[Intent | Cancel] = []

        # Clear completed episode handle once completely flat with no live orders.
        if self.active_episode_id is not None and state.quantity == ZERO and not state.orders:
            self.active_episode_id = None
            self.active_entry_key = None
            self.active_exit_due_ms = None
            self.exit_seq = 0

        # Manage live entry order cancellation after its first active matching bar.
        if self.active_episode_id is not None and self.active_entry_key is not None:
            for order in state.orders:
                if (
                    order.intent.key == self.active_entry_key
                    and order.cancel_ms is None
                    and now >= order.active_ms
                ):
                    actions.append(Cancel(order.intent.key))

        # Manage scheduled time exit at origin + hold_horizon_ms (re-issue if partial exit remains).
        if (
            self.active_episode_id is not None
            and self.active_exit_due_ms is not None
            and now >= self.active_exit_due_ms
            and state.quantity != ZERO
        ):
            has_live_entry = any(o.intent.stop is not None for o in state.orders)
            pending_exit = sum(
                (o.remaining for o in state.orders if o.intent.stop is None),
                ZERO,
            )
            uncovered = abs(state.quantity) - pending_exit
            if not has_live_entry and uncovered > ZERO:
                self.exit_seq += 1
                exit_delta = -uncovered if state.quantity > ZERO else uncovered
                actions.append(
                    Intent(
                        key=f"{self.active_episode_id}:EXIT:{self.exit_seq}",
                        delta=exit_delta,
                        stop=None,
                    )
                )

        # Evaluate new 15m decision signal.
        sig = self.signals_by_ms.get(now)
        if sig is None or sig.disposition != "EMIT" or sig.episode_id is None:
            return actions

        if now > self.last_origin_ms:
            self._decline("PAST_LAST_ORIGIN")
            return actions

        if state.quantity != ZERO or state.orders or actions:
            self.displaced_occupied.append(sig)
            return actions

        mark = row.value.mark
        if sig.state.perp_vol is None:
            self._decline("MISSING_VOLATILITY")
            return actions

        stop = _compute_stop_price(
            mark=mark,
            side=sig.side,
            perp_vol=sig.state.perp_vol,
            asset=self.asset,
            config=self.config,
        )
        if stop <= ZERO or (mark - stop) * sig.side <= ZERO:
            self._decline("INVALID_STOP_GEOMETRY")
            return actions

        entry_quote, _ = self.execution.quote(mark, sig.side)
        risk_per_coin = abs(entry_quote - stop)
        if risk_per_coin <= ZERO:
            self._decline("INVALID_RISK_DISTANCE")
            return actions

        risk_qty = (state.nav * self.config.risk_budget_frac) / risk_per_coin
        cap_qty = (state.nav * self.config.max_gross_notional_frac) / mark
        qty = _floor_step(min(risk_qty, cap_qty), self.asset.lot)
        if qty < self.asset.min_qty or qty * mark < self.asset.min_notional:
            self._decline("BELOW_MIN_SIZE_OR_NOTIONAL")
            return actions

        entry_key = f"{sig.episode_id}:ENTRY"
        self.active_episode_id = sig.episode_id
        self.active_entry_key = entry_key
        self.active_exit_due_ms = now + self.config.hold_horizon_ms
        self.exit_seq = 0
        self.submitted_meta[sig.episode_id] = {
            "origin_ms": now,
            "side": sig.side,
            "spot_regime": sig.state.spot_regime,
            "reason": sig.reason,
            "requested_qty": qty,
            "planned_risk": qty * risk_per_coin,
            "stop": stop,
            "entry_key": entry_key,
        }
        actions.append(Intent(key=entry_key, delta=qty * sig.side, stop=stop))
        return actions


class _CausalRecordStream:
    """Lazy, strictly causal S1 record generator consumed step-by-step by ``lifecycle.replay``.

    Uses ONLY committed prior ``State`` observed via ``tracker`` and the current
    5m bar OHLC/funding events. Never fabricates observed timestamps.
    """

    def __init__(
        self,
        *,
        tape: SyntheticMarketTape,
        audit: _ExecutionClockAudit,
        asset: AssetSpec,
        path: EvalPath,
        tracker: _ActiveEpisodeTracker,
        terminal_ms: int,
    ) -> None:
        self.tape = tape
        self.audit = audit
        self.asset = asset
        self.path = path
        self.tracker = tracker
        self.terminal_ms = terminal_ms

        self.unsupported_intrabar_reason: str | None = None
        self.unsupported_intrabar_ms: int | None = None
        self._last_yielded_source: str | None = None
        self._last_valid_mark: Decimal | None = None
        self._last_valid_trade: Decimal | None = None

    def _emit(self, record: Record) -> Record:
        self._last_yielded_source = record.source
        return record

    def _make_record(
        self,
        *,
        source: str,
        time_ms: int,
        available_ms: int,
        mark: Decimal,
        trade: Decimal | None = None,
        capacity: Decimal = ZERO,
        rate: Decimal | None = None,
        sequence: Scenario | Literal["UNKNOWN"] | None = None,
        terminal: bool = False,
    ) -> Record:
        return Record(
            instrument=self.tape.symbol,
            source=source,
            time_ms=time_ms,
            available_ms=available_ms,
            value=Observation(
                mark=mark,
                trade=trade,
                capacity=capacity,
                rate=rate,
                sequence=sequence,
            ),
            provenance=self.tape.provenance,
            quality=self.tape.quality,
            terminal=terminal,
        )

    def __iter__(self) -> Iterator[Record]:
        funding_idx = 0
        extra_idx = 0
        fundings = self.audit.funding_events
        extras = self.audit.extra_prints

        for close_ms in self.audit.expected_closes:
            if close_ms in self.audit.execution_gaps:
                # Emit any funding events in this missing interval only for flat-gap
                # continuity (any exposed gap truncates the replay prefix <= bar_open_ms).
                while funding_idx < len(fundings) and fundings[funding_idx].time_ms <= close_ms:
                    fe = fundings[funding_idx]
                    funding_idx += 1
                    mark_px = _latest_closed_mark(self.audit.all_mark_sorted, fe.time_ms)
                    if mark_px is None:
                        raise ResearchError(
                            f"Funding settlement at {fe.time_ms} has no preceding closed mark price"
                        )
                    yield self._emit(
                        self._make_record(
                            source=f"FUNDING:{fe.time_ms}",
                            time_ms=fe.time_ms,
                            available_ms=fe.time_ms,
                            mark=mark_px,
                            rate=fe.rate,
                        )
                    )
                while extra_idx < len(extras) and extras[extra_idx].time_ms <= close_ms:
                    extra_idx += 1
                continue

            pbar = self.audit.perp_by_close[close_ms]
            mbar = self.audit.mark_by_close[close_ms]
            self._last_valid_mark = mbar.close
            self._last_valid_trade = pbar.close
            bar_cap = _bar_capacity(
                pbar,
                asset=self.asset,
                path=self.path,
                capacity_override=self.tape.capacity_override,
            )
            is_term = close_ms == self.terminal_ms and not self.audit.terminal_is_gap

            # Collect sub-bar extra prints and funding events inside (bar_open_ms, close_ms].
            bar_extras: list[ExtraPrint] = []
            while extra_idx < len(extras) and extras[extra_idx].time_ms < close_ms:
                bar_extras.append(extras[extra_idx])
                extra_idx += 1

            bar_fundings: list[FundingEvent] = []
            while funding_idx < len(fundings) and fundings[funding_idx].time_ms <= close_ms:
                bar_fundings.append(fundings[funding_idx])
                funding_idx += 1

            # Emit any sub-bar ExtraPrints (and any funding at or before each ExtraPrint).
            remaining_fundings: list[FundingEvent] = []
            f_pos = 0
            for ep in bar_extras:
                while f_pos < len(bar_fundings) and bar_fundings[f_pos].time_ms < ep.time_ms:
                    fe = bar_fundings[f_pos]
                    f_pos += 1
                    mark_px = _latest_closed_mark(self.audit.all_mark_sorted, fe.time_ms)
                    if mark_px is None:
                        raise ResearchError(
                            f"Funding settlement at {fe.time_ms} has no preceding closed mark price"
                        )
                    yield self._emit(
                        self._make_record(
                            source=f"FUNDING:{fe.time_ms}",
                            time_ms=fe.time_ms,
                            available_ms=fe.time_ms,
                            mark=mark_px,
                            rate=fe.rate,
                        )
                    )
                ep_rate: Decimal | None = None
                ep_seq: Scenario | Literal["UNKNOWN"] | None = None
                if f_pos < len(bar_fundings) and bar_fundings[f_pos].time_ms == ep.time_ms:
                    ep_rate = bar_fundings[f_pos].rate
                    ep_seq = "UNKNOWN"
                    f_pos += 1
                yield self._emit(
                    self._make_record(
                        source=f"EXTRA:{ep.time_ms}",
                        time_ms=ep.time_ms,
                        available_ms=ep.time_ms,
                        mark=ep.mark,
                        trade=ep.trade,
                        capacity=ep.capacity,
                        rate=ep_rate,
                        sequence=ep_seq,
                    )
                )
            remaining_fundings.extend(bar_fundings[f_pos:])

            # Inspect committed exposure entering this bar's intrabar extreme / close.
            st = self.tracker.last_seen_state
            already_triggered = (
                st is not None
                and st.quantity != ZERO
                and self._last_yielded_source is not None
                and self.tracker.last_seen_source != self._last_yielded_source
            )
            exposed_qty = st.quantity if st is not None else ZERO
            exposed_stop = st.stop if st is not None else None

            wick_touched = False
            adverse_trade: Decimal | None = None
            adverse_mark: Decimal = mbar.close
            if exposed_qty != ZERO and exposed_stop is not None and not already_triggered:
                if exposed_qty > ZERO and pbar.low <= exposed_stop and pbar.low < pbar.close:
                    wick_touched = True
                    adverse_trade = pbar.low
                    adverse_mark = (
                        min(mbar.low, mbar.close)
                        if self.path.include_intrabar_mark_stress
                        else mbar.close
                    )
                elif exposed_qty < ZERO and pbar.high >= exposed_stop and pbar.high > pbar.close:
                    wick_touched = True
                    adverse_trade = pbar.high
                    adverse_mark = (
                        max(mbar.high, mbar.close)
                        if self.path.include_intrabar_mark_stress
                        else mbar.close
                    )

            if wick_touched:
                assert adverse_trade is not None
                used_cap = min(abs(exposed_qty), bar_cap)
                rem_cap = bar_cap - used_cap

                if len(remaining_fundings) > 1:
                    if self.unsupported_intrabar_reason is None:
                        self.unsupported_intrabar_reason = "UNSUPPORTED_MULTI_FUNDING_INTRABAR_STOP"
                        self.unsupported_intrabar_ms = close_ms
                    # Emit remaining funding events so replay completes cleanly before truncation.
                    for fe in remaining_fundings:
                        if fe.time_ms < close_ms:
                            mark_px = _latest_closed_mark(self.audit.all_mark_sorted, fe.time_ms)
                            if mark_px is None:
                                raise ResearchError(
                                    f"Funding settlement at {fe.time_ms} has no preceding closed mark price"
                                )
                            yield self._emit(
                                self._make_record(
                                    source=f"FUNDING:{fe.time_ms}",
                                    time_ms=fe.time_ms,
                                    available_ms=fe.time_ms,
                                    mark=mark_px,
                                    rate=fe.rate,
                                )
                            )
                    on_grid_fe = next(
                        (f for f in remaining_fundings if f.time_ms == close_ms), None
                    )
                    yield self._emit(
                        self._make_record(
                            source=f"BAR:{close_ms}",
                            time_ms=close_ms,
                            available_ms=close_ms,
                            mark=mbar.close,
                            trade=pbar.close,
                            capacity=bar_cap,
                            rate=on_grid_fe.rate if on_grid_fe is not None else None,
                            sequence="UNKNOWN" if on_grid_fe is not None else None,
                            terminal=is_term,
                        )
                    )
                    continue

                if not remaining_fundings:
                    # Pure intrabar stop touch (no funding collision inside bar).
                    if self.path.include_intrabar_mark_stress and adverse_mark != mbar.close:
                        yield self._emit(
                            self._make_record(
                                source=f"MARK_EXTREME:{close_ms}:ADVERSE",
                                time_ms=close_ms,
                                available_ms=close_ms,
                                mark=adverse_mark,
                            )
                        )
                    yield self._emit(
                        self._make_record(
                            source=f"INTRABAR_STOP:{close_ms}",
                            time_ms=close_ms,
                            available_ms=close_ms,
                            mark=mbar.close,
                            trade=adverse_trade,
                            capacity=bar_cap,
                        )
                    )
                    yield self._emit(
                        self._make_record(
                            source=f"BAR:{close_ms}",
                            time_ms=close_ms,
                            available_ms=close_ms,
                            mark=mbar.close,
                            trade=pbar.close,
                            capacity=rem_cap,
                            terminal=is_term,
                        )
                    )
                    continue

                # Single funding settlement inside the wick bar: preserve exact original
                # settlement timestamp, explicit bar-close availability, and two-path ordering.
                fe = remaining_fundings[0]
                if fe.time_ms == close_ms:
                    if self.path.include_intrabar_mark_stress and adverse_mark != mbar.close:
                        yield self._emit(
                            self._make_record(
                                source=f"MARK_EXTREME:{close_ms}:ADVERSE",
                                time_ms=close_ms,
                                available_ms=close_ms,
                                mark=adverse_mark,
                            )
                        )
                    yield self._emit(
                        self._make_record(
                            source=f"INTRABAR_STOP:{close_ms}",
                            time_ms=close_ms,
                            available_ms=close_ms,
                            mark=mbar.close,
                            trade=adverse_trade,
                            capacity=bar_cap,
                            rate=fe.rate,
                            sequence="UNKNOWN",
                        )
                    )
                    yield self._emit(
                        self._make_record(
                            source=f"BAR:{close_ms}",
                            time_ms=close_ms,
                            available_ms=close_ms,
                            mark=mbar.close,
                            trade=pbar.close,
                            capacity=rem_cap,
                            terminal=is_term,
                        )
                    )
                    continue

                # Off-grid funding strictly inside (bar_open_ms, close_ms).
                settle_mark = _latest_closed_mark(self.audit.all_mark_sorted, fe.time_ms)
                if settle_mark is None:
                    raise ResearchError(
                        f"Funding settlement at {fe.time_ms} has no preceding closed mark price"
                    )
                if self.path.funding_ordering == "FUNDING_FIRST":
                    yield self._emit(
                        self._make_record(
                            source=f"FUNDING:{fe.time_ms}",
                            time_ms=fe.time_ms,
                            available_ms=fe.time_ms,
                            mark=settle_mark,
                            rate=fe.rate,
                        )
                    )
                    if self.path.include_intrabar_mark_stress and adverse_mark != mbar.close:
                        yield self._emit(
                            self._make_record(
                                source=f"MARK_EXTREME:{close_ms}:ADVERSE",
                                time_ms=close_ms,
                                available_ms=close_ms,
                                mark=adverse_mark,
                            )
                        )
                    yield self._emit(
                        self._make_record(
                            source=f"INTRABAR_STOP:{close_ms}",
                            time_ms=close_ms,
                            available_ms=close_ms,
                            mark=mbar.close,
                            trade=adverse_trade,
                            capacity=bar_cap,
                        )
                    )
                else:
                    # PROTECTIVE_FIRST: stop executes before settlement at exact fe.time_ms
                    # while keeping information availability explicitly at close_ms.
                    yield self._emit(
                        self._make_record(
                            source=f"INTRABAR_STOP_FUNDING:{fe.time_ms}:{close_ms}",
                            time_ms=fe.time_ms,
                            available_ms=close_ms,
                            mark=settle_mark,
                            trade=adverse_trade,
                            capacity=bar_cap,
                            rate=fe.rate,
                            sequence="PROTECTIVE_FIRST",
                        )
                    )
                    if self.path.include_intrabar_mark_stress and adverse_mark != mbar.close:
                        yield self._emit(
                            self._make_record(
                                source=f"MARK_EXTREME:{close_ms}:ADVERSE",
                                time_ms=close_ms,
                                available_ms=close_ms,
                                mark=adverse_mark,
                            )
                        )
                yield self._emit(
                    self._make_record(
                        source=f"BAR:{close_ms}",
                        time_ms=close_ms,
                        available_ms=close_ms,
                        mark=mbar.close,
                        trade=pbar.close,
                        capacity=rem_cap,
                        terminal=is_term,
                    )
                )
                continue

            # Normal bar without intrabar perp stop touch.
            on_grid_fe: FundingEvent | None = None
            for fe in remaining_fundings:
                if fe.time_ms == close_ms:
                    on_grid_fe = fe
                else:
                    mark_px = _latest_closed_mark(self.audit.all_mark_sorted, fe.time_ms)
                    if mark_px is None:
                        raise ResearchError(
                            f"Funding settlement at {fe.time_ms} has no preceding closed mark price"
                        )
                    yield self._emit(
                        self._make_record(
                            source=f"FUNDING:{fe.time_ms}",
                            time_ms=fe.time_ms,
                            available_ms=fe.time_ms,
                            mark=mark_px,
                            rate=fe.rate,
                        )
                    )

            # Intrabar adverse mark extremes at bar close_ms (zero fabricated timestamps).
            if self.path.include_intrabar_mark_stress and exposed_qty != ZERO:
                extremes: list[tuple[str, Decimal]] = []
                if self.path.intrabar_mark_order == "LOW_FIRST":
                    if mbar.low < mbar.close:
                        extremes.append(("LOW", mbar.low))
                    if mbar.high > mbar.close:
                        extremes.append(("HIGH", mbar.high))
                else:
                    if mbar.high > mbar.close:
                        extremes.append(("HIGH", mbar.high))
                    if mbar.low < mbar.close:
                        extremes.append(("LOW", mbar.low))
                for tag, extreme_mark in extremes:
                    yield self._emit(
                        self._make_record(
                            source=f"MARK_EXTREME:{close_ms}:{tag}",
                            time_ms=close_ms,
                            available_ms=close_ms,
                            mark=extreme_mark,
                        )
                    )

            yield self._emit(
                self._make_record(
                    source=f"BAR:{close_ms}",
                    time_ms=close_ms,
                    available_ms=close_ms,
                    mark=mbar.close,
                    trade=pbar.close,
                    capacity=bar_cap,
                    rate=on_grid_fe.rate if on_grid_fe is not None else None,
                    sequence="UNKNOWN" if on_grid_fe is not None else None,
                    terminal=is_term,
                )
            )

        # If terminal_ms itself had a mark/perp gap, append a strictly internal sentinel
        # so lifecycle.replay closes cleanly; evaluate_oi_deleveraging discards this step
        # immediately and marks the path unsupported without fabricating any flatten.
        if self.audit.terminal_is_gap and self._last_valid_mark is not None:
            assert self._last_valid_trade is not None
            yield self._emit(
                self._make_record(
                    source=f"INTERNAL_TERMINAL_SENTINEL:{self.terminal_ms}",
                    time_ms=self.terminal_ms,
                    available_ms=self.terminal_ms,
                    mark=self._last_valid_mark,
                    trade=self._last_valid_trade,
                    capacity=ZERO,
                    terminal=True,
                )
            )


def _apply_execution_gap_invalidation(
    *,
    steps: tuple[Step, ...],
    audit: _ExecutionClockAudit,
    terminal_ms: int,
    intrabar_unsupported_reason: str | None,
    intrabar_unsupported_ms: int | None,
) -> tuple[tuple[Step, ...], bool, str | None, int | None, int, int]:
    """Enforce paired mark/perp integrity across the causal step sequence.

    Returns ``(effective_steps, path_supported, unsupported_reason, unsupported_gap_ms,
    flat_gap_bars, exposed_gap_bars)``.
    """
    # Discard internal terminal sentinel if terminal_ms itself was a gap.
    clean_steps = tuple(
        s for s in steps if not s.record.source.startswith("INTERNAL_TERMINAL_SENTINEL:")
    )

    flat_gaps = 0
    exposed_gap_ms: int | None = None
    exposed_reason: str | None = None

    for gap_ms in sorted(audit.execution_gaps):
        gap_kind = audit.execution_gaps[gap_ms]
        gap_open_ms = gap_ms - BAR_MS
        # Find the latest valid step strictly before the missing interval (gap_open_ms, gap_ms].
        prev_idx = -1
        for idx, step in enumerate(clean_steps):
            if step.record.time_ms <= gap_open_ms:
                prev_idx = idx
            else:
                break

        if prev_idx >= 0:
            prev_state = clean_steps[prev_idx].state
            is_exposed = prev_state.quantity != ZERO or bool(prev_state.orders)
        else:
            is_exposed = False

        if gap_ms == terminal_ms:
            exposed_gap_ms = gap_ms
            exposed_reason = (
                f"TERMINAL_EXPOSED_{gap_kind}" if is_exposed else f"TERMINAL_{gap_kind}"
            )
            return (
                clean_steps[: prev_idx + 1] if prev_idx >= 0 else (),
                False,
                exposed_reason,
                exposed_gap_ms,
                flat_gaps,
                1 if is_exposed else 0,
            )

        if is_exposed:
            exposed_gap_ms = gap_ms
            exposed_reason = f"EXPOSED_{gap_kind}"
            return (
                clean_steps[: prev_idx + 1],
                False,
                exposed_reason,
                exposed_gap_ms,
                flat_gaps,
                1,
            )

        flat_gaps += 1

    if intrabar_unsupported_reason is not None and intrabar_unsupported_ms is not None:
        cutoff_ms = intrabar_unsupported_ms - BAR_MS
        kept = tuple(s for s in clean_steps if s.record.time_ms <= cutoff_ms)
        return kept, False, intrabar_unsupported_reason, intrabar_unsupported_ms, flat_gaps, 0

    return clean_steps, True, None, None, flat_gaps, 0


@exact
def _reconcile_postings_and_episodes(
    *,
    steps: Sequence[Step],
    initial_cash: Decimal,
    submitted_meta: Mapping[str, Mapping[str, object]],
    suppressed_by_parent: Mapping[str, int],
    perp_by_close: Mapping[int, Bar5m],
    unsupported_reason: str | None = None,
) -> tuple[
    Decimal,
    Decimal,
    Decimal,
    Decimal,
    Decimal,
    Decimal,
    int,
    int,
    int,
    int,
    tuple[EpisodeSummary, ...],
    Mapping[str, Decimal],
]:
    """Reconcile exact Decimal ledger cash, episode attribution, capital-time, and diagnostics."""
    calc_cash = initial_cash
    total_fees = ZERO
    total_funding = ZERO
    forced_liquidations = 0
    funding_coupons = 0
    unsampled_stop_crossings = 0
    intrabar_stop_triggers = 0

    peak_nav = initial_cash
    max_dd = ZERO
    margin_hours = ZERO
    notional_hours = ZERO
    daily_nav: dict[str, Decimal] = {}

    last_step_ms = steps[-1].record.time_ms if steps else -1
    ep_order = sorted(
        (eid for eid, meta in submitted_meta.items() if int(meta["origin_ms"]) <= last_step_ms),
        key=lambda eid: int(submitted_meta[eid]["origin_ms"]),
    )
    ep_idx = 0
    cur_ep: str | None = None
    ep_state: dict[str, dict[str, object]] = {
        eid: {
            "filled_qty": ZERO,
            "filled_risk": ZERO,
            "peak_risk": ZERO,
            "cash_flow": ZERO,
            "fees": ZERO,
            "funding": ZERO,
            "exit_status": "UNFILLED_CANCELLED",
            "opened_ms": None,
            "closed_ms": None,
            "rejected": False,
            "unclosed_unsupported": False,
        }
        for eid in ep_order
    }

    prev_ts: int | None = None
    prev_qty = ZERO
    prev_margin = ZERO
    prev_mark = ZERO
    prev_stop: Decimal | None = None

    for step in steps:
        ts = step.record.time_ms
        if prev_ts is not None and ts > prev_ts and prev_qty != ZERO:
            dt_hours = Decimal(ts - prev_ts) / Decimal(HOUR)
            margin_hours += prev_margin * dt_hours
            notional_hours += abs(prev_qty) * prev_mark * dt_hours

        # Activate any already-due episode when flat before postings.
        if (
            cur_ep is None
            and ep_idx < len(ep_order)
            and int(submitted_meta[ep_order[ep_idx]]["origin_ms"]) < ts
        ):
            cur_ep = ep_order[ep_idx]
            ep_idx += 1

        triggered_this_step = any(p.phase == "PROTECTIVE" for p in step.postings)
        if step.record.source.startswith("INTRABAR_STOP") and (
            triggered_this_step or step.state.triggered
        ):
            intrabar_stop_triggers += 1

        # Verify no recovered intrabar stop crossing went unexecuted on a bar close.
        if (
            step.record.source.startswith("BAR:")
            and prev_qty != ZERO
            and prev_stop is not None
            and not triggered_this_step
            and not step.state.triggered
        ):
            pbar = perp_by_close.get(ts)
            if pbar is not None and (
                (prev_qty > ZERO and pbar.low <= prev_stop < pbar.close)
                or (prev_qty < ZERO and pbar.high >= prev_stop > pbar.close)
            ):
                unsampled_stop_crossings += 1

        ep_closed_on_step = False
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED", "TERMINAL"):
                assert p.delta is not None and p.price is not None and p.fee is not None
                cash_delta = -(p.delta * p.price) - p.fee
                calc_cash += cash_delta
                total_fees += p.fee
                if p.phase == "FORCED":
                    forced_liquidations += 1
                if cur_ep is not None:
                    es = ep_state[cur_ep]
                    es["cash_flow"] = Decimal(es["cash_flow"]) + cash_delta
                    es["fees"] = Decimal(es["fees"]) + p.fee
                    if p.phase == "OPEN":
                        stop_px = Decimal(submitted_meta[cur_ep]["stop"])  # type: ignore[arg-type]
                        es["filled_qty"] = Decimal(es["filled_qty"]) + abs(p.delta)
                        es["filled_risk"] = Decimal(es["filled_risk"]) + (
                            abs(p.delta) * abs(p.price - stop_px)
                        )
                        if es["opened_ms"] is None:
                            es["opened_ms"] = ts
                    elif p.quantity == ZERO:
                        es["closed_ms"] = ts
                        if p.phase == "PROTECTIVE":
                            es["exit_status"] = "STOPPED"
                        elif p.phase == "EXIT":
                            es["exit_status"] = "TIME_EXITED"
                        elif p.phase == "TERMINAL":
                            es["exit_status"] = "TERMINAL_CLOSED"
                        elif p.phase == "FORCED":
                            es["exit_status"] = (
                                "INSOLVENT" if step.state.insolvent else "FORCED_LIQUIDATED"
                            )
                        ep_closed_on_step = True
            elif p.phase == "FUNDING":
                assert p.funding is not None
                calc_cash += p.funding
                total_funding += p.funding
                funding_coupons += 1
                if cur_ep is not None and p.funding != ZERO:
                    es = ep_state[cur_ep]
                    es["cash_flow"] = Decimal(es["cash_flow"]) + p.funding
                    es["funding"] = Decimal(es["funding"]) + p.funding

        # Handle finished orders for the currently active episode.
        if cur_ep is not None:
            entry_key = submitted_meta[cur_ep]["entry_key"]
            es = ep_state[cur_ep]
            for fin in step.finished:
                if fin.intent.key == entry_key and Decimal(es["filled_qty"]) == ZERO:
                    if fin.status == "REJECTED":
                        es["exit_status"] = "REJECTED_MARGIN"
                        es["rejected"] = True
                        ep_closed_on_step = True
                    elif fin.status in ("CANCELLED", "EXPIRED"):
                        es["exit_status"] = "UNFILLED_CANCELLED"
                        ep_closed_on_step = True

            if step.state.insolvent:
                es["exit_status"] = "INSOLVENT"
                es["closed_ms"] = ts
                ep_closed_on_step = True

            if not ep_closed_on_step:
                es["peak_risk"] = max(
                    Decimal(es["peak_risk"]),
                    step.state.peak,
                    Decimal(es["filled_risk"]),
                )
                if (
                    ts > int(submitted_meta[cur_ep]["origin_ms"])
                    and step.state.quantity == ZERO
                    and not step.state.orders
                ):
                    ep_closed_on_step = True
            else:
                es["peak_risk"] = max(Decimal(es["peak_risk"]), Decimal(es["filled_risk"]))

            if ep_closed_on_step:
                cur_ep = None

        # Activate a new episode submitted by policy() at the end of this step.
        if (
            cur_ep is None
            and ep_idx < len(ep_order)
            and int(submitted_meta[ep_order[ep_idx]]["origin_ms"]) == ts
            and step.record.source.startswith("BAR:")
        ):
            new_ep = ep_order[ep_idx]
            ep_idx += 1
            entry_key = submitted_meta[new_ep]["entry_key"]
            es = ep_state[new_ep]
            immediately_rejected = any(
                fin.intent.key == entry_key and fin.status == "REJECTED" for fin in step.finished
            )
            if immediately_rejected:
                es["exit_status"] = "REJECTED_MARGIN"
                es["rejected"] = True
            else:
                es["peak_risk"] = max(Decimal(es["peak_risk"]), step.state.peak)
                cur_ep = new_ep

        nav = step.state.nav
        peak_nav = max(peak_nav, nav)
        if peak_nav > ZERO:
            dd = (peak_nav - nav) / peak_nav
            max_dd = max(max_dd, dd)

        day_key = datetime.fromtimestamp(ts / 1000.0, tz=UTC).strftime("%Y-%m-%d")
        daily_nav[day_key] = nav

        prev_ts = ts
        prev_qty = step.state.quantity
        prev_margin = step.state.margin
        prev_mark = step.record.value.mark
        prev_stop = step.state.stop

    # If the replay prefix terminated early due to an unpriceable gap while an episode
    # was still open or had a live order, mark that episode explicitly unsupported.
    if cur_ep is not None and unsupported_reason is not None:
        es = ep_state[cur_ep]
        suffix = unsupported_reason.removeprefix("EXPOSED_").removeprefix("UNSUPPORTED_")
        es["exit_status"] = f"UNSUPPORTED_{suffix}"
        es["unclosed_unsupported"] = True
        es["closed_ms"] = None

    # Preserve flat days cleanly across the preserved replay span.
    if steps:
        first_day_ms = (steps[0].record.time_ms // DAY) * DAY
        last_day_ms = (steps[-1].record.time_ms // DAY) * DAY
        day_ms = first_day_ms
        last_seen = initial_cash
        filled_daily: dict[str, Decimal] = {}
        while day_ms <= last_day_ms:
            dk = datetime.fromtimestamp(day_ms / 1000.0, tz=UTC).strftime("%Y-%m-%d")
            if dk in daily_nav:
                last_seen = daily_nav[dk]
            filled_daily[dk] = last_seen
            day_ms += DAY
        daily_nav = filled_daily

    final_cash = steps[-1].state.cash if steps else initial_cash
    recon_err = calc_cash - final_cash
    if recon_err != ZERO:
        raise ResearchError(f"Decimal cash reconciliation discrepancy: {recon_err}")

    episodes: list[EpisodeSummary] = []
    for eid in ep_order:
        meta = submitted_meta[eid]
        es = ep_state[eid]
        planned = Decimal(meta["planned_risk"])  # type: ignore[arg-type]
        if bool(es["unclosed_unsupported"]):
            pnl: Decimal | None = None
            net_r: Decimal | None = None
        else:
            pnl = Decimal(es["cash_flow"])
            net_r = (pnl / planned) if planned > ZERO else ZERO
        opened_ms = es["opened_ms"]
        closed_ms = es["closed_ms"]
        hold_ms = (
            int(closed_ms) - int(opened_ms)
            if opened_ms is not None and closed_ms is not None
            else 0
        )
        episodes.append(
            EpisodeSummary(
                episode_id=eid,
                origin_ms=int(meta["origin_ms"]),  # type: ignore[arg-type]
                side=int(meta["side"]),  # type: ignore[arg-type]
                spot_regime=str(meta["spot_regime"]),
                reason=str(meta["reason"]),
                requested_qty=Decimal(meta["requested_qty"]),  # type: ignore[arg-type]
                filled_qty=Decimal(es["filled_qty"]),
                planned_risk=planned,
                filled_risk=Decimal(es["filled_risk"]),
                peak_risk=Decimal(es["peak_risk"]),
                net_pnl=pnl,
                net_r=net_r,
                fees=Decimal(es["fees"]),
                funding=Decimal(es["funding"]),
                exit_status=str(es["exit_status"]),
                opened_ms=int(opened_ms) if opened_ms is not None else None,
                closed_ms=int(closed_ms) if closed_ms is not None else None,
                holding_ms=hold_ms,
                suppressed_children=suppressed_by_parent.get(eid, 0),
            )
        )

    return (
        recon_err,
        total_fees,
        total_funding,
        max_dd,
        margin_hours,
        notional_hours,
        unsampled_stop_crossings,
        intrabar_stop_triggers,
        forced_liquidations,
        funding_coupons,
        tuple(episodes),
        MappingProxyType(daily_nav),
    )


@exact
def evaluate_oi_deleveraging(
    source: TapeSource,
    symbol: str,
    path: EvalPath,
    calendar: DevCalendar = DEV_CALENDAR,
    *,
    policy_kind: PolicyKind = "CANDIDATE_DUAL",
    config: PolicyConfig = DEFAULT_POLICY_CONFIG,
) -> EvaluationResult:
    """Committed evaluation entrypoint for ``R22_OI_CONTRACTION_DISLOCATION_V1`` and controls.

    Rebuilds OI availability at ``path.oi_lag_ms``, builds strictly causal 15m
    states, de-duplicates episodes, audits paired mark/perp execution clocks,
    replays through accepted S1 ``lifecycle.replay`` with lazy intrabar stop
    routing and fresh policy memory, and verifies exact Decimal cash reconciliation.
    """
    if symbol not in CORE3_SPECS:
        raise ResearchError(f"Unsupported symbol for S2-D evaluation: {symbol!r}")
    asset = CORE3_SPECS[symbol]
    tape = source.get_tape(symbol, calendar.warmup_start_ms, calendar.end_ms)

    oi_samples = rebuild_oi_samples(
        tape.oi_raw,
        lag_ms=path.oi_lag_ms,
        cutoff_ms=calendar.end_ms,
        enforce_stored_floor=path.enforce_oi_stored_floor,
    )

    # Decision timestamps on the 15m UTC grid within [active_start_ms, terminal_bar_ms].
    first_dec = ((calendar.active_start_ms + DECISION_MS - 1) // DECISION_MS) * DECISION_MS
    last_dec = (calendar.terminal_bar_ms // DECISION_MS) * DECISION_MS
    decision_times = tuple(range(first_dec, last_dec + 1, DECISION_MS))

    states = build_causal_states(
        symbol=symbol,
        perp_bars=tape.perp_bars,
        spot_bars=tape.spot_bars,
        mark_bars=tape.mark_bars,
        oi_samples=oi_samples,
        oi_lag_ms=path.oi_lag_ms,
        decision_times_ms=decision_times,
        config=config,
    )
    signals = detect_policy_signals(states, policy_kind=policy_kind, config=config)
    signals_by_ms = {s.decision_ms: s for s in signals}

    suppressed_by_parent: dict[str, int] = {}
    for s in signals:
        if s.disposition == "SUPPRESSED_COOLDOWN" and s.parent_episode_id is not None:
            suppressed_by_parent[s.parent_episode_id] = (
                suppressed_by_parent.get(s.parent_episode_id, 0) + 1
            )

    audit = _audit_execution_clock(
        tape,
        start_ms=calendar.active_start_ms,
        terminal_ms=calendar.terminal_bar_ms,
    )

    # Fail closed cleanly if no valid paired bar exists at all inside the active window.
    valid_closes = [c for c in audit.expected_closes if c not in audit.execution_gaps]
    if not valid_closes:
        term_kind = audit.execution_gaps.get(calendar.terminal_bar_ms, "MISSING_MARK_AND_PERP")
        return EvaluationResult(
            mechanism_id=MECHANISM_ID,
            symbol=symbol,
            policy_kind=policy_kind,
            path=path,
            initial_cash=path.initial_cash,
            final_cash=path.initial_cash,
            final_nav=path.initial_cash,
            total_return=None,
            total_fees=ZERO,
            total_funding=ZERO,
            max_drawdown=ZERO,
            insolvent=False,
            reconciliation_error=ZERO,
            decision_slots=len(states),
            ready_slots=sum(1 for st in states if st.is_ready),
            distinct_episodes=sum(1 for s in signals if s.disposition == "EMIT"),
            submitted_episodes=0,
            filled_episodes=0,
            partial_episodes=0,
            unfilled_cancelled_episodes=0,
            rejected_episodes=0,
            displaced_occupied_count=0,
            suppressed_cooldown_count=sum(
                1 for s in signals if s.disposition == "SUPPRESSED_COOLDOWN"
            ),
            declined_count=0,
            declined_reasons=MappingProxyType({}),
            net_r_per_origin=None,
            net_r_per_filled=None,
            capital_time_margin_hours=ZERO,
            capital_time_notional_hours=ZERO,
            unsampled_stop_crossings=0,
            intrabar_stop_triggers=0,
            forced_liquidations=0,
            funding_coupons_seen=0,
            missing_mark_bars=audit.missing_mark_bars,
            missing_perp_bars=audit.missing_perp_bars,
            flat_gap_bars=0,
            exposed_gap_bars=0,
            path_supported=False,
            excluded_from_primary=True,
            unsupported_reason=f"TERMINAL_{term_kind}",
            unsupported_gap_ms=calendar.terminal_bar_ms,
            states=states,
            signals=signals,
            episodes=(),
            daily_nav=MappingProxyType({}),
            steps=(),
        )

    terms = Terms(
        tick=asset.raw_tick,
        lot=asset.lot,
        initial=asset.initial_margin,
        maintenance=asset.maintenance_margin,
        activation_ms=path.activation_ms,
        cancel_ms=path.cancel_ms,
    )
    tracker = _ActiveEpisodeTracker(
        asset=asset,
        execution=path.execution,
        config=config,
        signals_by_ms=signals_by_ms,
        last_origin_ms=calendar.last_origin_ms,
    )
    record_stream = _CausalRecordStream(
        tape=tape,
        audit=audit,
        asset=asset,
        path=path,
        tracker=tracker,
        terminal_ms=calendar.terminal_bar_ms,
    )
    funding_times = tuple(fe.time_ms for fe in audit.funding_events)

    raw_steps = replay(
        record_stream,
        tracker,
        cash=path.initial_cash,
        terms=terms,
        execution=path.execution,
        funding_times=funding_times,
        scenario=path.funding_ordering,
    )

    (
        steps,
        path_supported,
        unsupported_reason,
        unsupported_gap_ms,
        flat_gap_bars,
        exposed_gap_bars,
    ) = _apply_execution_gap_invalidation(
        steps=raw_steps,
        audit=audit,
        terminal_ms=calendar.terminal_bar_ms,
        intrabar_unsupported_reason=record_stream.unsupported_intrabar_reason,
        intrabar_unsupported_ms=record_stream.unsupported_intrabar_ms,
    )

    perp_by_close = {b.close_ms: b for b in tape.perp_bars}
    (
        recon_err,
        total_fees,
        total_funding,
        max_dd,
        margin_hours,
        notional_hours,
        unsampled_crossings,
        intrabar_stop_triggers,
        forced_liqs,
        funding_coupons,
        episodes,
        daily_nav,
    ) = _reconcile_postings_and_episodes(
        steps=steps,
        initial_cash=path.initial_cash,
        submitted_meta=tracker.submitted_meta,
        suppressed_by_parent=suppressed_by_parent,
        perp_by_close=perp_by_close,
        unsupported_reason=unsupported_reason,
    )

    if steps:
        final_cash = steps[-1].state.cash
        final_nav = steps[-1].state.nav
        insolvent = steps[-1].state.insolvent
    else:
        final_cash = path.initial_cash
        final_nav = path.initial_cash
        insolvent = False

    total_return = (final_nav - path.initial_cash) / path.initial_cash if path_supported else None
    emitted_count = sum(1 for s in signals if s.disposition == "EMIT")
    suppressed_count = sum(1 for s in signals if s.disposition == "SUPPRESSED_COOLDOWN")
    filled_eps = [e for e in episodes if e.filled_qty > ZERO]
    partial_eps = [e for e in filled_eps if e.filled_qty < e.requested_qty]
    unfilled_eps = [e for e in episodes if e.exit_status == "UNFILLED_CANCELLED"]
    rejected_eps = [e for e in episodes if e.exit_status == "REJECTED_MARGIN"]

    if path_supported:
        total_r = sum((e.net_r for e in episodes if e.net_r is not None), ZERO)
        net_r_origin: Decimal | None = (total_r / Decimal(len(episodes))) if episodes else ZERO
        net_r_filled: Decimal | None = (
            sum((e.net_r for e in filled_eps if e.net_r is not None), ZERO)
            / Decimal(len(filled_eps))
            if filled_eps
            else ZERO
        )
    else:
        net_r_origin = None
        net_r_filled = None

    return EvaluationResult(
        mechanism_id=MECHANISM_ID,
        symbol=symbol,
        policy_kind=policy_kind,
        path=path,
        initial_cash=path.initial_cash,
        final_cash=final_cash,
        final_nav=final_nav,
        total_return=total_return,
        total_fees=total_fees,
        total_funding=total_funding,
        max_drawdown=max_dd,
        insolvent=insolvent,
        reconciliation_error=recon_err,
        decision_slots=len(states),
        ready_slots=sum(1 for st in states if st.is_ready),
        distinct_episodes=emitted_count,
        submitted_episodes=len(episodes),
        filled_episodes=len(filled_eps),
        partial_episodes=len(partial_eps),
        unfilled_cancelled_episodes=len(unfilled_eps),
        rejected_episodes=len(rejected_eps),
        displaced_occupied_count=len(tracker.displaced_occupied),
        suppressed_cooldown_count=suppressed_count,
        declined_count=sum(tracker.declined_reasons.values()),
        declined_reasons=MappingProxyType(dict(tracker.declined_reasons)),
        net_r_per_origin=net_r_origin,
        net_r_per_filled=net_r_filled,
        capital_time_margin_hours=margin_hours,
        capital_time_notional_hours=notional_hours,
        unsampled_stop_crossings=unsampled_crossings,
        intrabar_stop_triggers=intrabar_stop_triggers,
        forced_liquidations=forced_liqs,
        funding_coupons_seen=funding_coupons,
        missing_mark_bars=audit.missing_mark_bars,
        missing_perp_bars=audit.missing_perp_bars,
        flat_gap_bars=flat_gap_bars,
        exposed_gap_bars=exposed_gap_bars,
        path_supported=path_supported,
        excluded_from_primary=not path_supported,
        unsupported_reason=unsupported_reason,
        unsupported_gap_ms=unsupported_gap_ms,
        states=states,
        signals=signals,
        episodes=episodes,
        daily_nav=daily_nav,
        steps=steps,
    )


def run_paired_comparison(
    source: TapeSource,
    symbol: str,
    path: EvalPath,
    calendar: DevCalendar = DEV_CALENDAR,
    *,
    config: PolicyConfig = DEFAULT_POLICY_CONFIG,
) -> PairedComparisonResult:
    """Run candidate and all mandatory same-information controls independently on one path."""
    return PairedComparisonResult(
        symbol=symbol,
        path=path,
        candidate=evaluate_oi_deleveraging(
            source, symbol, path, calendar, policy_kind="CANDIDATE_DUAL", config=config
        ),
        price_displacement_only=evaluate_oi_deleveraging(
            source,
            symbol,
            path,
            calendar,
            policy_kind="CONTROL_PRICE_DISPLACEMENT_ONLY",
            config=config,
        ),
        oi_shock_revert=evaluate_oi_deleveraging(
            source, symbol, path, calendar, policy_kind="CONTROL_OI_SHOCK_REVERT", config=config
        ),
        oi_shock_continue=evaluate_oi_deleveraging(
            source, symbol, path, calendar, policy_kind="CONTROL_OI_SHOCK_CONTINUE", config=config
        ),
        cash=evaluate_oi_deleveraging(
            source, symbol, path, calendar, policy_kind="CONTROL_CASH", config=config
        ),
    )
