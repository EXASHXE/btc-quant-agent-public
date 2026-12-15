"""Exact lifecycle-equivalent shared-48H path pricer and single-slot L3 account runner.

Core guarantees:
  - Builds/uses ``replay_adapter.BarReplayBundle`` and ``s2_h12_perf.TapeIndex`` across
    ETHUSDT, BTCUSDT, and SOLUSDT independently with effective-dated order filters.
  - ``price_single_horizon_via_lifecycle`` executes direct ``lifecycle.replay`` as ground truth.
  - ``price_shared_48h_paths`` computes all 4 horizons (4H / 12H / 24H / 48H) per
    ``(decision_ms, side)`` in a single shared-48H pass with quiet-bar exact Decimal skips
    and exact checkpoint exit tails — verified to bit-for-bit Decimal parity against
    ``price_single_horizon_via_lifecycle``.
  - ``run_single_slot_account`` runs chronological single-slot accounts directly through
    ``lifecycle.replay`` (skip & record displaced signals while occupied), reconciling
    exact Decimal postings and reporting full L3 economics.
  - Persists outcome caches separately from feature caches.
"""

from __future__ import annotations

import gc
import gzip
import json
import multiprocessing
import os
from bisect import bisect_left
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from .._common import DAY, ZERO, D, ResearchError, exact
from ..records import LookaheadError
from . import lifecycle as life
from . import market, s2_report
from . import s2_h12_perf as perf
from .replay_adapter import (
    BarObservationContext,
    BarReplayBundle,
    apply_effective_order_filter,
    build_bar_replay_bundle,
    plan_target_transition,
)
from .s2_mech_contracts import (
    DATA03_INVENTORY_SHA256,
    DATA03_MANIFEST_PATH,
    DEV_CUTOFF_MS,
    DEV_START_MS,
    EVAL_START_MS,
    HORIZON_BARS_5M,
    HORIZONS_HOURS,
    MAX_HORIZON_HOURS,
    MECH_CONTRACT_VERSION,
    MS_5M,
    MechClockRow,
    MechOutcome,
    MechPath,
)

_SINGLE_THREAD_ENV = (
    ("OPENBLAS_NUM_THREADS", "1"),
    ("OMP_NUM_THREADS", "1"),
    ("MKL_NUM_THREADS", "1"),
    ("NUMEXPR_NUM_THREADS", "1"),
    ("VECLIB_MAXIMUM_THREADS", "1"),
    ("ARROW_NUM_THREADS", "1"),
)
_ONE = D("1")


def _worker_init_single_thread() -> None:
    for key, val in _SINGLE_THREAD_ENV:
        os.environ[key] = val


# ---------------------------------------------------------------------------
# DATA-03 BarReplayBundle Builder (ETHUSDT / BTCUSDT / SOLUSDT independently)
# ---------------------------------------------------------------------------


def build_data03_replay_bundle(
    path: MechPath,
    *,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    start_ms: int = DEV_START_MS,
    eval_start_ms: int = EVAL_START_MS,
    end_ms: int = DEV_CUTOFF_MS,
) -> BarReplayBundle:
    """Project DATA-03 5m perp/mark/spot + funding streams into one ``BarReplayBundle``."""
    perp_stream = market.project_data03_stream(
        manifest_path,
        symbol=path.asset,
        dataset="klines",
        frame="5m",
        market_type="perp",
        start_ms=start_ms,
        end_ms=end_ms,
        columns=("open", "high", "low", "close", "volume", "quote_volume"),
        active_start_ms=eval_start_ms,
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=DEV_CUTOFF_MS,
    )
    mark_stream = market.project_data03_stream(
        manifest_path,
        symbol=path.asset,
        dataset="mark_klines",
        frame="5m",
        market_type="perp",
        start_ms=start_ms,
        end_ms=end_ms,
        columns=("open", "high", "low", "close"),
        active_start_ms=eval_start_ms,
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=DEV_CUTOFF_MS,
    )
    spot_stream = market.project_data03_stream(
        manifest_path,
        symbol=path.asset,
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=start_ms,
        end_ms=end_ms,
        columns=("open", "high", "low", "close", "volume", "quote_volume"),
        active_start_ms=eval_start_ms,
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=DEV_CUTOFF_MS,
    )
    funding_stream = market.project_data03_stream(
        manifest_path,
        symbol=path.asset,
        dataset="funding",
        frame="settlement",
        market_type="perp",
        start_ms=start_ms,
        end_ms=end_ms,
        columns=("funding_rate", "interval_hours"),
        expected_manifest_sha256=expected_manifest_sha256,
        cutoff_ms=DEV_CUTOFF_MS,
    )
    return build_bar_replay_bundle(
        perp_stream=perp_stream,
        mark_stream=mark_stream,
        spot_stream=spot_stream,
        funding_stream=funding_stream,
        eval_start_ms=eval_start_ms,
        eval_end_ms=end_ms,
        terms=path.terms,
        term_basis="PROXY_ASSUMPTION",
        bar_execution_mode=path.config.mode,
        capacity_budget_mode="SHARED_CONSERVATIVE_BAR_BUDGET",
        intrabar_probe_order=path.probes,
        open_exec_offset_ms=path.terms.activation_ms,
        observation_lag_ms=path.config.lag_ms,
    )


def _validate_bundle_for_mech(bundle: BarReplayBundle, path: MechPath) -> None:
    if (
        bundle.instrument != path.asset
        or bundle.frame_ms != MS_5M
        or bundle.intrabar_probe_order != path.probes
        or bundle.bar_execution_mode != path.config.mode
        or bundle.observation_lag_ms != path.config.lag_ms
        or bundle.capacity_budget_mode != "SHARED_CONSERVATIVE_BAR_BUDGET"
    ):
        raise ResearchError(f"Mixed execution path for {path.asset}")


# ---------------------------------------------------------------------------
# Common Order Sizing (exact parity with s2_h12_replay._order)
# ---------------------------------------------------------------------------


@exact
def _mech_order(
    b: BarObservationContext,
    side: int,
    raw_stop: Decimal,
    path: MechPath,
    nav: Decimal,
    execution: life.Execution,
) -> tuple[Decimal, Decimal]:
    def filtered(qty: Decimal) -> tuple[Decimal, Decimal]:
        return apply_effective_order_filter(
            instrument=b.instrument,
            ts_ms=b.available_ms,
            raw_stop=raw_stop,
            raw_qty=qty,
            ref_price=b.perp_close,
            side=side,
            base_terms=path.terms,
            schedule=path.filters,
        )

    stop, _ = filtered(path.terms.lot)
    quote, _ = execution.quote(b.perp_close, side)
    if (b.mark_close - stop) * side <= 0 or quote == stop:
        return stop, ZERO
    return filtered(
        min(
            nav * path.config.risk_fraction / abs(quote - stop),
            nav * path.config.max_leverage / b.mark_close,
        )
    )


# ---------------------------------------------------------------------------
# Reference Single-Horizon Lifecycle Replayer (100% direct lifecycle.replay)
# ---------------------------------------------------------------------------


@dataclass
class _MechWorking:
    asset: str
    decision_ms: int
    side: int
    raw_stop: Decimal
    horizon_hours: int
    duration_bars: int
    ep_id: str
    cash: Decimal
    budget: Decimal
    execution: life.Execution
    activation: int | None = None
    qty: Decimal = ZERO
    ref: Decimal | None = None
    stop: Decimal | None = None
    cancel: int | None = None
    first: int | None = None
    held: int = 0
    reason: str = ""
    filled: Decimal = ZERO
    fees: Decimal = ZERO
    impact: Decimal = ZERO
    funding: Decimal = ZERO
    capital: Decimal = ZERO
    adverse: Decimal = ZERO
    gross: Decimal = ZERO
    planned_risk: Decimal = ZERO
    filled_risk: Decimal = ZERO
    peak: Decimal = ZERO

    def act(self, b: BarObservationContext, account: life.State, path: MechPath):
        now = b.available_ms
        if self.activation is None:
            self.stop, self.qty = _mech_order(
                b, self.side, self.raw_stop, path, account.nav, self.execution
            )
            if not self.qty:
                self.reason = "FILTER"
                return ()
            self.ref = b.perp_close
            self.activation = now + path.terms.activation_ms
            return plan_target_transition(
                account,
                desired_coins=self.qty * self.side,
                desired_stop=self.stop,
                key_prefix=self.ep_id,
            )

        if account.quantity:
            if self.first is not None and self.first < b.close_ms:
                self.held += 1
            if not self.reason and self.held >= self.duration_bars:
                self.reason = "TIME"

        entry = None
        for o in account.orders:
            if o.intent.stop is not None:
                entry = o
                break
        if entry is not None:
            invalid = (
                b.perp_low <= self.raw_stop if self.side > 0 else b.perp_high >= self.raw_stop
            )
            if entry.cancel_ms is None and (
                invalid
                or self.reason
                or account.quantity
                or now >= self.activation + path.config.ttl_bars * MS_5M
            ):
                self.cancel = now
                return (life.Cancel(entry.intent.key),)
            return ()

        if self.reason and account.quantity:
            return plan_target_transition(
                account, desired_coins=ZERO, desired_stop=None, key_prefix=self.ep_id
            )
        return ()

    def book(self, step: life.Step, previous: life.State) -> None:
        prev_qty = previous.quantity
        cash = self.cash
        adverse = self.adverse
        first = self.first
        for p in step.postings:
            if p.funding:
                self.funding += p.funding
            if p.delta:
                self.gross -= p.delta * p.reference
                self.impact += p.delta * (p.price - p.reference)
                self.fees += p.fee
                if p.phase == "OPEN":
                    self.filled += abs(p.delta)
                    if first is None:
                        first = p.time_ms
                        self.first = first
                elif p.phase != "EXIT":
                    self.reason = p.phase
            if first is not None or prev_qty:
                diff = cash - p.nav
                adverse = max(adverse, diff)
        self.adverse = adverse
        if step.finished:
            for o in step.finished:
                if o.intent.stop is not None and not self.filled:
                    self.reason = o.status
        state = step.state
        if self.activation is not None and self.reason != "REJECTED":
            self.planned_risk = state.planned
            self.filled_risk = state.filled
            self.peak = state.peak
        if state.stop is None and state.quantity:
            raise ResearchError("Unprotected residual")

    def outcome(self, path: MechPath, scenario: str, now: int, cash: Decimal) -> MechOutcome:
        net = cash - self.cash
        if net != self.gross - self.fees - self.impact + self.funding:
            raise ResearchError("Unreconciled mechanism episode cash")
        status = (
            "NONFILL"
            if not self.filled
            else "PARTIAL"
            if self.filled < self.qty
            else "FILLED"
        )
        return MechOutcome(
            asset=self.asset,
            decision_ms=self.decision_ms,
            side=self.side,
            horizon_hours=self.horizon_hours,
            cost_name=path.cost.name,
            scenario_id=scenario,
            status=status,
            feasible=self.reason not in ("FILTER", "REJECTED"),
            activation_ms=self.activation,
            maturity_ms=now,
            exit_reason=self.reason,
            budget=self.budget,
            planned_qty=self.qty,
            filled_qty=self.filled,
            planned_risk=self.planned_risk,
            filled_risk=self.filled_risk,
            peak_risk=self.peak,
            gross_usdt=self.gross,
            fees=self.fees,
            impact=self.impact,
            funding=self.funding,
            net_usdt=net,
            net_r=net / self.planned_risk if self.planned_risk else ZERO,
            capital_time=self.capital,
            adverse_excursion=self.adverse,
            holding_ms=now - self.first if self.first is not None else 0,
            first_fill_ms=self.first,
            entry_ref=self.ref,
            stop=self.stop,
            cancel_requested_ms=self.cancel,
            unsupported_reason=None,
        )


