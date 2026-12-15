"""Reusable algorithm-first and bounded-parallel H12 replay optimization primitives.

Preserves 100% exact lifecycle.replay semantics, exact Decimal accounting, and
drop-in compatibility with ``s2_h12_replay`` while eliminating redundant
post-exit replay, equivalent-plan replay, linear gap/funding scans, dict
lookups, and redundant Decimal divisions.

Stage A3 plug-in surface for H3-PREP:
  - ``TapeIndex`` / ``prepare_tape_index(bundle, *, terms=None)``
  - ``labels_fast(bundle, episodes, path, *, index=None, workers=1, chunk_size=64)``
  - ``labels_for_scenarios(bundles_by_probe, episodes, paths, *, ...)``
  - ``account_fast(bundle, episodes, path, choose, *, index=None, ...)``
"""

from __future__ import annotations

import gc
import multiprocessing
import os
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import lru_cache
from typing import Any

from .._common import DAY, ZERO, ResearchError, decimal, digest, exact
from ..ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS
from . import lifecycle as life
from . import s2_report
from .replay_adapter import (
    BarObservationContext,
    BarReplayBundle,
    apply_effective_order_filter,
    plan_target_transition,
)
from .s2_bar_studies import DEFAULT_INITIAL_CASH
from .s2_h12_replay import PLANS, Account, Label, Outcome, Path, Plan, _Working
from .s2_h12_states import BAR, Episode

_ALLOWED_SEQUENCES = frozenset({"PROTECTIVE_FIRST", "FUNDING_FIRST", "UNKNOWN"})
_SINGLE_THREAD_ENV = (
    ("OPENBLAS_NUM_THREADS", "1"),
    ("OMP_NUM_THREADS", "1"),
    ("MKL_NUM_THREADS", "1"),
    ("NUMEXPR_NUM_THREADS", "1"),
)


class _LabelComplete(Exception):
    """Internal control-flow signal for exact early exit on validated label windows."""


@lru_cache(maxsize=256)
def _cached_scenario_id(path: Path) -> str:
    return digest(path)


@lru_cache(maxsize=64)
def _cached_execution(cost) -> life.Execution:
    return cost.to_lifecycle_execution()


def _validate_bundle_for_terms(
    bundle: BarReplayBundle,
    terms: life.Terms,
) -> tuple[bool, tuple[int, ...]]:
    """Validate all static lifecycle.replay invariants once per (bundle, tick, lot).

    Returns ``(is_valid, rate_prefix)``. If ``is_valid`` is False, callers fall back
    to un-truncated ``lifecycle.replay`` so the exact verbatim ``ResearchError`` is
    raised without altering error behavior.
    """
    records = bundle.records
    n = len(records)
    if n == 0:
        return False, (0,)

    tick = terms.tick
    lot = terms.lot
    try:
        if min(decimal(tick), decimal(lot)) <= 0:
            return False, (0,)
    except ResearchError:
        return False, (0,)

    first = records[0]
    first_inst = first.instrument
    first_qual = first.quality
    seen_sources: set[str] = set()
    rate_prefix = [0] * (n + 1)
    rate_times: list[int] = []
    last = -1

    for idx, row in enumerate(records):
        # No non-final record may be terminal.
        if idx > 0 and records[idx - 1].terminal:
            return False, (0,)
        if (
            type(row.terminal) is not bool
            or type(row.allow_decision) is not bool
            or row.time_unit != "ms"
            or row.quality not in life.ALLOWED_QUALITIES
            or row.instrument != first_inst
            or row.quality != first_qual
            or not isinstance(row.instrument, str)
            or not row.instrument.strip()
            or not isinstance(row.source, str)
            or not row.source.strip()
            or not isinstance(row.provenance, str)
            or not row.provenance.strip()
            or row.source in seen_sources
        ):
            return False, (0,)
        seen_sources.add(row.source)

        now = row.time_ms
        avail = row.available_ms
        start = now if row.start_ms is None else row.start_ms
        if (
            type(now) is not int
            or type(avail) is not int
            or type(start) is not int
            or not last <= start <= now <= avail < HOLDOUT_CUTOFF_MS
        ):
            return False, (0,)
        last = avail

        v = row.value
        if type(v.allow_discretionary) is not bool:
            return False, (0,)
        mark = v.mark
        if not isinstance(mark, Decimal) or not mark.is_finite() or mark <= 0:
            return False, (0,)

        trade = v.trade
        if trade is not None and (
            not isinstance(trade, Decimal) or not trade.is_finite() or trade <= 0 or trade % tick
        ):
            return False, (0,)
        plow = v.protective_low
        if plow is not None and (
            not isinstance(plow, Decimal) or not plow.is_finite() or plow <= 0 or plow % tick
        ):
            return False, (0,)
        phigh = v.protective_high
        if phigh is not None and (
            not isinstance(phigh, Decimal) or not phigh.is_finite() or phigh <= 0 or phigh % tick
        ):
            return False, (0,)
        if plow is not None and phigh is not None and plow > phigh:
            return False, (0,)

        cap = v.capacity
        if not isinstance(cap, Decimal) or not cap.is_finite():
            return False, (0,)
        if cap and (cap <= 0 or cap % lot):
            return False, (0,)

        has_protective = trade is not None or plow is not None or phigh is not None
        if (row.terminal or (cap and v.allow_discretionary)) and trade is None:
            return False, (0,)
        if cap and not v.allow_discretionary and not has_protective:
            return False, (0,)

        rate = v.rate
        collision = has_protective and rate is not None
        if collision:
            if v.sequence not in _ALLOWED_SEQUENCES:
                return False, (0,)
        elif v.sequence is not None:
            return False, (0,)

        if rate is not None:
            if not isinstance(rate, Decimal) or not rate.is_finite():
                return False, (0,)
            if rate_times and now <= rate_times[-1]:
                return False, (0,)
            rate_times.append(now)
        rate_prefix[idx + 1] = len(rate_times)

    # Funding times on the bundle must match exact strictly increasing rate records.
    if tuple(rate_times) != tuple(bundle.funding_times):
        return False, (0,)

    # All bar budgets must be valid non-negative lot-aligned Decimals.
    for bval in bundle.bar_budgets_by_index.values():
        if (
            not isinstance(bval, Decimal)
            or not bval.is_finite()
            or bval < 0
            or (bval and bval % lot)
        ):
            return False, (0,)

    return True, tuple(rate_prefix)


