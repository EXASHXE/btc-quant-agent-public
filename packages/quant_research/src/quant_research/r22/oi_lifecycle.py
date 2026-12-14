"""Candidate-specific S1 lifecycle bridge & synthetic full-lifecycle evaluator for R22 S2-D.

Reuses accepted S1 ``quant_research.r22.lifecycle`` directly (no dependency on
unmerged S2-A branches). Ships synthetic ``InMemoryTapeSource`` fixtures only;
no real DEV outcome reader or empirical execution license ships in this offline
engineering package.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import MappingProxyType
from typing import Literal, Protocol

from .._common import DAY, HOUR, ZERO, ResearchError, decimal, exact, timestamp
from .lifecycle import Cancel, Execution, Intent, Observation, Record, Scenario, Step, Terms, replay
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
    net_pnl: Decimal
    net_r: Decimal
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
    total_return: Decimal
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
    net_r_per_origin: Decimal
    net_r_per_filled: Decimal
    capital_time_margin_hours: Decimal
    capital_time_notional_hours: Decimal
    unsampled_stop_crossings: int
    forced_liquidations: int
    funding_coupons_seen: int
    missing_mark_bars: int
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


def build_lifecycle_records(
    tape: SyntheticMarketTape,
    *,
    asset: AssetSpec,
    path: EvalPath,
    start_ms: int,
    terminal_ms: int,
) -> tuple[tuple[Record, ...], tuple[int, ...], int]:
    """Convert a synthetic 5m tape into strictly ordered S1 ``lifecycle.Record`` stream.

    Preserves:
      - Exact raw price grid (no historical rounding)
      - Off-grid millisecond funding timestamps (no snapping)
      - Explicit ``UNKNOWN`` sequence on exact trade/funding collisions
      - Intrabar adverse mark extremes (``mark_low`` / ``mark_high``) as mark-only checkpoints
      - Explicit terminal close record at ``terminal_ms``
    """
    perp_by_close = {b.close_ms: b for b in tape.perp_bars if start_ms <= b.close_ms <= terminal_ms}
    mark_by_close = {b.close_ms: b for b in tape.mark_bars if start_ms <= b.close_ms <= terminal_ms}
    all_mark_sorted = sorted(tape.mark_bars, key=lambda b: b.close_ms)

    def _latest_closed_mark(ts_ms: int) -> Decimal | None:
        latest: Decimal | None = None
        for mb in all_mark_sorted:
            if mb.close_ms <= ts_ms:
                latest = mb.close
            else:
                break
        return latest

    if terminal_ms not in perp_by_close or terminal_ms not in mark_by_close:
        raise ResearchError(
            f"Terminal bar at {terminal_ms} requires both perp and mark observations"
        )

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

    # Collect raw candidate events keyed by timestamp; maintain strict monotonicity.
    # Event tuple: (ts_ms, source_id, mark, trade, capacity, rate, sequence, terminal)
    events: dict[
        int, tuple[str, Decimal, Decimal | None, Decimal, Decimal | None, str | None, bool]
    ] = {}
    missing_mark_bars = 0

    for close_ms in sorted(perp_by_close):
        pbar = perp_by_close[close_ms]
        mbar = mark_by_close.get(close_ms)
        if mbar is None:
            missing_mark_bars += 1
            continue
        is_term = close_ms == terminal_ms
        cap = _bar_capacity(pbar, asset=asset, path=path, capacity_override=tape.capacity_override)
        fe = funding_by_ms.get(close_ms)
        rate = fe.rate if fe is not None else None
        seq = "UNKNOWN" if fe is not None else None
        events[close_ms] = (
            f"BAR:{close_ms}",
            mbar.close,
            pbar.close,
            cap,
            rate,
            seq,
            is_term,
        )

        # Intrabar adverse mark extremes strictly inside (open_ms, close_ms) so
        # maintenance margin is tested even if bar close recovered.
        if path.include_intrabar_mark_stress and close_ms > start_ms:
            extremes: list[tuple[str, Decimal]] = []
            if path.intrabar_mark_order == "LOW_FIRST":
                if mbar.low < mbar.close:
                    extremes.append(("LOW", mbar.low))
                if mbar.high > mbar.close:
                    extremes.append(("HIGH", mbar.high))
            else:
                if mbar.high > mbar.close:
                    extremes.append(("HIGH", mbar.high))
                if mbar.low < mbar.close:
                    extremes.append(("LOW", mbar.low))

            offset = 1
            for tag, extreme_mark in extremes:
                ts_ext = pbar.open_ms + offset
                while ts_ext in funding_by_ms or ts_ext in extra_by_ms or ts_ext in events:
                    offset += 1
                    ts_ext = pbar.open_ms + offset
                if ts_ext < close_ms:
                    events[ts_ext] = (
                        f"MARK_EXTREME:{close_ms}:{tag}",
                        extreme_mark,
                        None,
                        ZERO,
                        None,
                        None,
                        False,
                    )
                    offset += 1

    # Add extra synthetic sub-bar trade prints (e.g. for cancel-race testing).
    for ts_ms, ep in extra_by_ms.items():
        fe = funding_by_ms.get(ts_ms)
        rate = fe.rate if fe is not None else None
        seq = "UNKNOWN" if fe is not None else None
        events[ts_ms] = (
            f"EXTRA:{ts_ms}",
            ep.mark,
            ep.trade,
            ep.capacity,
            rate,
            seq,
            False,
        )

    # Add off-grid / non-colliding funding settlements without snapping timestamps.
    for ts_ms, fe in funding_by_ms.items():
        if ts_ms in events:
            continue
        mark_px = _latest_closed_mark(ts_ms)
        if mark_px is None:
            raise ResearchError(
                f"Funding settlement at {ts_ms} has no preceding closed mark price (unpriceable)"
            )
        events[ts_ms] = (
            f"FUNDING:{ts_ms}",
            mark_px,
            None,
            ZERO,
            fe.rate,
            None,
            False,
        )

    ordered_ts = sorted(events)
    records: list[Record] = []
    funding_times: list[int] = []
    for ts_ms in ordered_ts:
        src_id, mark_px, trade_px, cap, rate, seq, is_term = events[ts_ms]
        if rate is not None:
            funding_times.append(ts_ms)
        records.append(
            Record(
                instrument=tape.symbol,
                source=src_id,
                time_ms=ts_ms,
                available_ms=ts_ms,
                value=Observation(
                    mark=mark_px,
                    trade=trade_px,
                    capacity=cap,
                    rate=rate,
                    sequence=seq,  # type: ignore[arg-type]
                ),
                provenance=tape.provenance,
                quality=tape.quality,
                terminal=is_term,
            )
        )

    return tuple(records), tuple(funding_times), missing_mark_bars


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

        self.displaced_occupied: list[PolicySignal] = []
        self.declined_reasons: dict[str, int] = {}
        self.submitted_meta: dict[str, dict[str, object]] = {}

    def _decline(self, reason: str) -> None:
        self.declined_reasons[reason] = self.declined_reasons.get(reason, 0) + 1

    def __call__(self, row: Record, state) -> list[Intent | Cancel]:
        # Policy acts only on 5m bar closes, never on intrabar mark extremes or off-grid funding.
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


@exact
def _reconcile_postings_and_episodes(
    *,
    steps: Sequence[Step],
    initial_cash: Decimal,
    submitted_meta: Mapping[str, Mapping[str, object]],
    suppressed_by_parent: Mapping[str, int],
    perp_by_close: Mapping[int, Bar5m],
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

    peak_nav = initial_cash
    max_dd = ZERO
    margin_hours = ZERO
    notional_hours = ZERO
    daily_nav: dict[str, Decimal] = {}

    ep_order = sorted(submitted_meta.keys(), key=lambda eid: int(submitted_meta[eid]["origin_ms"]))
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
        # Check unsampled intrabar stop crossing on exposed 5m bar closes.
        if (
            step.record.source.startswith("BAR:")
            and prev_qty != ZERO
            and prev_stop is not None
            and not triggered_this_step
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

    # Preserve flat days cleanly across the replay span.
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
    states, de-duplicates episodes, replays through accepted S1 ``lifecycle.replay``
    with fresh policy memory, and verifies exact Decimal cash reconciliation.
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

    records, funding_times, missing_mark_bars = build_lifecycle_records(
        tape,
        asset=asset,
        path=path,
        start_ms=calendar.active_start_ms,
        terminal_ms=calendar.terminal_bar_ms,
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
    steps = replay(
        records,
        tracker,
        cash=path.initial_cash,
        terms=terms,
        execution=path.execution,
        funding_times=funding_times,
        scenario=path.funding_ordering,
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
    )

    final_state = steps[-1].state
    total_return = (final_state.nav - path.initial_cash) / path.initial_cash
    emitted_count = sum(1 for s in signals if s.disposition == "EMIT")
    suppressed_count = sum(1 for s in signals if s.disposition == "SUPPRESSED_COOLDOWN")
    filled_eps = [e for e in episodes if e.filled_qty > ZERO]
    partial_eps = [e for e in filled_eps if e.filled_qty < e.requested_qty]
    unfilled_eps = [e for e in episodes if e.exit_status == "UNFILLED_CANCELLED"]
    rejected_eps = [e for e in episodes if e.exit_status == "REJECTED_MARGIN"]

    total_r = sum((e.net_r for e in episodes), ZERO)
    net_r_origin = (total_r / Decimal(len(episodes))) if episodes else ZERO
    net_r_filled = (
        sum((e.net_r for e in filled_eps), ZERO) / Decimal(len(filled_eps)) if filled_eps else ZERO
    )

    return EvaluationResult(
        mechanism_id=MECHANISM_ID,
        symbol=symbol,
        policy_kind=policy_kind,
        path=path,
        initial_cash=path.initial_cash,
        final_cash=final_state.cash,
        final_nav=final_state.nav,
        total_return=total_return,
        total_fees=total_fees,
        total_funding=total_funding,
        max_drawdown=max_dd,
        insolvent=final_state.insolvent,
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
        forced_liquidations=forced_liqs,
        funding_coupons_seen=funding_coupons,
        missing_mark_bars=missing_mark_bars,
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