class _SingleDone(Exception):
    """Exact early exit once the single episode settles on a pre-validated window."""


@exact
def price_single_horizon_via_lifecycle(
    index: perf.TapeIndex,
    decision_ms: int,
    side: int,
    raw_stop: Decimal | None,
    horizon_hours: int,
    path: MechPath,
) -> MechOutcome:
    """Direct single-plan ``lifecycle.replay`` reference pricer (ground truth)."""
    _validate_bundle_for_mech(index.bundle, path)
    if side not in (-1, 1):
        raise ResearchError(f"Expected side in (-1, 1), got {side}")
    if horizon_hours not in HORIZON_BARS_5M:
        raise ResearchError(f"Unsupported horizon_hours: {horizon_hours}")
    scenario = path.scenario_id
    budget = path.config.initial_cash * path.config.risk_fraction
    if raw_stop is None or raw_stop <= ZERO:
        return MechOutcome(
            asset=path.asset,
            decision_ms=decision_ms,
            side=side,
            horizon_hours=horizon_hours,
            cost_name=path.cost.name,
            scenario_id=scenario,
            status="NONFILL",
            feasible=False,
            activation_ms=None,
            maturity_ms=decision_ms,
            exit_reason="NO_STOP",
            budget=budget,
        )

    execution = path.execution
    bound = path.bound_ms(decision_ms, horizon_hours)
    rec_lo, rec_hi, f_lo, f_hi = index.window_bounds(decision_ms, bound)
    allow_early = index.can_early_exit_window(path.terms, rec_lo, rec_hi, f_lo, f_hi)

    records = index.records
    bar_index_by_pos = index.bar_index_by_pos
    bar_budget_by_pos = index.bar_budget_by_pos
    context_by_pos = index.context_by_pos
    last_pos = rec_hi - 1
    ep_id = f"{path.asset}:{decision_ms}:{side}:{horizon_hours}H"
    dur_bars = HORIZON_BARS_5M[horizon_hours]

    waiting = True
    current: _MechWorking | None = None
    closing: tuple[_MechWorking, life.State] | None = None
    previous: life.State | None = None
    last_bar = -1
    last_time = -1
    remaining = ZERO
    gap_seen = False
    outcome_box: list[MechOutcome] = []
    cur_pos = rec_lo - 1

    def finish(work: _MechWorking, now: int, cash: Decimal) -> None:
        out = work.outcome(path, scenario, now, cash)
        if (
            gap_seen
            or work.reason == "GAP"
            or index.has_mark_gap_overlap(decision_ms, now)
            or index.has_unpriceable_funding(decision_ms, now)
        ):
            out = out.mark_unsupported("SOURCE_GAP")
        outcome_box.append(out)

    def record_stream():
        nonlocal remaining, last_bar, cur_pos
        for pos in range(rec_lo, rec_hi):
            cur_pos = pos
            row = records[pos]
            if pos == last_pos and not row.terminal:
                row = replace(row, terminal=True, allow_decision=False)
            idx_b = bar_index_by_pos[pos]
            if idx_b != last_bar:
                last_bar = idx_b
                remaining = bar_budget_by_pos[pos]
            if row.value.capacity > remaining:
                row = replace(row, value=replace(row.value, capacity=remaining))
            yield row

    def policy(row: life.Record, state: life.State):
        nonlocal current, closing, waiting, gap_seen
        b = context_by_pos[cur_pos]
        if b is None:
            b = index.bundle.context_by_source[row.source]
        now = row.available_ms
        actions = ()
        if current is not None and b.gap_before:
            gap_seen = True
        if current is not None:
            if current.activation is not None and not state.quantity and not state.orders:
                closing, current = (current, state), None
            else:
                actions = current.act(b, state, path)
                if current.activation is None and current.reason:
                    finish(current, now, state.cash)
                    current = None
        if waiting and now == decision_ms:
            waiting = False
            if current is None and not state.orders and not state.quantity:
                current = _MechWorking(
                    asset=path.asset,
                    decision_ms=decision_ms,
                    side=side,
                    raw_stop=raw_stop,
                    horizon_hours=horizon_hours,
                    duration_bars=dur_bars,
                    ep_id=ep_id,
                    cash=state.cash,
                    budget=state.nav * path.config.risk_fraction,
                    execution=execution,
                )
                actions = current.act(b, state, path)
                if current.activation is None and current.reason:
                    finish(current, now, state.cash)
                    current = None
        return actions

    def reduce(step: life.Step) -> None:
        nonlocal previous, last_time, remaining, current, closing, waiting
        row, state = step.record, step.state
        now = row.available_ms
        postings = step.postings
        if len(postings) > 1 or (postings and postings[0].phase != "MARK"):
            for p in postings:
                if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED"):
                    remaining = max(ZERO, remaining - abs(p.delta))
        if row.allow_decision and waiting and now == decision_ms:
            waiting = False
        old = closing[0] if closing is not None else current
        if old is not None and previous is not None:
            elapsed = now - last_time
            if previous.orders:
                until = min(
                    (o.cancel_ms for o in previous.orders if o.cancel_ms is not None), default=now
                )
                old.capital += previous.margin * elapsed + previous.reserved * (
                    min(now, until) - last_time
                )
            else:
                old.capital += previous.margin * elapsed
        if closing is not None:
            work, snapshot = closing
            prefix = ep_id + ":"
            work.book(
                replace(
                    step,
                    state=snapshot,
                    finished=tuple(o for o in step.finished if o.intent.key.startswith(prefix)),
                ),
                previous,
            )
            finish(work, now, snapshot.cash)
            closing = None
            step = replace(
                step,
                postings=(),
                finished=tuple(o for o in step.finished if not o.intent.key.startswith(prefix)),
            )
        if current is not None:
            work = current
            if work.activation is not None:
                work.book(step, previous or state)
            if (
                row.terminal
                or state.insolvent
                or (work.activation is not None and not state.quantity and not state.orders)
            ):
                unresolved = row.terminal or now > bound
                finish(work, now, state.cash)
                if unresolved:
                    outcome_box[-1] = outcome_box[-1].mark_unsupported("UNRESOLVED_TERMINAL")
                current = None
        previous, last_time = state, now
        if allow_early and outcome_box and current is None and closing is None and not waiting:
            raise _SingleDone

    try:
        endpoints = life.replay(
            record_stream(),
            policy,
            cash=path.config.initial_cash,
            terms=path.terms,
            execution=execution,
            funding_times=index.funding_times[f_lo:f_hi],
            scenario=path.priority,
            on_step=reduce,
        )
    except _SingleDone:
        return outcome_box[0]

    if waiting and not endpoints[-1].state.insolvent:
        raise ResearchError(f"Missing decision {decision_ms} on tape for {path.asset}")
    if not outcome_box:
        # Decision landed on a terminal record (cannot open)
        return MechOutcome(
            asset=path.asset,
            decision_ms=decision_ms,
            side=side,
            horizon_hours=horizon_hours,
            cost_name=path.cost.name,
            scenario_id=scenario,
            status="UNSUPPORTED",
            feasible=None,
            activation_ms=None,
            maturity_ms=None,
            exit_reason="TERMINAL_DECISION",
            budget=budget,
        ).mark_unsupported("UNRESOLVED_TERMINAL")
    return outcome_box[0]


# ---------------------------------------------------------------------------
# Fast Exact Shared-48H Path Pricer (Quiet-Bar Skip + Exact Exit Tails)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TapeBarSummary:
    """Pre-indexed per-bar exact Decimal summaries enabling zero-allocation quiet-bar skips."""

    index: perf.TapeIndex
    n_records: int
    n_bars: int
    # Per-bar arrays indexed by bar_idx (0 .. n_bars-1)
    bar_rec_start: tuple[int, ...]
    bar_rec_end: tuple[int, ...]
    bar_open_ms: tuple[int, ...]
    bar_close_ms: tuple[int, ...]
    bar_has_funding: tuple[bool, ...]
    bar_has_terminal: tuple[bool, ...]
    bar_gap_before: tuple[bool, ...]
    bar_last_is_decision: tuple[bool, ...]
    bar_min_plow: tuple[Decimal | None, ...]
    bar_max_phigh: tuple[Decimal | None, ...]
    bar_min_mark: tuple[Decimal, ...]
    bar_max_mark: tuple[Decimal, ...]
    bar_mark_time: tuple[Decimal, ...]  # sum_{p in bar} mark[p-1] * (avail[p] - avail[p-1])