@dataclass
class TapeIndex:
    """Reusable immutable-tape lookup structures for O(log N) windows and O(1) stepping.

    Built once per ``BarReplayBundle`` and safely shared read-only across all scenarios
    with the same ``intrabar_probe_order`` and across forked worker processes.
    """

    bundle: BarReplayBundle
    records: tuple[life.Record, ...]
    avail_ms: tuple[int, ...]
    time_ms: tuple[int, ...]
    has_trade: tuple[bool, ...]
    bar_index_by_pos: tuple[int, ...]
    bar_budget_by_pos: tuple[Decimal, ...]
    context_by_pos: tuple[BarObservationContext | None, ...]
    funding_times: tuple[int, ...]
    gap_starts: tuple[int, ...]
    gap_prefix_max_end: tuple[int, ...]
    unpriceable_funding_times: tuple[int, ...]
    unknown_seq_prefix: tuple[int, ...]
    _validated_grid: dict[tuple[Decimal, Decimal], tuple[bool, tuple[int, ...]]]

    def has_unknown_sequence(self, rec_lo: int, rec_hi: int) -> bool:
        """Exact O(1) check whether any record in ``[rec_lo, rec_hi)`` has ``sequence == 'UNKNOWN'``."""
        return self.unknown_seq_prefix[rec_hi] != self.unknown_seq_prefix[rec_lo]

    def has_mark_gap_overlap(self, start: int, end: int) -> bool:
        """Exact O(log G) check for ``any(a <= end and b >= start for a, b in mark_gap_windows)``."""
        if not self.gap_starts:
            return False
        idx = bisect_right(self.gap_starts, end) - 1
        if idx < 0:
            return False
        return self.gap_prefix_max_end[idx] >= start

    def has_unpriceable_funding(self, start: int, end: int) -> bool:
        """Exact O(log U) check for ``any(start <= t <= end for t in unpriceable_funding_times)``."""
        uft = self.unpriceable_funding_times
        if not uft:
            return False
        idx = bisect_left(uft, start)
        return idx < len(uft) and uft[idx] <= end

    def window_bounds(self, start: int, end: int) -> tuple[int, int, int, int]:
        """Return ``(rec_lo, rec_hi, fund_lo, fund_hi)`` matching ``s2_h12_replay._window``."""
        avail = self.avail_ms
        i = bisect_left(avail, start)
        j = bisect_right(avail, end)
        if i >= j:
            raise ResearchError("Missing decision window")
        has_trade = self.has_trade
        n = len(avail)
        while j < n:
            j += 1
            if has_trade[j - 1]:
                break
        ft = self.funding_times
        f_lo = bisect_left(ft, self.time_ms[i])
        f_hi = bisect_right(ft, self.time_ms[j - 1])
        return i, j, f_lo, f_hi

    def validation_for_terms(self, terms: life.Terms) -> tuple[bool, tuple[int, ...]]:
        """Lazily validate and cache tape invariants for ``(terms.tick, terms.lot)``."""
        key = (terms.tick, terms.lot)
        cached = self._validated_grid.get(key)
        if cached is not None:
            return cached
        res = _validate_bundle_for_terms(self.bundle, terms)
        self._validated_grid[key] = res
        return res

    def can_early_exit_window(
        self, terms: life.Terms, rec_lo: int, rec_hi: int, f_lo: int, f_hi: int
    ) -> bool:
        """Return True iff the tail of ``[rec_lo, rec_hi)`` is proven valid for ``lifecycle.replay``."""
        ok, rate_prefix = self.validation_for_terms(terms)
        if not ok:
            return False
        # Exact boundary check: funding_times[f_lo:f_hi] must equal rate records in [rec_lo, rec_hi),
        # and the final record must have an executable trade to serve as terminal.
        if not self.has_trade[rec_hi - 1]:
            return False
        return rate_prefix[rec_lo] == f_lo and rate_prefix[rec_hi] == f_hi


def prepare_tape_index(
    bundle: BarReplayBundle,
    *,
    terms: life.Terms | None = None,
) -> TapeIndex:
    """Pre-index a ``BarReplayBundle`` once for fast window slicing and O(1) stepping."""
    records = bundle.records
    src_to_bar = bundle.source_to_bar_index
    bar_budgets = bundle.bar_budgets_by_index
    ctx_map = bundle.context_by_source

    avail_ms = tuple(r.available_ms for r in records)
    time_ms = tuple(r.time_ms for r in records)
    has_trade = tuple(r.value.trade is not None for r in records)
    bar_index_by_pos = tuple(src_to_bar[r.source] for r in records)
    bar_budget_by_pos = tuple(bar_budgets[idx] for idx in bar_index_by_pos)
    context_by_pos = tuple(ctx_map.get(r.source) for r in records)

    # Sort mark_gap_windows by start and build prefix max of end for exact O(log G) queries.
    if bundle.mark_gap_windows:
        sorted_gaps = sorted(bundle.mark_gap_windows, key=lambda pair: pair[0])
        gap_starts = tuple(a for a, _ in sorted_gaps)
        prefix_max: list[int] = []
        running_max = sorted_gaps[0][1]
        for _, b in sorted_gaps:
            running_max = max(running_max, b)
            prefix_max.append(running_max)
        gap_prefix_max_end = tuple(prefix_max)
    else:
        gap_starts = ()
        gap_prefix_max_end = ()

    uft = tuple(sorted(bundle.unpriceable_funding_times))
    unk_prefix = [0] * (len(records) + 1)
    unk_acc = 0
    for idx_r, r in enumerate(records):
        if r.value.sequence == "UNKNOWN":
            unk_acc += 1
        unk_prefix[idx_r + 1] = unk_acc

    index = TapeIndex(
        bundle=bundle,
        records=records,
        avail_ms=avail_ms,
        time_ms=time_ms,
        has_trade=has_trade,
        bar_index_by_pos=bar_index_by_pos,
        bar_budget_by_pos=bar_budget_by_pos,
        context_by_pos=context_by_pos,
        funding_times=bundle.funding_times,
        gap_starts=gap_starts,
        gap_prefix_max_end=gap_prefix_max_end,
        unpriceable_funding_times=uft,
        unknown_seq_prefix=tuple(unk_prefix),
        _validated_grid={},
    )
    if terms is not None:
        index.validation_for_terms(terms)
    return index