@exact
def prepare_tape_bar_summary(index: perf.TapeIndex) -> TapeBarSummary:
    """Build exact per-bar summary tables once per ``TapeIndex``."""
    records = index.records
    n_rec = len(records)
    bar_idx_by_pos = index.bar_index_by_pos
    ctx_by_pos = index.context_by_pos
    avail_ms = index.avail_ms

    n_bars = (max(bar_idx_by_pos) + 1) if n_rec else 0
    rec_start = [-1] * n_bars
    rec_end = [-1] * n_bars
    for pos in range(n_rec):
        b_i = bar_idx_by_pos[pos]
        if rec_start[b_i] == -1:
            rec_start[b_i] = pos
        rec_end[b_i] = pos + 1

    bar_open_ms: list[int] = []
    bar_close_ms: list[int] = []
    bar_has_funding: list[bool] = []
    bar_has_terminal: list[bool] = []
    bar_gap_before: list[bool] = []
    bar_last_is_decision: list[bool] = []
    bar_min_plow: list[Decimal | None] = []
    bar_max_phigh: list[Decimal | None] = []
    bar_min_mark: list[Decimal] = []
    bar_max_mark: list[Decimal] = []
    bar_mark_time: list[Decimal] = []

    for b_i in range(n_bars):
        lo = rec_start[b_i]
        hi = rec_end[b_i]
        if lo == -1:
            raise ResearchError(f"Non-contiguous bar index {b_i}")
        # Verify contiguous record block for this bar
        has_fund = False
        has_term = False
        min_pl: Decimal | None = None
        max_ph: Decimal | None = None
        min_mk = records[lo].value.mark
        max_mk = min_mk
        mt_sum = ZERO
        all_nonlast_no_dec = True
        for pos in range(lo, hi):
            r = records[pos]
            v = r.value
            if v.rate is not None:
                has_fund = True
            if r.terminal:
                has_term = True
            if pos < hi - 1 and r.allow_decision:
                all_nonlast_no_dec = False
            mk = v.mark
            min_mk = min(min_mk, mk)
            max_mk = max(max_mk, mk)
            pl = v.protective_low if v.protective_low is not None else v.trade
            if pl is not None and (min_pl is None or pl < min_pl):
                min_pl = pl
            ph = v.protective_high if v.protective_high is not None else v.trade
            if ph is not None and (max_ph is None or ph > max_ph):
                max_ph = ph
            if pos > 0:
                prev_mk = records[pos - 1].value.mark
                dt = avail_ms[pos] - avail_ms[pos - 1]
                if dt:
                    mt_sum += prev_mk * dt

        last_r = records[hi - 1]
        last_ctx = ctx_by_pos[hi - 1]
        bar_open_ms.append(last_ctx.open_ms if last_ctx is not None else -1)
        bar_close_ms.append(last_ctx.close_ms if last_ctx is not None else -1)
        bar_has_funding.append(has_fund)
        bar_has_terminal.append(has_term)
        bar_gap_before.append(bool(last_ctx.gap_before) if last_ctx is not None else True)
        bar_last_is_decision.append(
            all_nonlast_no_dec and last_r.allow_decision and (last_ctx is not None)
        )
        bar_min_plow.append(min_pl)
        bar_max_phigh.append(max_ph)
        bar_min_mark.append(min_mk)
        bar_max_mark.append(max_mk)
        bar_mark_time.append(mt_sum)

    return TapeBarSummary(
        index=index,
        n_records=n_rec,
        n_bars=n_bars,
        bar_rec_start=tuple(rec_start),
        bar_rec_end=tuple(rec_end),
        bar_open_ms=tuple(bar_open_ms),
        bar_close_ms=tuple(bar_close_ms),
        bar_has_funding=tuple(bar_has_funding),
        bar_has_terminal=tuple(bar_has_terminal),
        bar_gap_before=tuple(bar_gap_before),
        bar_last_is_decision=tuple(bar_last_is_decision),
        bar_min_plow=tuple(bar_min_plow),
        bar_max_phigh=tuple(bar_max_phigh),
        bar_min_mark=tuple(bar_min_mark),
        bar_max_mark=tuple(bar_max_mark),
        bar_mark_time=tuple(bar_mark_time),
    )


@dataclass(slots=True)
class _FastScalarOrder:
    key: str
    delta: Decimal  # signed
    side: int
    stop: Decimal | None
    active_ms: int
    filled: Decimal = ZERO
    cancel_ms: int | None = None

    @property
    def remaining(self) -> Decimal:
        return abs(self.delta) - self.filled


@dataclass(slots=True)
class _FastSimState:
    """Exact mirror of ``lifecycle._Account`` + ``_MechWorking`` for one single-episode replay."""

    cash0: Decimal
    cash: Decimal
    quantity: Decimal
    stop: Decimal | None
    triggered: bool
    planned_risk: Decimal
    filled_risk: Decimal
    open_risk: Decimal
    peak_risk: Decimal
    w_planned_risk: Decimal
    w_filled_risk: Decimal
    w_peak_risk: Decimal
    orders: list[_FastScalarOrder]
    # Working trackers
    activation: int | None
    qty: Decimal
    ref: Decimal | None
    planned_stop: Decimal | None
    cancel: int | None
    first: int | None
    held: int
    reason: str
    filled: Decimal
    fees: Decimal
    impact: Decimal
    funding: Decimal
    capital: Decimal
    adverse: Decimal
    gross: Decimal
    gap_seen: bool
    # Previous step memory (for exact capital_time & bar budget tracking)
    prev_mark: Decimal | None
    prev_margin: Decimal
    prev_reserved: Decimal
    prev_cancel_min: int | None
    prev_has_orders: bool
    prev_qty: Decimal
    last_time: int
    last_bar: int
    remaining_cap: Decimal

    def clone_for_exit(self) -> _FastSimState:
        return _FastSimState(
            cash0=self.cash0,
            cash=self.cash,
            quantity=self.quantity,
            stop=self.stop,
            triggered=self.triggered,
            planned_risk=self.planned_risk,
            filled_risk=self.filled_risk,
            open_risk=self.open_risk,
            peak_risk=self.peak_risk,
            w_planned_risk=self.w_planned_risk,
            w_filled_risk=self.w_filled_risk,
            w_peak_risk=self.w_peak_risk,
            orders=[
                _FastScalarOrder(
                    o.key, o.delta, o.side, o.stop, o.active_ms, o.filled, o.cancel_ms
                )
                for o in self.orders
            ],
            activation=self.activation,
            qty=self.qty,
            ref=self.ref,
            planned_stop=self.planned_stop,
            cancel=self.cancel,
            first=self.first,
            held=self.held,
            reason=self.reason,
            filled=self.filled,
            fees=self.fees,
            impact=self.impact,
            funding=self.funding,
            capital=self.capital,
            adverse=self.adverse,
            gross=self.gross,
            gap_seen=self.gap_seen,
            prev_mark=self.prev_mark,
            prev_margin=self.prev_margin,
            prev_reserved=self.prev_reserved,
            prev_cancel_min=self.prev_cancel_min,
            prev_has_orders=self.prev_has_orders,
            prev_qty=self.prev_qty,
            last_time=self.last_time,
            last_bar=self.last_bar,
            remaining_cap=self.remaining_cap,
        )


def _step_scalar_record(
    st: _FastSimState,
    pos: int,
    *,
    last_pos: int,
    records: tuple[life.Record, ...],
    bar_idx_by_pos: tuple[int, ...],
    bar_budget_by_pos: tuple[Decimal, ...],
    ctx_by_pos: tuple[BarObservationContext | None, ...],
    terms: life.Terms,
    execution: life.Execution,
    priority: life.Scenario,
    path: MechPath,
    decision_ms: int,
    side: int,
    raw_stop: Decimal,
    duration_bars: int,
    ep_id: str,
    waiting_flag: list[bool],
) -> tuple[bool, bool, bool]:
    """Execute ONE exact ``lifecycle._Account.advance`` + ``_MechWorking`` step.

    Returns ``(settled, is_terminal_step, hit_target_bar_close)``.
    """
    row = records[pos]
    is_term = True if pos == last_pos else row.terminal
    allow_dec = False if (pos == last_pos and not row.terminal) else row.allow_decision

    # Shared per-bar liquidity budget
    b_idx = bar_idx_by_pos[pos]
    if b_idx != st.last_bar:
        st.last_bar = b_idx
        st.remaining_cap = bar_budget_by_pos[pos]
    v = row.value
    eff_cap = min(v.capacity, st.remaining_cap)

    now_ev = row.time_ms
    now_av = row.available_ms
    start_ms = now_ev if row.start_ms is None else row.start_ms
    mark = v.mark

    # Track prior state for reduce() bookkeeping
    prev_qty = st.prev_qty
    had_prev = st.prev_mark is not None

    # 1) Pre-mark cancellations (effective cancel_ms <= row.time_ms)
    finished_entry_status: str | None = None
    if st.orders:
        kept: list[_FastScalarOrder] = []
        for o in st.orders:
            if o.cancel_ms is not None and o.cancel_ms <= now_ev:
                if o.stop is not None and not st.filled:
                    finished_entry_status = "CANCELLED"
            else:
                kept.append(o)
        st.orders = kept

    # Helper to compute margin, reserved, pending risk, and update peak
    initial = terms.initial
    maint = terms.maintenance

    def _update_snapshot_peak() -> tuple[Decimal, Decimal, Decimal]:
        margin = abs(st.quantity) * mark * initial
        reserved = ZERO
        pending_risk = ZERO
        for o in st.orders:
            if o.stop is not None:
                q_px, q_fee = execution.quote(mark, o.side)
                req = mark * initial + abs(q_px - mark) + q_fee
                rem = o.remaining
                reserved += rem * req
                pending_risk += rem * abs(q_px - o.stop)
        tot_risk = st.open_risk + pending_risk
        st.peak_risk = max(st.peak_risk, tot_risk)
        return margin, reserved, pending_risk

    def _record_adverse() -> None:
        if st.first is not None or prev_qty:
            nav_cur = st.cash + st.quantity * mark
            diff = st.cash0 - nav_cur
            st.adverse = max(st.adverse, diff)

    def _expire_orders(status: str) -> None:
        nonlocal finished_entry_status
        if st.orders:
            for o in st.orders:
                if o.stop is not None and not st.filled:
                    finished_entry_status = status
            st.orders.clear()

    def _fill(phase: str, delta: Decimal, reference: Decimal) -> None:
        fill_side = 1 if delta > 0 else -1
        price, fee_unit = execution.quote(reference, fill_side, phase == "FORCED")
        abs_d = abs(delta)
        fee = fee_unit * abs_d
        if phase == "OPEN":
            risk = abs_d * abs(price - st.stop)  # type: ignore[operator]
            st.filled_risk += risk
            st.open_risk += risk
            st.filled += abs_d
            if st.first is None:
                st.first = now_ev
        else:
            st.open_risk = st.open_risk * abs(st.quantity + delta) / abs(st.quantity)
            if phase != "EXIT":
                st.reason = phase
        st.cash -= delta * price + fee
        st.quantity += delta
        st.gross -= delta * reference
        st.impact += delta * (price - reference)
        st.fees += fee
        if phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED"):
            st.remaining_cap = max(ZERO, st.remaining_cap - abs_d)
        _record_adverse()
        if not st.quantity:
            st.triggered = False
        _update_snapshot_peak()

    def _maintain() -> None:
        if st.quantity:
            nav_cur = st.cash + st.quantity * mark
            if nav_cur <= abs(st.quantity) * mark * maint:
                _expire_orders("FORCED")
                _fill("FORCED", -st.quantity, mark)
        if st.cash + st.quantity * mark <= ZERO:
            _expire_orders("INSOLVENT")

    def _settle(rate: Decimal) -> None:
        f_pnl = -st.quantity * mark * rate
        st.cash += f_pnl
        st.funding += f_pnl
        _record_adverse()
        _maintain()

    def _protect() -> None:
        nonlocal eff_cap
        if not st.quantity:
            return
        if st.quantity > 0 and v.protective_low is not None:
            px = v.protective_low
        elif st.quantity < 0 and v.protective_high is not None:
            px = v.protective_high
        else:
            px = v.trade
        if px is not None and (st.triggered or (px - st.stop) * st.quantity <= ZERO):  # type: ignore[operator]
            st.triggered = True
            _expire_orders("STOP")
            size = min(abs(st.quantity), eff_cap)
            if size:
                eff_cap -= size
                delta = -size if st.quantity > 0 else size
                _fill("PROTECTIVE", delta, px)
                _maintain()

    def _match() -> None:
        nonlocal eff_cap, finished_entry_status
        if not st.orders:
            return
        cap = eff_cap
        idx_o = 0
        while idx_o < len(st.orders):
            if not cap:
                break
            o = st.orders[idx_o]
            if o.active_ms > start_ms:
                idx_o += 1
                continue
            rem = o.remaining
            size = min(rem, cap)
            delta = size * o.side
            if o.stop is not None:
                margin_s, reserved_s, _ = _update_snapshot_peak()
                price, fee_u = execution.quote(v.trade, o.side)  # type: ignore[arg-type]
                est, cost_u = execution.quote(mark, o.side)
                extra = (price - est) * o.side + fee_u - cost_u
                nav_cur = st.cash + st.quantity * mark
                if (v.trade - o.stop) * o.side <= ZERO or (  # type: ignore[operator]
                    margin_s + reserved_s + size * extra > nav_cur
                ):
                    st.orders.pop(idx_o)
                    if not st.filled:
                        finished_entry_status = "REJECTED"
                    continue
            cap -= size
            o.filled += size
            if size == rem:
                st.orders.pop(idx_o)
                if o.stop is not None and not st.filled:
                    finished_entry_status = "FILLED"
            else:
                idx_o += 1
            _fill("OPEN" if o.stop is not None else "EXIT", delta, v.trade)  # type: ignore[arg-type]
            _maintain()
            if not st.orders:
                break
        eff_cap = cap

    # 2) Mark posting & maintenance
    _record_adverse()
    _update_snapshot_peak()
    _maintain()

    # 3) Protection vs funding in exact scenario sequence
    seq = priority if v.sequence == "UNKNOWN" else v.sequence
    if st.cash + st.quantity * mark > ZERO and seq == "PROTECTIVE_FIRST":
        _protect()
    if st.cash + st.quantity * mark > ZERO and v.rate is not None:
        _settle(v.rate)
    if st.cash + st.quantity * mark > ZERO and seq != "PROTECTIVE_FIRST":
        _protect()

    # 4) Terminal vs discretionary match + available_ms cancellations
    if is_term:
        _expire_orders("EXPIRED")
        if st.quantity:
            _fill("TERMINAL", -st.quantity, v.trade)  # type: ignore[arg-type]
    elif st.cash + st.quantity * mark > ZERO:
        if v.allow_discretionary:
            _match()
        if st.orders:
            kept2: list[_FastScalarOrder] = []
            for o in st.orders:
                if o.cancel_ms is not None and o.cancel_ms <= now_av:
                    if o.stop is not None and not st.filled:
                        finished_entry_status = "CANCELLED"
                else:
                    kept2.append(o)
            st.orders = kept2

    if not st.quantity and not st.orders:
        st.stop = None

    # 5) Capital-time accumulation for elapsed interval [last_time, now_av]
    # (Done BEFORE policy admission of a brand-new episode; if episode already active, accrues here)
    episode_was_active = st.activation is not None
    if episode_was_active and had_prev:
        elapsed = now_av - st.last_time
        if st.prev_has_orders:
            until = st.prev_cancel_min if st.prev_cancel_min is not None else now_av
            until = min(until, now_av)
            st.capital += st.prev_margin * elapsed + st.prev_reserved * (until - st.last_time)
        else:
            st.capital += st.prev_margin * elapsed

    # Check if an already-active episode just settled BEFORE policy runs
    pre_policy_settled = episode_was_active and not st.quantity and not st.orders
    if finished_entry_status is not None and not st.filled:
        st.reason = finished_entry_status

    hit_horizon_close = False
    nav_now = st.cash + st.quantity * mark

    # 6) Policy decision at allow_decision
    if allow_dec and not is_term and nav_now > ZERO and not st.triggered:
        b = ctx_by_pos[pos]
        if b is None:
            b = path.asset and None  # pragma: no cover
        assert b is not None
        if episode_was_active and b.gap_before:
            st.gap_seen = True

        if pre_policy_settled:
            if st.activation is not None and st.reason != "REJECTED":
                st.w_planned_risk = st.planned_risk
                st.w_filled_risk = st.filled_risk
                st.w_peak_risk = st.peak_risk
            return True, is_term, False

        if episode_was_active:
            if st.quantity:
                if st.first is not None and st.first < b.close_ms:
                    st.held += 1
                if not st.reason and st.held >= duration_bars:
                    st.reason = "TIME"
                    hit_horizon_close = True
            entry_o = None
            for o in st.orders:
                if o.stop is not None:
                    entry_o = o
                    break
            if entry_o is not None:
                invalid = b.perp_low <= raw_stop if side > 0 else b.perp_high >= raw_stop
                if entry_o.cancel_ms is None and (
                    invalid
                    or st.reason
                    or st.quantity
                    or now_av >= st.activation + path.config.ttl_bars * MS_5M  # type: ignore[operator]
                ):
                    st.cancel = now_av
                    entry_o.cancel_ms = now_av + terms.cancel_ms
                    if not terms.cancel_ms:
                        st.orders.remove(entry_o)
                        if not st.filled:
                            st.reason = "CANCELLED"
            elif st.reason and st.quantity:
                # Submit reduce-to-flat exit order (matches plan_target_transition for target=0)
                pending_red = sum((o.remaining for o in st.orders if o.stop is None), ZERO)
                unbooked = abs(st.quantity) - pending_red
                if unbooked > ZERO:
                    red_delta = -unbooked if st.quantity > ZERO else unbooked
                    st.orders.append(
                        _FastScalarOrder(
                            key=f"{ep_id}:flat",
                            delta=red_delta,
                            side=1 if red_delta > ZERO else -1,
                            stop=None,
                            active_ms=now_av + terms.activation_ms,
                        )
                    )
        elif waiting_flag[0] and now_av == decision_ms:
            waiting_flag[0] = False
            stop_px, qty = _mech_order(b, side, raw_stop, path, nav_now, execution)
            st.planned_stop = stop_px
            st.qty = qty
            if not qty:
                st.reason = "FILTER"
                return True, is_term, False
            st.ref = b.perp_close
            st.activation = now_av + terms.activation_ms
            # Submit opening order (exact mirror of lifecycle._Account.submit)
            margin_s, reserved_s, _ = _update_snapshot_peak()
            q_px, q_fee = execution.quote(mark, side)
            req = mark * initial + abs(q_px - mark) + q_fee
            if margin_s + reserved_s + qty * req > nav_now:
                st.reason = "REJECTED"
                return True, is_term, False
            st.planned_risk = qty * abs(q_px - stop_px)
            st.filled_risk = ZERO
            st.open_risk = ZERO
            st.peak_risk = ZERO
            st.stop = stop_px
            st.orders.append(
                _FastScalarOrder(
                    key=f"{ep_id}:tgt",
                    delta=qty * side,
                    side=side,
                    stop=stop_px,
                    active_ms=now_av + terms.activation_ms,
                )
            )
            _update_snapshot_peak()
    else:
        if allow_dec and waiting_flag[0] and now_av == decision_ms:
            waiting_flag[0] = False

    # Update post-step snapshot state for next step's capital_time & check settlement
    margin_end, reserved_end, _ = _update_snapshot_peak()
    if st.activation is not None and st.reason != "REJECTED":
        st.w_planned_risk = st.planned_risk
        st.w_filled_risk = st.filled_risk
        st.w_peak_risk = st.peak_risk
    if st.stop is None and st.quantity:
        raise ResearchError("Unprotected residual")
    st.prev_mark = mark
    st.prev_margin = margin_end
    st.prev_reserved = reserved_end
    st.prev_has_orders = bool(st.orders)
    st.prev_cancel_min = min(
        (o.cancel_ms for o in st.orders if o.cancel_ms is not None), default=None
    )
    st.prev_qty = st.quantity
    st.last_time = now_av

    insolvent = (st.cash + st.quantity * mark) <= ZERO
    settled = (
        pre_policy_settled
        or is_term
        or insolvent
        or (st.activation is not None and not st.quantity and not st.orders)
    )
    return settled, is_term, hit_horizon_close