def _order_fast(
    b: BarObservationContext, e: Episode, path: Path, nav: Decimal, execution: life.Execution
):
    def filtered(qty: Decimal):
        return apply_effective_order_filter(
            instrument=b.instrument,
            ts_ms=b.available_ms,
            raw_stop=e.raw_stop,
            raw_qty=qty,
            ref_price=b.perp_close,
            side=e.side,
            base_terms=path.terms,
            schedule=path.filters,
        )

    stop, _ = filtered(path.terms.lot)
    quote, _ = execution.quote(b.perp_close, e.side)
    if (b.mark_close - stop) * e.side <= 0 or quote == stop:
        return stop, ZERO
    return filtered(
        min(
            nav * path.config.risk_fraction / abs(quote - stop),
            nav * path.config.max_leverage / b.mark_close,
        )
    )


class _FastWorking(_Working):
    """Exact ``_Working`` subclass adding cached execution and ``time_triggered`` tracking."""

    __slots__ = ("_execution", "time_triggered")

    def __init__(
        self,
        episode: Episode,
        plan: Plan,
        cash: Decimal,
        budget: Decimal,
        execution: life.Execution,
    ):
        super().__init__(episode, plan, cash, budget)
        self.time_triggered = False
        self._execution = execution

    def act(self, b: BarObservationContext, account: life.State, path: Path):
        e = self.episode
        now = b.available_ms
        if self.activation is None:
            if self.plan.entry == "SPOT_CONFIRM":
                if e.resolved_ms is None or now < e.resolved_ms:
                    return ()
                if e.resolution != "CONFIRMED":
                    self.reason = e.resolution
                    return ()
                if now != e.resolved_ms:
                    raise ResearchError("Missing gate clock")
            self.stop, self.qty = _order_fast(b, e, path, account.nav, self._execution)
            if not self.qty:
                self.reason = "FILTER"
                return ()
            self.ref = b.perp_close
            self.activation = now + path.terms.activation_ms
            return plan_target_transition(
                account,
                desired_coins=self.qty * e.side,
                desired_stop=self.stop,
                key_prefix=e.episode_id,
            )

        if account.quantity:
            if self.first is not None and self.first < b.close_ms:
                self.held += 1
            if not self.reason:
                if (b.perp_close - self.ref) * e.side >= path.config.target_r * abs(
                    self.ref - self.stop
                ):
                    self.reason = "TARGET"
                elif self.held >= self.plan.duration_bars:
                    self.reason = "TIME"
                    self.time_triggered = True
        entry = None
        for o in account.orders:
            if o.intent.stop is not None:
                entry = o
                break
        if entry is not None:
            invalid = b.perp_low <= e.raw_stop if e.side > 0 else b.perp_high >= e.raw_stop
            if entry.cancel_ms is None and (
                invalid
                or self.reason
                or account.quantity
                or now >= self.activation + path.ttl_bars * BAR
            ):
                self.cancel = now
                return (life.Cancel(entry.intent.key),)
            return ()
        if self.reason and account.quantity:
            return plan_target_transition(
                account, desired_coins=ZERO, desired_stop=None, key_prefix=e.episode_id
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


def _validate_bundle_path(bundle: BarReplayBundle, path: Path) -> None:
    if (
        bundle.instrument != "ETHUSDT"
        or bundle.frame_ms != BAR
        or bundle.intrabar_probe_order != path.probes
        or bundle.bar_execution_mode != path.mode
        or bundle.observation_lag_ms != path.lag_ms
        or bundle.capacity_budget_mode != "SHARED_CONSERVATIVE_BAR_BUDGET"
    ):
        raise ResearchError("Mixed execution path")


def _validate_episode(e: Episode, path: Path) -> None:
    if (e.episode_id, e.origin_ms, e.episode_group) != (
        e.state.episode_id,
        e.state.origin_ms,
        e.state.episode_group,
    ):
        raise ResearchError("Duplicate or mixed origin")
    if (
        e.side not in (-1, 1)
        or e.state.decision_ms > e.expiry_ms + path.lag_ms
        or (e.resolved_ms is not None and e.resolved_ms < e.state.decision_ms)
        or (
            e.resolution == "CONFIRMED"
            and (e.resolved_ms is None or e.resolved_ms > e.expiry_ms + path.lag_ms)
        )
    ):
        raise ResearchError("Invalid recovery clocks")


@exact
def _flat_fast(e: Episode, scenario: str, risk_fraction: Decimal) -> Outcome:
    return _Working(
        e, PLANS["FLAT"], DEFAULT_INITIAL_CASH, DEFAULT_INITIAL_CASH * risk_fraction
    ).outcome(scenario, e.state.decision_ms, DEFAULT_INITIAL_CASH, "FLAT")


@exact
def _replay_single_label_plan(
    index: TapeIndex,
    e: Episode,
    plan: Plan,
    path: Path,
    scenario: str,
    execution: life.Execution,
    rec_lo: int,
    rec_hi: int,
    f_lo: int,
    f_hi: int,
    bound: int,
    allow_early_exit: bool,
) -> tuple[Outcome, bool]:
    """Replay one non-FLAT plan for one origin inside ``[rec_lo, rec_hi)`` using ``lifecycle.replay``.

    Returns ``(outcome, time_triggered)``. When ``allow_early_exit`` is True (proven safe
    by ``index.can_early_exit_window``), stops immediately once the single episode settles.
    """
    ep_id = e.episode_id
    decision_ms = e.state.decision_ms
    risk_fraction = path.config.risk_fraction
    lag_ms = path.lag_ms

    records = index.records
    bar_index_by_pos = index.bar_index_by_pos
    bar_budget_by_pos = index.bar_budget_by_pos
    context_by_pos = index.context_by_pos
    last_pos = rec_hi - 1

    waiting_episode: Episode | None = e
    current: _FastWorking | None = None
    closing: tuple[_FastWorking, life.State] | None = None
    previous: life.State | None = None
    last_bar = -1
    last_time = -1
    remaining = ZERO
    gap_seen = False
    outcome_box: list[Outcome] = []
    time_triggered = False
    cur_pos = rec_lo - 1

    def finish(work: _FastWorking, now: int, cash: Decimal) -> None:
        nonlocal time_triggered
        time_triggered = work.time_triggered
        outcome = work.outcome(scenario, now, cash)
        if (
            gap_seen
            or work.reason == "GAP"
            or index.has_mark_gap_overlap(decision_ms, now)
            or index.has_unpriceable_funding(decision_ms, now)
        ):
            outcome = outcome.unknown("SOURCE_GAP")
        outcome_box.append(outcome)

    def record_stream():
        nonlocal remaining, last_bar, cur_pos
        for pos in range(rec_lo, rec_hi):
            cur_pos = pos
            row = records[pos]
            if pos == last_pos and not row.terminal:
                row = replace(row, terminal=True, allow_decision=False)
            idx = bar_index_by_pos[pos]
            if idx != last_bar:
                last_bar = idx
                remaining = bar_budget_by_pos[pos]
            if row.value.capacity > remaining:
                row = replace(row, value=replace(row.value, capacity=remaining))
            yield row

    def policy(row: life.Record, state: life.State):
        nonlocal current, closing, waiting_episode, gap_seen
        b = context_by_pos[cur_pos]
        if b is None:
            b = index.bundle.context_by_source[row.source]
        now = row.available_ms
        if now != b.available_ms or not b.close_ms <= now <= b.close_ms + lag_ms:
            raise ResearchError("Unbounded decision latency")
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
        if waiting_episode is not None and now == decision_ms:
            ep = waiting_episode
            waiting_episode = None
            if current is None and not state.orders and not state.quantity:
                current = _FastWorking(ep, plan, state.cash, state.nav * risk_fraction, execution)
                actions = current.act(b, state, path)
                if current.activation is None and current.reason:
                    finish(current, now, state.cash)
                    current = None
        return actions

    def reduce(step: life.Step) -> None:
        nonlocal previous, last_time, remaining, current, closing, waiting_episode
        row, state = step.record, step.state
        now = row.available_ms
        postings = step.postings
        if len(postings) > 1 or (postings and postings[0].phase != "MARK"):
            for p in postings:
                if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED"):
                    remaining = max(ZERO, remaining - abs(p.delta))
        if row.allow_decision and waiting_episode is not None and now == decision_ms:
            waiting_episode = None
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
                    outcome_box[-1] = outcome_box[-1].unknown("UNRESOLVED_TERMINAL")
                current = None
        previous, last_time = state, now
        if (
            allow_early_exit
            and outcome_box
            and current is None
            and closing is None
            and waiting_episode is None
        ):
            raise _LabelComplete

    try:
        endpoints = life.replay(
            record_stream(),
            policy,
            cash=DEFAULT_INITIAL_CASH,
            terms=path.terms,
            execution=execution,
            funding_times=index.funding_times[f_lo:f_hi],
            scenario=path.priority,
            on_step=reduce,
        )
    except _LabelComplete:
        return outcome_box[0], time_triggered

    if waiting_episode is not None and not endpoints[-1].state.insolvent:
        raise ResearchError("Missing decision on tape")
    return outcome_box[0], time_triggered


def _label_one_origin(
    index: TapeIndex,
    e: Episode,
    path: Path,
    scenario: str,
    execution: life.Execution,
) -> Label:
    """Compute one exact 5-plan paired ``Label`` using window reuse and plan deduplication."""
    _validate_episode(e, path)
    bound = path.bound(e)
    rec_lo, rec_hi, f_lo, f_hi = index.window_bounds(e.state.decision_ms, bound)
    allow_early = index.can_early_exit_window(path.terms, rec_lo, rec_hi, f_lo, f_hi)

    flat_out = _flat_fast(e, scenario, path.config.risk_fraction)
    imm12, imm12_time = _replay_single_label_plan(
        index,
        e,
        PLANS["IMMEDIATE_12H"],
        path,
        scenario,
        execution,
        rec_lo,
        rec_hi,
        f_lo,
        f_hi,
        bound,
        allow_early,
    )
    if not imm12_time:
        imm24 = replace(imm12, plan_id="IMMEDIATE_24H")
    else:
        imm24, _ = _replay_single_label_plan(
            index,
            e,
            PLANS["IMMEDIATE_24H"],
            path,
            scenario,
            execution,
            rec_lo,
            rec_hi,
            f_lo,
            f_hi,
            bound,
            allow_early,
        )

    if e.resolution == "CONFIRMED" and e.resolved_ms == e.state.decision_ms:
        spot12 = replace(imm12, plan_id="SPOT_CONFIRM_12H")
        spot24 = replace(imm24, plan_id="SPOT_CONFIRM_24H")
    else:
        spot12, spot12_time = _replay_single_label_plan(
            index,
            e,
            PLANS["SPOT_CONFIRM_12H"],
            path,
            scenario,
            execution,
            rec_lo,
            rec_hi,
            f_lo,
            f_hi,
            bound,
            allow_early,
        )
        if not spot12_time:
            spot24 = replace(spot12, plan_id="SPOT_CONFIRM_24H")
        else:
            spot24, _ = _replay_single_label_plan(
                index,
                e,
                PLANS["SPOT_CONFIRM_24H"],
                path,
                scenario,
                execution,
                rec_lo,
                rec_hi,
                f_lo,
                f_hi,
                bound,
                allow_early,
            )

    outcomes = (flat_out, imm12, imm24, spot12, spot24)
    reason = next((v.unsupported_reason for v in outcomes if v.unsupported_reason), None)
    return Label(e.state, outcomes, None if reason else bound, reason)


# ---------------------------------------------------------------------------
# Fork-Shared Zero-Copy Worker Pool for Bounded Multi-Worker Label Generation
# ---------------------------------------------------------------------------

_FORK_INDEX: TapeIndex | None = None
_FORK_EPISODES: Sequence[Episode] = ()
_FORK_PATH: Path | None = None
_FORK_SCENARIO: str = ""
_FORK_EXECUTION: life.Execution | None = None
_FORK_SCENARIOS_BY_ID: dict[str, tuple[Path, str, life.Execution]] = {}


def _worker_init_single_thread() -> None:
    for key, val in _SINGLE_THREAD_ENV:
        os.environ[key] = val


def _worker_chunk_single_path(
    span: tuple[int, int],
) -> tuple[int, list[tuple[tuple[Outcome, ...], int | None, str | None]]]:
    lo, hi = span
    idx = _FORK_INDEX
    episodes = _FORK_EPISODES
    path = _FORK_PATH
    scenario = _FORK_SCENARIO
    execution = _FORK_EXECUTION
    assert idx is not None and path is not None and execution is not None
    rows: list[tuple[tuple[Outcome, ...], int | None, str | None]] = []
    for k in range(lo, hi):
        lbl = _label_one_origin(idx, episodes[k], path, scenario, execution)
        rows.append((lbl.outcomes, lbl.max_maturity_ms, lbl.exclusion))
    return lo, rows


def labels_fast(
    bundle: BarReplayBundle,
    episodes: Iterable[Episode],
    path: Path,
    *,
    index: TapeIndex | None = None,
    workers: int = 1,
    chunk_size: int = 64,
) -> Iterator[Label]:
    """Drop-in accelerated H12 paired-label generator with exact Decimal parity.

    Args:
        bundle: Prebuilt ``BarReplayBundle``.
        episodes: Sequence/iterable of ``Episode`` objects (entries with ``state is None`` skipped).
        path: Execution ``Path``.
        index: Optional pre-built ``TapeIndex`` (reused across scenarios sharing ``bundle``).
        workers: Number of worker processes (``1`` runs in-process; ``>1`` uses Linux COW fork pool).
        chunk_size: Bounded number of origins per worker task (preserves exact input order).
    """
    if type(workers) is not int or workers < 1:
        raise ResearchError("workers must be a positive integer")
    if type(chunk_size) is not int or chunk_size < 1:
        raise ResearchError("chunk_size must be a positive integer")

    _validate_bundle_path(bundle, path)
    idx = index if index is not None else prepare_tape_index(bundle, terms=path.terms)
    if idx.bundle is not bundle:
        raise ResearchError("TapeIndex does not match bundle")
    idx.validation_for_terms(path.terms)
    scenario = _cached_scenario_id(path)
    execution = _cached_execution(path.cost)

    if workers == 1:
        for e in episodes:
            if e.state is None:
                continue
            yield _label_one_origin(idx, e, path, scenario, execution)
        return

    eligible = [e for e in episodes if e.state is not None]
    if not eligible:
        return
    if len(eligible) == 1:
        yield _label_one_origin(idx, eligible[0], path, scenario, execution)
        return

    eff_chunk = min(chunk_size, max(1, (len(eligible) + workers - 1) // workers))
    spans = [(k, min(len(eligible), k + eff_chunk)) for k in range(0, len(eligible), eff_chunk)]
    eff_workers = min(workers, len(spans))

    global _FORK_INDEX, _FORK_EPISODES, _FORK_PATH, _FORK_SCENARIO, _FORK_EXECUTION
    _FORK_INDEX = idx
    _FORK_EPISODES = eligible
    _FORK_PATH = path
    _FORK_SCENARIO = scenario
    _FORK_EXECUTION = execution
    gc.collect()
    gc.freeze()
    try:
        ctx = multiprocessing.get_context("fork")
        with ctx.Pool(processes=eff_workers, initializer=_worker_init_single_thread) as pool:
            for lo, rows in pool.imap(_worker_chunk_single_path, spans, chunksize=1):
                for offset, (outcomes, max_mat, excl) in enumerate(rows):
                    yield Label(eligible[lo + offset].state, outcomes, max_mat, excl)
    finally:
        gc.unfreeze()
        _FORK_INDEX = None
        _FORK_EPISODES = ()
        _FORK_PATH = None
        _FORK_SCENARIO = ""
        _FORK_EXECUTION = None


def _priority_group_key(path: Path) -> tuple[Any, ...]:
    """Key identifying paths that differ ONLY in ``path.priority``."""
    return (
        path.terms,
        path.probes,
        path.cost,
        path.config,
        path.filters,
        path.ttl_bars,
        path.residual_bars,
        path.lag_ms,
        path.mode,
    )


def _relabel_scenario_id(lbl: Label, scenario_id: str) -> Label:
    return Label(
        lbl.state,
        tuple(replace(o, scenario_id=scenario_id) for o in lbl.outcomes),
        lbl.max_maturity_ms,
        lbl.exclusion,
    )


_FORK_PRIMARY_SCENS: tuple[str, ...] = ()
_FORK_SECONDARY_SPECS: tuple[tuple[str, str], ...] = ()


def _worker_chronological_shard(
    span: tuple[int, int],
) -> tuple[
    int,
    dict[str, list[tuple[tuple[Outcome, ...], int | None, str | None]]],
    dict[str, list[tuple[int, tuple[Outcome, ...], int | None, str | None]]],
]:
    """Process one contiguous chronological origin slice across all probe-group scenarios.

    Keeping each worker strictly inside its own chronological sub-range minimizes
    CPython ob_refcnt Copy-on-Write page faults on the shared parent BarReplayBundle.
    """
    lo, hi = span
    idx = _FORK_INDEX
    episodes = _FORK_EPISODES
    assert idx is not None

    primary_out: dict[str, list[tuple[tuple[Outcome, ...], int | None, str | None]]] = {}
    for scen in _FORK_PRIMARY_SCENS:
        path, scen_id, execution = _FORK_SCENARIOS_BY_ID[scen]
        rows: list[tuple[tuple[Outcome, ...], int | None, str | None]] = []
        for k in range(lo, hi):
            lbl = _label_one_origin(idx, episodes[k], path, scen_id, execution)
            rows.append((lbl.outcomes, lbl.max_maturity_ms, lbl.exclusion))
        primary_out[scen] = rows

    sec_out: dict[str, list[tuple[int, tuple[Outcome, ...], int | None, str | None]]] = {}
    for sec_scen, _prim_scen in _FORK_SECONDARY_SPECS:
        sec_path, scen_id, execution = _FORK_SCENARIOS_BY_ID[sec_scen]
        overrides: list[tuple[int, tuple[Outcome, ...], int | None, str | None]] = []
        for k in range(lo, hi):
            e = episodes[k]
            rec_lo, rec_hi, _f_lo, _f_hi = idx.window_bounds(e.state.decision_ms, sec_path.bound(e))
            if idx.has_unknown_sequence(rec_lo, rec_hi):
                lbl = _label_one_origin(idx, e, sec_path, scen_id, execution)
                overrides.append((k, lbl.outcomes, lbl.max_maturity_ms, lbl.exclusion))
        sec_out[sec_scen] = overrides

    return lo, primary_out, sec_out


def labels_for_scenarios(
    bundles_by_probe: Mapping[str, BarReplayBundle],
    episodes: Sequence[Episode],
    paths: Sequence[Path],
    *,
    indexes_by_probe: Mapping[str, TapeIndex] | None = None,
    workers: int = 1,
    chunk_size: int = 64,
) -> dict[str, tuple[Label, ...]]:
    """Generate immutable per-origin labels once per scenario for cross-fold reuse.

    Groups scenarios by ``path.probes`` (e.g., 8 scenarios on ``LOW_THEN_HIGH`` and
    8 on ``HIGH_THEN_LOW``), shares one ``TapeIndex`` and one COW fork pool per probe
    bundle, shards origins chronologically across workers to avoid overlapping COW
    page faults, exploits exact ``PROTECTIVE_FIRST`` / ``FUNDING_FIRST`` equivalence
    on origins without ``sequence == 'UNKNOWN'`` collisions, and returns
    ``{path.scenario_id: tuple[Label, ...]}`` in deterministic order.
    """
    if type(workers) is not int or workers < 1:
        raise ResearchError("workers must be a positive integer")
    if type(chunk_size) is not int or chunk_size < 1:
        raise ResearchError("chunk_size must be a positive integer")

    eligible = [e for e in episodes if e.state is not None]
    by_probe: dict[str, list[Path]] = defaultdict(list)
    for path in paths:
        if path.probes not in bundles_by_probe:
            raise ResearchError(f"Missing bundle for probe order {path.probes!r}")
        _validate_bundle_path(bundles_by_probe[path.probes], path)
        by_probe[path.probes].append(path)

    out: dict[str, tuple[Label, ...]] = {}
    if not eligible:
        for path in paths:
            out[_cached_scenario_id(path)] = ()
        return out

    n_elig = len(eligible)
    for probe, group_paths in by_probe.items():
        bundle = bundles_by_probe[probe]
        if indexes_by_probe is not None and probe in indexes_by_probe:
            idx = indexes_by_probe[probe]
            if idx.bundle is not bundle:
                raise ResearchError("TapeIndex does not match bundle")
        else:
            idx = prepare_tape_index(bundle)
        for path in group_paths:
            idx.validation_for_terms(path.terms)

        # Deduplicate paths within the same probe that differ ONLY in priority:
        # for origins whose window [rec_lo, rec_hi) has ZERO 'UNKNOWN' collision
        # records, PROTECTIVE_FIRST and FUNDING_FIRST are mathematically identical
        # up to Outcome.scenario_id.
        primary_by_key: dict[tuple[Any, ...], Path] = {}
        secondary_pairs: list[tuple[Path, Path]] = []
        seen_scen: set[str] = set()
        for path in group_paths:
            scen = _cached_scenario_id(path)
            if scen in seen_scen:
                continue
            seen_scen.add(scen)
            pkey = _priority_group_key(path)
            if pkey not in primary_by_key:
                primary_by_key[pkey] = path
            else:
                secondary_pairs.append((path, primary_by_key[pkey]))

        primary_paths = list(primary_by_key.values())

        if workers == 1 or n_elig == 1:
            for path in primary_paths:
                scen = _cached_scenario_id(path)
                exe = _cached_execution(path.cost)
                out[scen] = tuple(_label_one_origin(idx, e, path, scen, exe) for e in eligible)
            for sec_path, prim_path in secondary_pairs:
                sec_scen = _cached_scenario_id(sec_path)
                prim_scen = _cached_scenario_id(prim_path)
                exe = _cached_execution(sec_path.cost)
                prim_labels = out[prim_scen]
                sec_list = [_relabel_scenario_id(lbl, sec_scen) for lbl in prim_labels]
                for k, e in enumerate(eligible):
                    rec_lo, rec_hi, _f_lo, _f_hi = idx.window_bounds(
                        e.state.decision_ms, sec_path.bound(e)
                    )
                    if idx.has_unknown_sequence(rec_lo, rec_hi):
                        sec_list[k] = _label_one_origin(idx, e, sec_path, sec_scen, exe)
                out[sec_scen] = tuple(sec_list)
            continue

        # Multi-worker: partition origins into contiguous chronological shards (1 per worker)
        # so each worker touches a disjoint slice of the tape -> minimal COW RSS!
        eff_workers = min(workers, n_elig)
        base_size, rem = divmod(n_elig, eff_workers)
        shards: list[tuple[int, int]] = []
        cursor = 0
        for w_idx in range(eff_workers):
            sz = base_size + (1 if w_idx < rem else 0)
            shards.append((cursor, cursor + sz))
            cursor += sz

        scen_map: dict[str, tuple[Path, str, life.Execution]] = {}
        primary_scens: list[str] = []
        for path in primary_paths:
            scen = _cached_scenario_id(path)
            primary_scens.append(scen)
            scen_map[scen] = (path, scen, _cached_execution(path.cost))

        sec_specs: list[tuple[str, str]] = []
        for sec_path, prim_path in secondary_pairs:
            sec_scen = _cached_scenario_id(sec_path)
            prim_scen = _cached_scenario_id(prim_path)
            sec_specs.append((sec_scen, prim_scen))
            scen_map[sec_scen] = (sec_path, sec_scen, _cached_execution(sec_path.cost))

        assembled: dict[str, list[Label | None]] = {s: [None] * n_elig for s in primary_scens}
        sec_overrides: dict[str, dict[int, Label]] = {s: {} for s, _ in sec_specs}

        global _FORK_INDEX, _FORK_EPISODES, _FORK_SCENARIOS_BY_ID
        global _FORK_PRIMARY_SCENS, _FORK_SECONDARY_SPECS
        _FORK_INDEX = idx
        _FORK_EPISODES = eligible
        _FORK_SCENARIOS_BY_ID = scen_map
        _FORK_PRIMARY_SCENS = tuple(primary_scens)
        _FORK_SECONDARY_SPECS = tuple(sec_specs)
        gc.collect()
        gc.freeze()
        try:
            ctx = multiprocessing.get_context("fork")
            with ctx.Pool(processes=eff_workers, initializer=_worker_init_single_thread) as pool:
                for lo, prim_dict, sec_dict in pool.imap_unordered(
                    _worker_chronological_shard, shards, chunksize=1
                ):
                    for scen, rows in prim_dict.items():
                        dest = assembled[scen]
                        for offset, (outcomes, max_mat, excl) in enumerate(rows):
                            dest[lo + offset] = Label(
                                eligible[lo + offset].state, outcomes, max_mat, excl
                            )
                    for sec_scen, ov_rows in sec_dict.items():
                        ov = sec_overrides[sec_scen]
                        for k, outcomes, max_mat, excl in ov_rows:
                            ov[k] = Label(eligible[k].state, outcomes, max_mat, excl)
        finally:
            gc.unfreeze()
            _FORK_INDEX = None
            _FORK_EPISODES = ()
            _FORK_SCENARIOS_BY_ID = {}
            _FORK_PRIMARY_SCENS = ()
            _FORK_SECONDARY_SPECS = ()

        for scen in primary_scens:
            out[scen] = tuple(lbl for lbl in assembled[scen] if lbl is not None)

        for sec_scen, prim_scen in sec_specs:
            prim_labels = out[prim_scen]
            ov = sec_overrides[sec_scen]
            if not ov:
                out[sec_scen] = tuple(_relabel_scenario_id(lbl, sec_scen) for lbl in prim_labels)
            else:
                out[sec_scen] = tuple(
                    ov[k] if k in ov else _relabel_scenario_id(lbl, sec_scen)
                    for k, lbl in enumerate(prim_labels)
                )

    return out


@exact
def account_fast(
    bundle: BarReplayBundle,
    episodes: Iterable[Episode],
    path: Path,
    choose,
    *,
    index: TapeIndex | None = None,
    name: str = "policy",
    chunks=None,
    observe=None,
    _label: bool = False,
) -> Account:
    """Strictly sequential accelerated ``account()`` using ``TapeIndex`` (never splits state)."""
    _validate_bundle_path(bundle, path)
    if index is not None and index.bundle is not bundle:
        raise ResearchError("TapeIndex does not match bundle")
    scenario = _cached_scenario_id(path)
    execution = _cached_execution(path.cost)
    risk_fraction = path.config.risk_fraction
    lag_ms = path.lag_ms

    scheduled: dict[int, list[Episode]] = defaultdict(list)
    lookup: dict[str, Episode] = {}
    for e in episodes:
        if e.state is None:
            continue
        if e.episode_id in lookup:
            raise ResearchError("Duplicate or mixed origin")
        _validate_episode(e, path)
        lookup[e.episode_id] = e
        scheduled[e.state.decision_ms].append(e)
    for batch in scheduled.values():
        batch.sort(key=lambda e: (e.origin_ms, e.episode_id))

    choices: dict[str, str] = {}
    displaced: list[str] = []
    results: dict[str, Outcome] = {}
    daily: dict[int, Decimal] = {}
    current: _FastWorking | None = None
    previous: life.State | None = None
    closing: tuple[_FastWorking, life.State] | None = None
    last_bar = -1
    last_time = -1
    remaining = ZERO
    dd = ZERO
    peak = DEFAULT_INITIAL_CASH
    min_nav_since_peak = DEFAULT_INITIAL_CASH
    problem: str | None = None
    gaps: set[str] = set()
    cur_pos = -1

    # Gap/unpriceable check helpers (O(log G) with TapeIndex, exact fallback without).
    if index is not None:
        has_gap = index.has_mark_gap_overlap
        has_uft = index.has_unpriceable_funding
        bar_index_by_pos = index.bar_index_by_pos
        bar_budget_by_pos = index.bar_budget_by_pos
        context_by_pos = index.context_by_pos
    else:
        mark_gaps = bundle.mark_gap_windows
        uft_times = bundle.unpriceable_funding_times
        src_to_bar = bundle.source_to_bar_index
        bar_budgets = bundle.bar_budgets_by_index
        ctx_map = bundle.context_by_source

        def has_gap(start: int, now: int) -> bool:
            return any(a <= now and b >= start for a, b in mark_gaps)

        def has_uft(start: int, now: int) -> bool:
            return any(start <= t <= now for t in uft_times)

    def finish(work: _FastWorking, now: int, cash: Decimal) -> None:
        nonlocal problem
        outcome = work.outcome(scenario, now, cash)
        e = work.episode
        start = e.state.decision_ms
        if (
            e.episode_id in gaps
            or work.reason == "GAP"
            or has_gap(start, now)
            or has_uft(start, now)
        ):
            problem = "SOURCE_GAP"
            outcome = outcome.unknown(problem)
        results[e.episode_id] = outcome

    def records_stream():
        nonlocal remaining, last_bar, cur_pos
        rec_pos = 0
        all_records = bundle.records
        n_total = len(all_records)
        use_index = index is not None
        for chunk in chunks if chunks is not None else (all_records,):
            for row in chunk:
                if chunks is not None and (rec_pos >= n_total or row != all_records[rec_pos]):
                    raise ResearchError("Chunks must partition one tape")
                cur_pos = rec_pos
                if use_index:
                    idx_bar = bar_index_by_pos[rec_pos]
                    if idx_bar != last_bar:
                        last_bar = idx_bar
                        remaining = bar_budget_by_pos[rec_pos]
                else:
                    idx_bar = src_to_bar[row.source]
                    if idx_bar != last_bar:
                        last_bar = idx_bar
                        remaining = bar_budgets[idx_bar]
                rec_pos += 1
                if row.value.capacity > remaining:
                    row = replace(row, value=replace(row.value, capacity=remaining))
                yield row

    def policy(row: life.Record, state: life.State):
        nonlocal current, closing
        if index is not None:
            b = context_by_pos[cur_pos]
            if b is None:
                b = bundle.context_by_source[row.source]
        else:
            b = ctx_map[row.source]
        now = row.available_ms
        if now != b.available_ms or not b.close_ms <= now <= b.close_ms + lag_ms:
            raise ResearchError("Unbounded decision latency")
        actions = ()
        if current is not None and b.gap_before:
            gaps.add(current.episode.episode_id)
        if current is not None:
            if current.activation is not None and not state.quantity and not state.orders:
                closing, current = (current, state), None
            else:
                actions = current.act(b, state, path)
                if current.activation is None and current.reason:
                    finish(current, now, state.cash)
                    current = None
        if scheduled and now in scheduled:
            for e in scheduled.pop(now):
                key = e.episode_id
                plan = PLANS[choose(e.state, scenario)]
                choices[key] = plan.plan_id
                if plan.plan_id == "FLAT":
                    results[key] = _Working(e, plan, state.cash, state.nav * risk_fraction).outcome(
                        scenario, now, state.cash, "FLAT"
                    )
                elif current is not None or state.orders or state.quantity:
                    displaced.append(key)
                else:
                    current = _FastWorking(
                        e, plan, state.cash, state.nav * risk_fraction, execution
                    )
                    actions = current.act(b, state, path)
                    if current.activation is None and current.reason:
                        finish(current, now, state.cash)
                        current = None
        return actions

    def reduce(step: life.Step) -> None:
        nonlocal \
            previous, \
            last_time, \
            remaining, \
            current, \
            closing, \
            peak, \
            min_nav_since_peak, \
            dd, \
            problem
        row, state = step.record, step.state
        now = row.available_ms
        if observe is not None:
            observe(step)
        postings = step.postings
        if _label:
            if len(postings) > 1 or (postings and postings[0].phase != "MARK"):
                for p in postings:
                    if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED"):
                        remaining = max(ZERO, remaining - abs(p.delta))
        else:
            for p in postings:
                if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED"):
                    remaining = max(ZERO, remaining - abs(p.delta))
                nav = p.nav
                if nav > peak:
                    peak = nav
                    min_nav_since_peak = nav
                elif nav < min_nav_since_peak:
                    min_nav_since_peak = nav
                    cur_dd = 1 - nav / peak
                    dd = max(dd, cur_dd)
            daily[now // DAY] = state.nav
        if row.allow_decision and scheduled and now in scheduled:
            for e in scheduled.pop(now):
                plan = PLANS[choose(e.state, scenario)]
                choices[e.episode_id] = plan.plan_id
                if plan.plan_id == "FLAT":
                    results[e.episode_id] = _Working(
                        e, plan, state.cash, state.nav * risk_fraction
                    ).outcome(scenario, now, state.cash, "FLAT")
                else:
                    displaced.append(e.episode_id)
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
            prefix = work.episode.episode_id + ":"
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
            key = work.episode.episode_id
            if work.activation is not None:
                work.book(step, previous or state)
            if (
                row.terminal
                or state.insolvent
                or (work.activation is not None and not state.quantity and not state.orders)
            ):
                unresolved = _label and (row.terminal or now > path.bound(work.episode))
                if row.terminal and not _label and work.activation is None:
                    if (
                        work.plan.entry == "SPOT_CONFIRM"
                        and not previous.orders
                        and not previous.quantity
                        and not work.filled
                        and state.cash == work.cash
                    ):
                        work.reason = "TRUNCATED_WAIT"
                    else:
                        unresolved = True
                finish(work, now, state.cash)
                if unresolved:
                    problem = "UNRESOLVED_TERMINAL"
                    results[key] = results[key].unknown(problem)
                current = None
        previous, last_time = state, now

    endpoints = life.replay(
        records_stream(),
        policy,
        cash=DEFAULT_INITIAL_CASH,
        terms=path.terms,
        execution=execution,
        funding_times=bundle.funding_times,
        scenario=path.priority,
        on_step=reduce,
    )
    if scheduled and not endpoints[-1].state.insolvent:
        raise ResearchError("Missing decision on tape")
    start = endpoints[0].record.time_ms
    if _label:
        return Account(choices, tuple(displaced), results, {})
    trades = [
        s2_report.Trade(
            lookup[k].state.decision_ms,
            lookup[k].side,
            v.plan_id,
            v.net_usdt,
            v.planned_risk,
            v.filled_risk,
            v.holding_ms,
            v.first_fill_ms,
        )
        for k, v in results.items()
        if v.filled_qty
    ]

    def total(field: str) -> Decimal:
        return sum((getattr(v, field) or ZERO for v in results.values()), ZERO)

    if not problem and total("net_usdt") != previous.nav - DEFAULT_INITIAL_CASH:
        raise ResearchError("Unreconciled account")
    report = s2_report.summary(
        "H12",
        "ETHUSDT",
        name,
        scenario,
        start,
        last_time + 1,
        previous.nav,
        daily,
        trades,
        dd,
        total("fees"),
        total("impact"),
        total("funding"),
        total("capital_time"),
        dict(Counter(v.status for v in results.values()), displaced=len(displaced)),
        unsupported=problem,
        peak_risk=max((v.peak_risk or ZERO for v in results.values()), default=ZERO),
    )
    return Account(choices, tuple(displaced), results, report)


__all__ = [
    "TapeIndex",
    "account_fast",
    "labels_fast",
    "labels_for_scenarios",
    "prepare_tape_index",
]