def _build_outcome_from_scalar(
    st: _FastSimState,
    *,
    index: perf.TapeIndex,
    path: MechPath,
    scenario: str,
    decision_ms: int,
    side: int,
    horizon_hours: int,
    now_av: int,
    unresolved_terminal: bool,
) -> MechOutcome:
    net = st.cash - st.cash0
    if net != st.gross - st.fees - st.impact + st.funding:
        raise ResearchError("Unreconciled shared-48H episode cash")
    status = (
        "NONFILL"
        if not st.filled
        else "PARTIAL"
        if st.filled < st.qty
        else "FILLED"
    )
    planned_r = st.w_planned_risk
    filled_r = st.w_filled_risk
    peak_r = st.w_peak_risk
    out = MechOutcome(
        asset=path.asset,
        decision_ms=decision_ms,
        side=side,
        horizon_hours=horizon_hours,
        cost_name=path.cost.name,
        scenario_id=scenario,
        status=status,
        feasible=st.reason not in ("FILTER", "REJECTED"),
        activation_ms=st.activation,
        maturity_ms=now_av,
        exit_reason=st.reason,
        budget=st.cash0 * path.config.risk_fraction,
        planned_qty=st.qty,
        filled_qty=st.filled,
        planned_risk=planned_r,
        filled_risk=filled_r,
        peak_risk=peak_r,
        gross_usdt=st.gross,
        fees=st.fees,
        impact=st.impact,
        funding=st.funding,
        net_usdt=net,
        net_r=net / planned_r if planned_r else ZERO,
        capital_time=st.capital,
        adverse_excursion=st.adverse,
        holding_ms=now_av - st.first if st.first is not None else 0,
        first_fill_ms=st.first,
        entry_ref=st.ref,
        stop=st.planned_stop,
        cancel_requested_ms=st.cancel,
        unsupported_reason=None,
    )
    if (
        st.gap_seen
        or st.reason == "GAP"
        or index.has_mark_gap_overlap(decision_ms, now_av)
        or index.has_unpriceable_funding(decision_ms, now_av)
    ):
        out = out.mark_unsupported("SOURCE_GAP")
    if unresolved_terminal:
        out = out.mark_unsupported("UNRESOLVED_TERMINAL")
    return out


def _finish_exit_tail(
    st_exit: _FastSimState,
    start_pos: int,
    *,
    summary: TapeBarSummary,
    path: MechPath,
    scenario: str,
    decision_ms: int,
    side: int,
    raw_stop: Decimal,
    horizon_hours: int,
    execution: life.Execution,
) -> MechOutcome:
    """Resolve a cloned open state that just triggered ``TIME`` at ``horizon_hours``."""
    index = summary.index
    bound_h = path.bound_ms(decision_ms, horizon_hours)
    _, rec_hi_h, _, _ = index.window_bounds(decision_ms, bound_h)
    last_pos_h = rec_hi_h - 1
    if start_pos >= last_pos_h:
        # Multi-bar source/mark gap pushed held == dur_bars at or past bound_h ->
        # delegate to exact direct lifecycle.replay on [rec_lo, rec_hi_h) for bit-for-bit parity.
        return price_single_horizon_via_lifecycle(
            index, decision_ms, side, raw_stop, horizon_hours, path
        )
    ep_id = f"{path.asset}:{decision_ms}:{side}:{horizon_hours}H"
    dur_bars = HORIZON_BARS_5M[horizon_hours]

    # Submit the reduce-to-flat exit order at start_pos (the bar close where held == dur_bars)
    now_close = index.avail_ms[start_pos]
    st_exit.reason = "TIME"
    pending_red = sum((o.remaining for o in st_exit.orders if o.stop is None), ZERO)
    unbooked = abs(st_exit.quantity) - pending_red
    if unbooked > ZERO:
        red_delta = -unbooked if st_exit.quantity > ZERO else unbooked
        st_exit.orders.append(
            _FastScalarOrder(
                key=f"{ep_id}:flat",
                delta=red_delta,
                side=1 if red_delta > ZERO else -1,
                stop=None,
                active_ms=now_close + path.terms.activation_ms,
            )
        )
    st_exit.prev_has_orders = bool(st_exit.orders)
    st_exit.prev_cancel_min = min(
        (o.cancel_ms for o in st_exit.orders if o.cancel_ms is not None), default=None
    )

    waiting = [False]
    pos = start_pos + 1
    while pos < rec_hi_h:
        settled, is_term, _ = _step_scalar_record(
            st_exit,
            pos,
            last_pos=last_pos_h,
            records=index.records,
            bar_idx_by_pos=index.bar_index_by_pos,
            bar_budget_by_pos=index.bar_budget_by_pos,
            ctx_by_pos=index.context_by_pos,
            terms=path.terms,
            execution=execution,
            priority=path.priority,
            path=path,
            decision_ms=decision_ms,
            side=side,
            raw_stop=raw_stop,
            duration_bars=dur_bars,
            ep_id=ep_id,
            waiting_flag=waiting,
        )
        if settled:
            now_av = index.avail_ms[pos]
            unresolved = is_term or now_av > bound_h
            return _build_outcome_from_scalar(
                st_exit,
                index=index,
                path=path,
                scenario=scenario,
                decision_ms=decision_ms,
                side=side,
                horizon_hours=horizon_hours,
                now_av=now_av,
                unresolved_terminal=unresolved,
            )
        pos += 1
    # Should never reach here because last_pos_h is terminal
    raise ResearchError("Exit tail failed to terminate")


@exact
def price_shared_48h_one(
    summary: TapeBarSummary,
    decision_ms: int,
    side: int,
    raw_stop: Decimal | None,
    path: MechPath,
    *,
    scenario: str | None = None,
    execution: life.Execution | None = None,
) -> dict[int, MechOutcome]:
    """Price all 4 horizons (4H / 12H / 24H / 48H) in one exact shared-48H pass."""
    index = summary.index
    scen = path.scenario_id if scenario is None else scenario
    exe = path.execution if execution is None else execution
    budget = path.config.initial_cash * path.config.risk_fraction

    if raw_stop is None or raw_stop <= ZERO:
        return {
            h: MechOutcome(
                asset=path.asset,
                decision_ms=decision_ms,
                side=side,
                horizon_hours=h,
                cost_name=path.cost.name,
                scenario_id=scen,
                status="NONFILL",
                feasible=False,
                activation_ms=None,
                maturity_ms=decision_ms,
                exit_reason="NO_STOP",
                budget=budget,
            )
            for h in HORIZONS_HOURS
        }

    # Pre-validate grid once (if tape invalid, fall back to direct lifecycle.replay to raise exact error)
    bound_48 = path.bound_ms(decision_ms, MAX_HORIZON_HOURS)
    rec_lo, rec_hi, f_lo, f_hi = index.window_bounds(decision_ms, bound_48)
    if not index.can_early_exit_window(path.terms, rec_lo, rec_hi, f_lo, f_hi):
        return {
            h: price_single_horizon_via_lifecycle(index, decision_ms, side, raw_stop, h, path)
            for h in HORIZONS_HOURS
        }

    records = index.records
    avail_ms = index.avail_ms
    bar_idx_by_pos = index.bar_index_by_pos
    bar_budget_by_pos = index.bar_budget_by_pos
    ctx_by_pos = index.context_by_pos
    last_pos_48 = rec_hi - 1
    terms = path.terms
    initial = terms.initial
    maint = terms.maintenance
    one_minus_m = _ONE - maint
    one_plus_m = _ONE + maint

    ep_id_48 = f"{path.asset}:{decision_ms}:{side}:48H"
    dur_48 = HORIZON_BARS_5M[MAX_HORIZON_HOURS]
    checkpoint_bars = {HORIZON_BARS_5M[h]: h for h in HORIZONS_HOURS if h < MAX_HORIZON_HOURS}
    outcomes_by_h: dict[int, MechOutcome] = {}

    st = _FastSimState(
        cash0=path.config.initial_cash,
        cash=path.config.initial_cash,
        quantity=ZERO,
        stop=None,
        triggered=False,
        planned_risk=ZERO,
        filled_risk=ZERO,
        open_risk=ZERO,
        peak_risk=ZERO,
        w_planned_risk=ZERO,
        w_filled_risk=ZERO,
        w_peak_risk=ZERO,
        orders=[],
        activation=None,
        qty=ZERO,
        ref=None,
        planned_stop=None,
        cancel=None,
        first=None,
        held=0,
        reason="",
        filled=ZERO,
        fees=ZERO,
        impact=ZERO,
        funding=ZERO,
        capital=ZERO,
        adverse=ZERO,
        gross=ZERO,
        gap_seen=False,
        prev_mark=None,
        prev_margin=ZERO,
        prev_reserved=ZERO,
        prev_cancel_min=None,
        prev_has_orders=False,
        prev_qty=ZERO,
        last_time=-1,
        last_bar=-1,
        remaining_cap=ZERO,
    )

    waiting = [True]
    pos = rec_lo
    bar_rec_start = summary.bar_rec_start
    bar_rec_end = summary.bar_rec_end
    bar_open_ms = summary.bar_open_ms
    bar_has_funding = summary.bar_has_funding
    bar_has_terminal = summary.bar_has_terminal
    bar_gap_before = summary.bar_gap_before
    bar_last_is_decision = summary.bar_last_is_decision
    bar_min_plow = summary.bar_min_plow
    bar_max_phigh = summary.bar_max_phigh
    bar_min_mark = summary.bar_min_mark
    bar_max_mark = summary.bar_max_mark
    bar_mark_time = summary.bar_mark_time

    while pos < rec_hi:
        # Quiet-bar exact fast-forward when holding an active, order-free, untriggered position!
        if (
            st.activation is not None
            and st.quantity
            and not st.orders
            and not st.prev_has_orders
            and not st.triggered
            and not st.reason
            and st.first is not None
        ):
            b_i = bar_idx_by_pos[pos]
            if (
                pos == bar_rec_start[b_i]
                and bar_rec_end[b_i] <= last_pos_48  # strictly before window terminal
                and not bar_has_funding[b_i]
                and not bar_has_terminal[b_i]
                and not bar_gap_before[b_i]
                and bar_last_is_decision[b_i]
                and st.first < bar_open_ms[b_i]
                and st.held + 1 < dur_48
                and st.last_time == avail_ms[pos - 1]
                and st.prev_mark == records[pos - 1].value.mark
            ):
                q = st.quantity
                stp = st.stop
                quiet = False
                if q > ZERO:
                    pl = bar_min_plow[b_i]
                    mk_lo = bar_min_mark[b_i]
                    if (
                        pl is not None
                        and stp is not None
                        and pl > stp
                        and st.cash + q * mk_lo * one_minus_m > ZERO
                    ):
                        quiet = True
                        worst_nav = st.cash + q * mk_lo
                else:
                    ph = bar_max_phigh[b_i]
                    mk_hi = bar_max_mark[b_i]
                    if (
                        ph is not None
                        and stp is not None
                        and ph < stp
                        and st.cash + q * mk_hi * one_plus_m > ZERO
                    ):
                        quiet = True
                        worst_nav = st.cash + q * mk_hi

                if quiet:
                    # Exact Decimal updates across the entire quiet bar!
                    diff = st.cash0 - worst_nav
                    st.adverse = max(st.adverse, diff)
                    st.capital += abs(q) * initial * bar_mark_time[b_i]
                    end_pos = bar_rec_end[b_i] - 1
                    end_mark = records[end_pos].value.mark
                    st.prev_mark = end_mark
                    st.prev_margin = abs(q) * end_mark * initial
                    st.prev_reserved = ZERO
                    st.prev_has_orders = False
                    st.prev_cancel_min = None
                    st.prev_qty = q
                    st.last_time = avail_ms[end_pos]
                    st.last_bar = b_i
                    st.remaining_cap = bar_budget_by_pos[end_pos]
                    st.held += 1

                    # If this quiet bar's close hits an intermediate horizon checkpoint (4H/12H/24H),
                    # branch an exact cloned exit tail!
                    if st.held in checkpoint_bars:
                        h_chk = checkpoint_bars[st.held]
                        outcomes_by_h[h_chk] = _finish_exit_tail(
                            st.clone_for_exit(),
                            end_pos,
                            summary=summary,
                            path=path,
                            scenario=scen,
                            decision_ms=decision_ms,
                            side=side,
                            raw_stop=raw_stop,
                            horizon_hours=h_chk,
                            execution=exe,
                        )
                    pos = end_pos + 1
                    continue

        # Exact single-record stepping (entries, exits, stops, funding, gaps, checkpoints, terminal)
        prev_held = st.held
        settled, is_term, _ = _step_scalar_record(
            st,
            pos,
            last_pos=last_pos_48,
            records=records,
            bar_idx_by_pos=bar_idx_by_pos,
            bar_budget_by_pos=bar_budget_by_pos,
            ctx_by_pos=ctx_by_pos,
            terms=terms,
            execution=exe,
            priority=path.priority,
            path=path,
            decision_ms=decision_ms,
            side=side,
            raw_stop=raw_stop,
            duration_bars=dur_48,
            ep_id=ep_id_48,
            waiting_flag=waiting,
        )
        if settled:
            now_av = avail_ms[pos]
            unresolved_48 = is_term or now_av > bound_48
            out_48 = _build_outcome_from_scalar(
                st,
                index=index,
                path=path,
                scenario=scen,
                decision_ms=decision_ms,
                side=side,
                horizon_hours=MAX_HORIZON_HOURS,
                now_av=now_av,
                unresolved_terminal=unresolved_48,
            )
            outcomes_by_h[MAX_HORIZON_HOURS] = out_48
            # Any shorter horizon not yet snapshotted terminated BEFORE reaching its time exit ->
            # exact reuse of this early termination (checking each horizon's own time bound!).
            for h in HORIZONS_HOURS:
                if h not in outcomes_by_h:
                    if is_term or now_av > path.bound_ms(decision_ms, h):
                        outcomes_by_h[h] = out_48.with_horizon(h).mark_unsupported(
                            "UNRESOLVED_TERMINAL"
                        )
                    else:
                        outcomes_by_h[h] = out_48.with_horizon(h)
            return outcomes_by_h

        # If record-by-record step just incremented held to a checkpoint (4H/12H/24H) while still open
        if st.held > prev_held and st.held in checkpoint_bars and st.quantity and not st.reason:
            h_chk = checkpoint_bars[st.held]
            outcomes_by_h[h_chk] = _finish_exit_tail(
                st.clone_for_exit(),
                pos,
                summary=summary,
                path=path,
                scenario=scen,
                decision_ms=decision_ms,
                side=side,
                raw_stop=raw_stop,
                horizon_hours=h_chk,
                execution=exe,
            )
        pos += 1

    # Decision landed on terminal record without settling
    if waiting[0]:
        return {
            h: MechOutcome(
                asset=path.asset,
                decision_ms=decision_ms,
                side=side,
                horizon_hours=h,
                cost_name=path.cost.name,
                scenario_id=scen,
                status="UNSUPPORTED",
                feasible=None,
                activation_ms=None,
                maturity_ms=None,
                exit_reason="TERMINAL_DECISION",
                budget=budget,
            ).mark_unsupported("UNRESOLVED_TERMINAL")
            for h in HORIZONS_HOURS
        }
    raise ResearchError(f"Shared-48H path did not terminate for {path.asset} @ {decision_ms}")


# ---------------------------------------------------------------------------
# Batch Shared-48H Pricing (Single-Process or Bounded <=4 COW Fork Pool)
# ---------------------------------------------------------------------------

_FORK_SUMMARY: TapeBarSummary | None = None
_FORK_ITEMS: Sequence[tuple[int, int, Decimal | None]] = ()
_FORK_PATH: MechPath | None = None
_FORK_SCEN: str = ""
_FORK_EXE: life.Execution | None = None


def _fork_price_shard(span: tuple[int, int]) -> tuple[int, list[dict[int, MechOutcome]]]:
    lo, hi = span
    summary = _FORK_SUMMARY
    items = _FORK_ITEMS
    path = _FORK_PATH
    scen = _FORK_SCEN
    exe = _FORK_EXE
    assert summary is not None and path is not None and exe is not None
    out: list[dict[int, MechOutcome]] = []
    for k in range(lo, hi):
        dec_ms, side, raw_stop = items[k]
        out.append(
            price_shared_48h_one(summary, dec_ms, side, raw_stop, path, scenario=scen, execution=exe)
        )
    return lo, out


def price_shared_48h_batch(
    summary: TapeBarSummary,
    rows: Sequence[MechClockRow],
    path: MechPath,
    *,
    workers: int = 1,
) -> dict[tuple[int, int, int], MechOutcome]:
    """Price all ``(decision_ms, side in {-1, +1})`` across 4H/12H/24H/48H.

    Returns mapping ``{(decision_ms, side, horizon_hours): MechOutcome}``.
    """
    _validate_bundle_for_mech(summary.index.bundle, path)
    if type(workers) is not int or not 1 <= workers <= 4:
        raise ResearchError("workers must be an integer in 1..4")
    summary.index.validation_for_terms(path.terms)

    mult = path.config.stop_atr_mult
    items: list[tuple[int, int, Decimal | None]] = []
    for r in rows:
        for side in (1, -1):
            items.append((r.decision_ms, side, r.raw_stop(side, mult)))

    scen = path.scenario_id
    exe = path.execution
    result: dict[tuple[int, int, int], MechOutcome] = {}

    if workers == 1 or len(items) < 64:
        for dec_ms, side, raw_stop in items:
            by_h = price_shared_48h_one(
                summary, dec_ms, side, raw_stop, path, scenario=scen, execution=exe
            )
            for h, outcome in by_h.items():
                result[(dec_ms, side, h)] = outcome
        return result

    n = len(items)
    eff_workers = min(workers, 4, n)
    base_sz, rem = divmod(n, eff_workers)
    shards: list[tuple[int, int]] = []
    cur = 0
    for w_i in range(eff_workers):
        sz = base_sz + (1 if w_i < rem else 0)
        shards.append((cur, cur + sz))
        cur += sz

    global _FORK_SUMMARY, _FORK_ITEMS, _FORK_PATH, _FORK_SCEN, _FORK_EXE
    _FORK_SUMMARY = summary
    _FORK_ITEMS = items
    _FORK_PATH = path
    _FORK_SCEN = scen
    _FORK_EXE = exe
    gc.collect()
    gc.freeze()
    try:
        ctx = multiprocessing.get_context("fork")
        with ctx.Pool(processes=eff_workers, initializer=_worker_init_single_thread) as pool:
            for lo, chunk_res in pool.imap_unordered(_fork_price_shard, shards, chunksize=1):
                for offset, by_h in enumerate(chunk_res):
                    dec_ms, side, _ = items[lo + offset]
                    for h, outcome in by_h.items():
                        result[(dec_ms, side, h)] = outcome
    finally:
        gc.unfreeze()
        _FORK_SUMMARY = None
        _FORK_ITEMS = ()
        _FORK_PATH = None
        _FORK_SCEN = ""
        _FORK_EXE = None
    return result


def verify_shared_path_equivalence(
    summary: TapeBarSummary,
    rows: Sequence[MechClockRow],
    path: MechPath,
    *,
    sample_count: int = 24,
) -> dict[str, Any]:
    """Verify exact bit-for-bit Decimal parity between shared-48H and direct ``lifecycle.replay``."""
    eligible = [r for r in rows if r.atr_4h is not None and r.atr_4h > ZERO]
    if not eligible:
        return {"checked_pairs": 0, "checked_outcomes": 0, "mismatches": 0, "passed": True}
    step = max(1, len(eligible) // max(1, sample_count))
    chosen = eligible[::step][:sample_count]
    # Include the last row to also test terminal-censoring parity if near end
    if eligible[-1] not in chosen:
        chosen.append(eligible[-1])

    mult = path.config.stop_atr_mult
    checked_pairs = 0
    checked_outcomes = 0
    mismatches: list[dict[str, Any]] = []
    exit_reasons = Counter()

    for idx_r, r in enumerate(chosen):
        side = 1 if idx_r % 2 == 0 else -1
        raw_stop = r.raw_stop(side, mult)
        shared = price_shared_48h_one(summary, r.decision_ms, side, raw_stop, path)
        checked_pairs += 1
        for h in HORIZONS_HOURS:
            direct = price_single_horizon_via_lifecycle(
                summary.index, r.decision_ms, side, raw_stop, h, path
            )
            checked_outcomes += 1
            exit_reasons[direct.exit_reason] += 1
            if shared[h] != direct:
                mismatches.append(
                    {
                        "decision_ms": r.decision_ms,
                        "side": side,
                        "horizon_hours": h,
                        "shared": shared[h].to_cache_dict(),
                        "direct": direct.to_cache_dict(),
                    }
                )
    return {
        "asset": path.asset,
        "cost_name": path.cost.name,
        "checked_pairs": checked_pairs,
        "checked_outcomes": checked_outcomes,
        "mismatches": len(mismatches),
        "mismatch_samples": mismatches[:3],
        "exit_reasons_covered": dict(exit_reasons),
        "passed": len(mismatches) == 0,
    }


# ---------------------------------------------------------------------------
# Outcome Cache Persistence (strictly separate from feature caches)
# ---------------------------------------------------------------------------


def save_outcome_cache(
    cache_path: Path,
    outcomes: Mapping[tuple[int, int, int], MechOutcome],
    meta: Mapping[str, Any],
) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = [outcomes[k].to_cache_dict() for k in sorted(outcomes)]
    payload = {"meta": dict(meta), "outcomes": ordered}
    with gzip.open(cache_path, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, sort_keys=True, allow_nan=False, separators=(",", ":"))


def load_outcome_cache(
    cache_path: Path,
) -> tuple[dict[tuple[int, int, int], MechOutcome], dict[str, Any]]:
    with gzip.open(cache_path, "rt", encoding="utf-8") as fh:
        payload = json.load(fh)
    meta = dict(payload["meta"])
    out: dict[tuple[int, int, int], MechOutcome] = {}
    for raw in payload["outcomes"]:
        o = MechOutcome.from_cache_dict(raw)
        if o.decision_ms >= DEV_CUTOFF_MS:
            raise LookaheadError("Cached outcome reaches Holdout cutoff")
        out[(o.decision_ms, o.side, o.horizon_hours)] = o
    return out, meta


def load_or_build_outcomes(
    summary: TapeBarSummary,
    rows: Sequence[MechClockRow],
    path: MechPath,
    cache_dir: Path,
    *,
    workers: int = 1,
    force_rebuild: bool = False,
) -> tuple[dict[tuple[int, int, int], MechOutcome], dict[str, Any], bool]:
    cache_path = cache_dir / f"outcomes_{path.asset}_{path.cost.name}_48h.json.gz"
    if not force_rebuild and cache_path.is_file():
        outcomes, meta = load_outcome_cache(cache_path)
        if (
            meta.get("contract_version") == MECH_CONTRACT_VERSION
            and meta.get("asset") == path.asset
            and meta.get("scenario_id") == path.scenario_id
            and meta.get("clock_count") == len(rows)
        ):
            return outcomes, meta, True
    outcomes = price_shared_48h_batch(summary, rows, path, workers=workers)
    meta = {
        "contract_version": MECH_CONTRACT_VERSION,
        "asset": path.asset,
        "cost_name": path.cost.name,
        "scenario_id": path.scenario_id,
        "clock_count": len(rows),
        "outcome_count": len(outcomes),
        "horizons_hours": list(HORIZONS_HOURS),
        "stop_atr_mult": str(path.config.stop_atr_mult),
    }
    save_outcome_cache(cache_path, outcomes, meta)
    return outcomes, meta, False


# ---------------------------------------------------------------------------
# L3 Single-Slot Chronological Account Runner (direct lifecycle.replay)
# ---------------------------------------------------------------------------


class _AccountFlatBreak(Exception):
    """Exact early break across idle flat gaps when jumping to the next scheduled signal."""


@exact
def run_single_slot_account(
    index: perf.TapeIndex,
    rows: Sequence[MechClockRow],
    actions_by_ms: Mapping[int, int],
    horizon_hours: int,
    path: MechPath,
    *,
    name: str,
    eval_start_ms: int | None = None,
    allow_flat_skip: bool = True,
) -> dict[str, Any]:
    """Run one chronological single-slot account directly through ``lifecycle.replay``.

    Skips and records displaced signals while the single slot is occupied. When
    ``allow_flat_skip=True`` and the tape grid is pre-validated, jumps cleanly over idle
    flat intervals between settled trades and the next scheduled signal on a strictly later
    5m bar — preserving 100% bit-for-bit Decimal parity with full-tape replay.
    """
    _validate_bundle_for_mech(index.bundle, path)
    if horizon_hours not in HORIZON_BARS_5M:
        raise ResearchError(f"Unsupported horizon_hours: {horizon_hours}")
    dur_bars = HORIZON_BARS_5M[horizon_hours]
    scenario = path.scenario_id
    execution = path.execution
    risk_fraction = path.config.risk_fraction
    initial_cash = path.config.initial_cash
    mult = path.config.stop_atr_mult

    start_cal = rows[0].decision_ms if eval_start_ms is None else eval_start_ms
    scheduled: dict[int, tuple[int, Decimal | None]] = {}
    intended_signals = 0
    flat_decisions = 0
    for r in rows:
        if r.decision_ms < start_cal:
            continue
        act = int(actions_by_ms.get(r.decision_ms, 0))
        if act not in (-1, 0, 1):
            raise ResearchError(f"Invalid action {act!r} at {r.decision_ms}")
        if act == 0:
            flat_decisions += 1
        else:
            intended_signals += 1
            scheduled[r.decision_ms] = (act, r.raw_stop(act, mult))

    # Slice tape cleanly from start_cal onward (single pass, zero wasted warmup stepping)
    rec_lo = bisect_left(index.avail_ms, start_cal)
    records = index.records
    n_rec = len(records)
    if rec_lo >= n_rec:
        raise ResearchError("Empty account window")
    ok_grid, rate_prefix = index.validation_for_terms(path.terms)
    f_lo = rate_prefix[rec_lo] if ok_grid else bisect_left(index.funding_times, index.time_ms[rec_lo])

    bar_index_by_pos = index.bar_index_by_pos
    bar_budget_by_pos = index.bar_budget_by_pos
    context_by_pos = index.context_by_pos

    displaced: list[int] = []
    results: dict[int, MechOutcome] = {}
    daily: dict[int, Decimal] = {}
    current: _MechWorking | None = None
    closing: tuple[_MechWorking, life.State] | None = None
    previous: life.State | None = None
    last_bar = -1
    last_time = -1
    remaining = ZERO
    dd = ZERO
    peak = initial_cash
    min_nav_since_peak = initial_cash
    turnover = ZERO
    gap_exposed_decisions: list[int] = []
    current_gap_seen = False
    cur_pos = rec_lo - 1
    use_flat_skip = bool(allow_flat_skip and ok_grid)
    sig_times_sorted = sorted(scheduled)
    sig_cursor = 0
    cur_cash = initial_cash
    insolvent_flag = False

    def _next_pending_sig_pos() -> int | None:
        nonlocal sig_cursor
        while sig_cursor < len(sig_times_sorted) and sig_times_sorted[sig_cursor] not in scheduled:
            sig_cursor += 1
        if sig_cursor >= len(sig_times_sorted):
            return None
        return bisect_left(index.avail_ms, sig_times_sorted[sig_cursor])

    def finish(work: _MechWorking, now: int, cash: Decimal) -> None:
        nonlocal current_gap_seen
        out = work.outcome(path, scenario, now, cash)
        if (
            current_gap_seen
            or work.reason == "GAP"
            or index.has_mark_gap_overlap(work.decision_ms, now)
            or index.has_unpriceable_funding(work.decision_ms, now)
        ):
            gap_exposed_decisions.append(work.decision_ms)
            out = out.mark_unsupported("SOURCE_GAP")
        results[work.decision_ms] = out
        current_gap_seen = False

    def policy(row: life.Record, state: life.State):
        nonlocal current, closing, current_gap_seen
        b = context_by_pos[cur_pos]
        if b is None:
            b = index.bundle.context_by_source[row.source]
        now = row.available_ms
        actions = ()
        if current is not None and b.gap_before:
            current_gap_seen = True
        if current is not None:
            if current.activation is not None and not state.quantity and not state.orders:
                closing, current = (current, state), None
            else:
                actions = current.act(b, state, path)
                if current.activation is None and current.reason:
                    finish(current, now, state.cash)
                    current = None
        if scheduled and now in scheduled:
            sig_side, sig_stop = scheduled.pop(now)
            if current is not None or state.orders or state.quantity:
                displaced.append(now)
            elif sig_stop is None or sig_stop <= ZERO:
                results[now] = MechOutcome(
                    asset=path.asset,
                    decision_ms=now,
                    side=sig_side,
                    horizon_hours=horizon_hours,
                    cost_name=path.cost.name,
                    scenario_id=scenario,
                    status="NONFILL",
                    feasible=False,
                    activation_ms=None,
                    maturity_ms=now,
                    exit_reason="NO_STOP",
                    budget=state.nav * risk_fraction,
                )
            else:
                current_gap_seen = False
                current = _MechWorking(
                    asset=path.asset,
                    decision_ms=now,
                    side=sig_side,
                    raw_stop=sig_stop,
                    horizon_hours=horizon_hours,
                    duration_bars=dur_bars,
                    ep_id=f"{path.asset}:{now}:{sig_side}:{horizon_hours}H",
                    cash=state.cash,
                    budget=state.nav * risk_fraction,
                    execution=execution,
                )
                actions = current.act(b, state, path)
                if current.activation is None and current.reason:
                    finish(current, now, state.cash)
                    current = None
        return actions

    def reduce(step: life.Step) -> None:
        nonlocal previous, last_time, remaining, current, closing
        nonlocal peak, min_nav_since_peak, dd, turnover, cur_cash, insolvent_flag
        row, state = step.record, step.state
        now = row.available_ms
        for p in step.postings:
            if p.delta:
                turnover += abs(p.delta) * p.price
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED"):
                remaining = max(ZERO, remaining - abs(p.delta))
            nav = p.nav
            if nav > peak:
                peak = nav
                min_nav_since_peak = nav
            elif nav < min_nav_since_peak:
                min_nav_since_peak = nav
                cur_dd = _ONE - nav / peak
                dd = max(dd, cur_dd)
        daily[now // DAY] = state.nav
        if row.allow_decision and scheduled and now in scheduled:
            scheduled.pop(now)
            displaced.append(now)

        old = closing[0] if closing is not None else current
        if old is not None and previous is not None:
            elapsed = now - last_time
            if previous.orders:
                until = min(
                    (o.cancel_ms for o in previous.orders if o.cancel_ms is not None), default=now
                )
                old.capital += previous.margin * elapsed + previous.reserved * (
                    min(now, until) - last_time
                )
            else:
                old.capital += previous.margin * elapsed

        if closing is not None:
            work, snapshot = closing
            prefix = work.ep_id + ":"
            work.book(
                replace(
                    step,
                    state=snapshot,
                    finished=tuple(o for o in step.finished if o.intent.key.startswith(prefix)),
                ),
                previous,
            )
            finish(work, now, snapshot.cash)
            closing = None
            step = replace(
                step,
                postings=(),
                finished=tuple(o for o in step.finished if not o.intent.key.startswith(prefix)),
            )
        if current is not None:
            work = current
            if work.activation is not None:
                work.book(step, previous or state)
            if (
                row.terminal
                or state.insolvent
                or (work.activation is not None and not state.quantity and not state.orders)
            ):
                finish(work, now, state.cash)
                current = None
        previous, last_time = state, now
        if state.insolvent:
            insolvent_flag = True
        if (
            use_flat_skip
            and not row.terminal
            and not state.insolvent
            and current is None
            and closing is None
            and not state.quantity
            and not state.orders
        ):
            nxt = _next_pending_sig_pos()
            if nxt is None or bar_index_by_pos[nxt] > bar_index_by_pos[cur_pos]:
                cur_cash = state.cash
                raise _AccountFlatBreak

    if not use_flat_skip:
        def record_stream_full():
            nonlocal remaining, last_bar, cur_pos
            for pos in range(rec_lo, n_rec):
                cur_pos = pos
                row = records[pos]
                idx_b = bar_index_by_pos[pos]
                if idx_b != last_bar:
                    last_bar = idx_b
                    remaining = bar_budget_by_pos[pos]
                if row.value.capacity > remaining:
                    row = replace(row, value=replace(row.value, capacity=remaining))
                yield row

        endpoints = life.replay(
            record_stream_full(),
            policy,
            cash=initial_cash,
            terms=path.terms,
            execution=execution,
            funding_times=index.funding_times[f_lo:],
            scenario=path.priority,
            on_step=reduce,
        )
        assert previous is not None
        final_nav = previous.nav
        insolvent_flag = bool(endpoints[-1].state.insolvent)
    else:
        # Exact flat-span skipping: jump directly to each pending signal on a strictly later bar!
        daily[records[rec_lo].available_ms // DAY] = cur_cash
        span_lo = _next_pending_sig_pos()
        while span_lo is not None and span_lo < n_rec and not insolvent_flag:
            span_lo = max(span_lo, rec_lo)
            previous = None
            last_bar = -1
            last_time = -1
            remaining = ZERO

            def _span_stream(lo_pos: int = span_lo):
                nonlocal remaining, last_bar, cur_pos
                for pos in range(lo_pos, n_rec):
                    cur_pos = pos
                    row = records[pos]
                    idx_b = bar_index_by_pos[pos]
                    if idx_b != last_bar:
                        last_bar = idx_b
                        remaining = bar_budget_by_pos[pos]
                    if row.value.capacity > remaining:
                        row = replace(row, value=replace(row.value, capacity=remaining))
                    yield row

            span_f_lo = rate_prefix[span_lo]
            try:
                endpoints = life.replay(
                    _span_stream(),
                    policy,
                    cash=cur_cash,
                    terms=path.terms,
                    execution=execution,
                    funding_times=index.funding_times[span_f_lo:],
                    scenario=path.priority,
                    on_step=reduce,
                )
                assert previous is not None
                cur_cash = previous.nav
                insolvent_flag = bool(endpoints[-1].state.insolvent)
                break
            except _AccountFlatBreak:
                span_lo = _next_pending_sig_pos()

        if not insolvent_flag:
            last_time = records[-1].available_ms
            daily[last_time // DAY] = cur_cash
        final_nav = cur_cash

    # Exact reconciliation when no gap-censored episode masked net_usdt
    obs_fees = sum((v.fees or ZERO for v in results.values()), ZERO)
    obs_impact = sum((v.impact or ZERO for v in results.values()), ZERO)
    obs_funding = sum((v.funding or ZERO for v in results.values()), ZERO)
    obs_cap_ms = sum((v.capital_time or ZERO for v in results.values()), ZERO)
    obs_net_sum = sum((v.net_usdt or ZERO for v in results.values()), ZERO)
    if not gap_exposed_decisions and obs_net_sum != final_nav - initial_cash:
        raise ResearchError(
            f"Unreconciled single-slot account {name}: sum(net)={obs_net_sum} != nav-cash={final_nav - initial_cash}"
        )

    trades = [
        s2_report.Trade(
            v.decision_ms,
            v.side,
            f"{horizon_hours}H",
            v.net_usdt,
            v.planned_risk,
            v.filled_risk,
            v.holding_ms,
            v.first_fill_ms,
        )
        for v in results.values()
        if v.filled_qty and v.net_usdt is not None
    ]
    end_excl = last_time + 1
    counts = Counter(v.status for v in results.values())
    exit_counts = Counter(v.exit_reason for v in results.values())

    # Always compute observed continuous account summary (flagging any mark-gap exposure explicitly!)
    base_summary = s2_report.summary(
        "MECH_SCREEN",
        path.asset,
        name,
        scenario,
        start_cal,
        end_excl,
        final_nav,
        daily,
        trades,
        dd,
        obs_fees,
        obs_impact,
        obs_funding,
        obs_cap_ms,
        dict(counts, displaced=len(displaced)),
        unsupported=None,
        flags=(
            [f"mark_gap_exposed_episodes:{len(gap_exposed_decisions)}"]
            if gap_exposed_decisions
            else ()
        ),
        peak_risk=max((v.peak_risk or ZERO for v in results.values()), default=ZERO),
    )

    # Recovery & daily return diagnostics (matching s2_h3_report.economics)
    nav_cur = peak_d = initial_cash
    underwater = longest_rec = 0
    daily_rets: list[Decimal] = []
    for _, val in base_summary["daily_nav"]:
        if nav_cur > ZERO:
            daily_rets.append(val / nav_cur - _ONE)
        nav_cur = val
        if val >= peak_d:
            if underwater:
                longest_rec = max(longest_rec, underwater + 1)
            peak_d = val
            underwater = 0
        else:
            underwater += 1
    tail = sorted(daily_rets)[: (len(daily_rets) + 19) // 20]
    days = D(end_excl - start_cal) / DAY
    net_pnl = final_nav - initial_cash
    inc_be_bps = (net_pnl * D("10000") / turnover) if turnover > ZERO else None
    cost_bps_per_turn = ((obs_fees + obs_impact) * D("10000") / turnover) if turnover > ZERO else None
    occ_ms = sum((v.holding_ms or 0 for v in results.values()), 0)
    occ_frac = D(occ_ms) / D(end_excl - start_cal) if end_excl > start_cal else ZERO

    return {
        "policy": name,
        "asset": path.asset,
        "horizon_hours": horizon_hours,
        "cost_name": path.cost.name,
        "scenario_id": scenario,
        "start_ms": start_cal,
        "end_exclusive_ms": end_excl,
        "calendar_days": float(days),
        "strict_unsupported": "SOURCE_GAP" if gap_exposed_decisions else None,
        "mark_gap_exposed_episodes": len(gap_exposed_decisions),
        "mark_gap_exposed_timestamps": gap_exposed_decisions,
        "initial_nav": float(initial_cash),
        "final_nav": float(final_nav),
        "net_pnl_usdt": float(net_pnl),
        "net_return": float(net_pnl / initial_cash),
        "annualized_return": (
            float((final_nav / initial_cash) ** (D(365) / days) - _ONE)
            if days > ZERO and final_nav > ZERO
            else None
        ),
        "yearly_return": {
            str(y): float(info["net_return"]) if info.get("net_return") is not None else None
            for y, info in base_summary["yearly_nav"].items()
        },
        "max_drawdown": float(dd),
        "underwater_days_max": int(base_summary["underwater_days"]),
        "longest_completed_recovery_days": longest_rec,
        "current_underwater_days": underwater,
        "unrecovered": bool(underwater),
        "worst_daily_return": float(min(daily_rets)) if daily_rets else None,
        "daily_es05": float(sum(tail, ZERO) / len(tail)) if tail else None,
        "capital_days": float(obs_cap_ms / DAY),
        "occupied_fraction": float(occ_frac),
        "fees_usdt": float(obs_fees),
        "impact_usdt": float(obs_impact),
        "funding_usdt": float(obs_funding),
        "gross_usdt": float(net_pnl + obs_fees + obs_impact - obs_funding),
        "turnover_usdt": float(turnover),
        "incremental_break_even_bps": float(inc_be_bps) if inc_be_bps is not None else None,
        "realized_fee_impact_bps_per_side": (
            float(cost_bps_per_turn) if cost_bps_per_turn is not None else None
        ),
        "activity": {
            "flat_decisions": flat_decisions,
            "intended_signals": intended_signals,
            "admitted_signals": len(results),
            "displaced_signals": len(displaced),
            "filled_trades": int(counts.get("FILLED", 0)),
            "partial_fills": int(counts.get("PARTIAL", 0)),
            "nonfills": int(counts.get("NONFILL", 0)),
            "gap_unsupported": int(counts.get("UNSUPPORTED", 0)),
            "exit_reasons": dict(exit_counts),
        },
        "trade_stats": {
            k: (float(val) if isinstance(val, Decimal) else val)
            for k, val in (base_summary["trade_stats"] or {}).items()
        },
        "endpoints_insolvent": insolvent_flag,
    }
