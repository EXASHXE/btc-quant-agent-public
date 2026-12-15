"""Offline A taker plans. One lifecycle account per policy and execution path."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from functools import lru_cache
from types import MappingProxyType

from .._common import DAY, ZERO, ResearchError, digest, encode, exact
from . import lifecycle as life
from . import s2_report
from .market import InstrumentFilterSchedule
from .replay_adapter import (
    BASE_PROXY_COST,
    BarReplayBundle,
    ExecutionCostSpec,
    apply_effective_order_filter,
    plan_target_transition,
)
from .s2_bar_studies import DEFAULT_INITIAL_CASH, EthRecoveryConfig
from .s2_h12_states import BAR, SCHEMA, Episode, State


@lru_cache(maxsize=256)
def _path_scenario_id(path: Path) -> str:
    return digest(path)


@lru_cache(maxsize=64)
def _execution_for_cost(cost: ExecutionCostSpec) -> life.Execution:
    return cost.to_lifecycle_execution()


@dataclass(frozen=True)
class Plan:
    plan_id: str
    entry: str
    duration_bars: int
    bracket: str = "A_STOP_CLOSE_TARGET"
    size: str = "A_RISK_LEVERAGE"


PLANS = MappingProxyType(
    {
        "FLAT": Plan("FLAT", "NONE", 0, "NONE", "NONE"),
        **{
            f"{entry}_{h}H": Plan(f"{entry}_{h}H", entry, h * 12)
            for entry in ("IMMEDIATE", "SPOT_CONFIRM")
            for h in (12, 24)
        },
    }
)


@dataclass(frozen=True)
class Path:
    terms: life.Terms
    priority: life.Scenario
    probes: str
    cost: ExecutionCostSpec = BASE_PROXY_COST
    config: EthRecoveryConfig = field(default_factory=EthRecoveryConfig)
    filters: InstrumentFilterSchedule | None = None
    ttl_bars: int = 1
    residual_bars: int = 2
    lag_ms: int = 0
    mode: str = "NEXT_OPEN_OR_CLOSE"

    def __post_init__(self):
        if (
            self.priority not in ("PROTECTIVE_FIRST", "FUNDING_FIRST")
            or self.probes not in ("LOW_THEN_HIGH", "HIGH_THEN_LOW")
            or self.mode not in ("NEXT_OPEN_OR_CLOSE", "CLOSE_ONLY")
            or any(type(v) is not int for v in (self.ttl_bars, self.residual_bars, self.lag_ms))
            or min(self.ttl_bars, self.residual_bars) < 1
            or not 0 <= self.lag_ms < BAR
            or self.config.exit_on_spot_acceptance_loss
            or (self.filters and self.filters.instrument != "ETHUSDT")
        ):
            raise ResearchError("Invalid A execution path")

    @property
    def scenario_id(self):
        try:
            return _path_scenario_id(self)
        except TypeError:
            return digest(self)

    def bound(self, e):
        # Latest setup close, decision lag, entry activation, TTL rounded up to
        # a decision, cancel race, longest hold, exit lag/activation and residual.
        return (
            e.expiry_ms
            + 2 * self.lag_ms
            + 2 * self.terms.activation_ms
            + self.terms.cancel_ms
            + (self.ttl_bars + 1 + 288 + self.residual_bars) * BAR
        )


@dataclass(frozen=True, slots=True)
class Outcome:
    plan_id: str
    scenario_id: str
    status: str
    feasible: bool | None
    activation_ms: int | None
    expiry_ms: int
    maturity_ms: int | None
    exit_reason: str
    missing: tuple[str, ...]
    budget: Decimal
    planned_qty: Decimal | None = ZERO
    filled_qty: Decimal | None = ZERO
    planned_risk: Decimal | None = ZERO
    filled_risk: Decimal | None = ZERO
    peak_risk: Decimal | None = ZERO
    fees: Decimal | None = ZERO
    impact: Decimal | None = ZERO
    funding: Decimal | None = ZERO
    net_usdt: Decimal | None = ZERO
    net_r: Decimal | None = ZERO
    capital_time: Decimal | None = ZERO
    adverse_excursion: Decimal | None = ZERO
    holding_ms: int | None = 0
    first_fill_ms: int | None = None
    entry_ref: Decimal | None = None
    stop: Decimal | None = None
    cancel_requested_ms: int | None = None
    unsupported_reason: str | None = None

    def serialize(self):
        return encode(
            {"schema": SCHEMA, "plan": PLANS[self.plan_id], "outcome": self}, domain_canonical=True
        )

    def unknown(self, reason):
        return replace(
            self,
            status="UNSUPPORTED",
            feasible=None,
            maturity_ms=None,
            unsupported_reason=reason,
            net_usdt=None,
            net_r=None,
            planned_qty=None,
            filled_qty=None,
            planned_risk=None,
            filled_risk=None,
            peak_risk=None,
            fees=None,
            impact=None,
            funding=None,
            capital_time=None,
            adverse_excursion=None,
            holding_ms=None,
        )


@dataclass(frozen=True)
class Label:
    state: State
    outcomes: tuple[Outcome, ...]
    max_maturity_ms: int | None
    exclusion: str | None


def _order(b, e, path, nav, execution=None):
    def filtered(qty):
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
    exe = _execution_for_cost(path.cost) if execution is None else execution
    quote, _ = exe.quote(b.perp_close, e.side)
    if (b.mark_close - stop) * e.side <= 0 or quote == stop:
        return stop, ZERO
    return filtered(
        min(
            nav * path.config.risk_fraction / abs(quote - stop),
            nav * path.config.max_leverage / b.mark_close,
        )
    )


@dataclass
class _Working:
    episode: Episode
    plan: Plan
    cash: Decimal
    budget: Decimal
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

    def act(self, b, account, path):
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
            self.stop, self.qty = _order(b, e, path, account.nav)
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
            # A close fill cannot consume its own completed bar.
            if self.first is not None and self.first < b.close_ms:
                self.held += 1
            if not self.reason:
                if (b.perp_close - self.ref) * e.side >= path.config.target_r * abs(
                    self.ref - self.stop
                ):
                    self.reason = "TARGET"
                elif self.held >= self.plan.duration_bars:
                    self.reason = "TIME"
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

    def book(self, step, previous):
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

    def outcome(self, scenario, now, cash, reason=None):
        e = self.episode
        reason = reason or self.reason
        net = cash - self.cash
        if net != self.gross - self.fees - self.impact + self.funding:
            raise ResearchError("Unreconciled episode cash")
        status = (
            "FLAT"
            if self.plan.plan_id == "FLAT"
            else "NONFILL"
            if not self.filled
            else "PARTIAL"
            if self.filled < self.qty
            else "FILLED"
        )
        # Extension missingness belongs to State and must never change a label.
        missing = tuple(sorted(k for k, v in e.state.missing_flags.items() if v and "." not in k))
        return Outcome(
            self.plan.plan_id,
            scenario,
            status,
            reason not in ("FILTER", "REJECTED"),
            self.activation,
            e.expiry_ms,
            now,
            reason,
            missing,
            self.budget,
            self.qty,
            self.filled,
            self.planned_risk,
            self.filled_risk,
            self.peak,
            self.fees,
            self.impact,
            self.funding,
            net,
            net / self.planned_risk if self.planned_risk else ZERO,
            self.capital,
            self.adverse,
            now - self.first if self.first is not None else 0,
            self.first,
            self.ref,
            self.stop,
            self.cancel,
        )


@dataclass(frozen=True)
class Account:
    choices: dict[str, str]
    displaced: tuple[str, ...]
    outcomes: dict[str, Outcome]
    report: dict


@exact
def account(
    bundle: BarReplayBundle,
    episodes,
    path: Path,
    choose,
    *,
    name="policy",
    chunks=None,
    observe=None,
    _label=False,
):
    """choose(State, scenario_id) -> plan_id. Chunks partition one projected tape,
    without intermediate terminals. The callback may roll fits at decision times.
    """
    if (
        bundle.instrument != "ETHUSDT"
        or bundle.frame_ms != BAR
        or bundle.intrabar_probe_order != path.probes
        or bundle.bar_execution_mode != path.mode
        or bundle.observation_lag_ms != path.lag_ms
        or bundle.capacity_budget_mode != "SHARED_CONSERVATIVE_BAR_BUDGET"
    ):
        raise ResearchError("Mixed execution path")
    scenario = path.scenario_id
    scheduled = defaultdict(list)
    lookup = {}
    for e in episodes:
        if e.state is None:
            continue
        if e.episode_id in lookup or (e.episode_id, e.origin_ms, e.episode_group) != (
            e.state.episode_id,
            e.state.origin_ms,
            e.state.episode_group,
        ):
            raise ResearchError("Duplicate or mixed origin")
        lookup[e.episode_id] = e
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
        scheduled[e.state.decision_ms].append(e)
    # Population emits in resolution order. Never use future gate timing to
    # prioritize simultaneous decisions competing for the same account.
    for batch in scheduled.values():
        batch.sort(key=lambda e: (e.origin_ms, e.episode_id))
    choices, displaced, results, daily = {}, [], {}, {}
    current = previous = closing = None
    last_bar = last_time = -1
    remaining = dd = ZERO
    peak = min_nav_since_peak = DEFAULT_INITIAL_CASH
    problem = None
    gaps = set()
    execution = _execution_for_cost(path.cost)
    src_to_bar = bundle.source_to_bar_index
    bar_budgets = bundle.bar_budgets_by_index
    ctx_map = bundle.context_by_source
    risk_fraction = path.config.risk_fraction
    lag_ms = path.lag_ms

    def finish(work, now, cash):
        nonlocal problem
        outcome = work.outcome(scenario, now, cash)
        e = work.episode
        start = e.state.decision_ms
        if (
            e.episode_id in gaps
            or work.reason == "GAP"
            or any(a <= now and b >= start for a, b in bundle.mark_gap_windows)
            or any(start <= t <= now for t in bundle.unpriceable_funding_times)
        ):
            problem = "SOURCE_GAP"
            outcome = outcome.unknown(problem)
        results[e.episode_id] = outcome

    def records():
        nonlocal remaining, last_bar
        index = 0
        all_records = bundle.records
        n_total = len(all_records)
        for chunk in chunks if chunks is not None else (all_records,):
            for row in chunk:
                if chunks is not None and (index >= n_total or row != all_records[index]):
                    raise ResearchError("Chunks must partition one tape")
                index += 1
                idx = src_to_bar[row.source]
                if idx != last_bar:
                    last_bar = idx
                    remaining = bar_budgets[idx]
                if row.value.capacity > remaining:
                    row = replace(row, value=replace(row.value, capacity=remaining))
                yield row

    def policy(row, state):
        nonlocal current, closing
        b = ctx_map[row.source]
        now = row.available_ms
        if now != b.available_ms or not b.close_ms <= now <= b.close_ms + lag_ms:
            raise ResearchError("Unbounded decision latency")
        actions = ()
        if current and b.gap_before:
            gaps.add(current.episode.episode_id)
        if current:
            if current.activation is not None and not state.quantity and not state.orders:
                # This close settled the old plan before a new admission.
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
                elif current or state.orders or state.quantity:
                    displaced.append(key)
                else:
                    current = _Working(e, plan, state.cash, state.nav * risk_fraction)
                    actions = current.act(b, state, path)
                    if current.activation is None and current.reason:
                        finish(current, now, state.cash)
                        current = None
        return actions

    def reduce(step):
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
        if observe:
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
            # Lifecycle suppresses the policy while protection remains triggered.
            for e in scheduled.pop(now):
                plan = PLANS[choose(e.state, scenario)]
                choices[e.episode_id] = plan.plan_id
                if plan.plan_id == "FLAT":
                    results[e.episode_id] = _Working(
                        e, plan, state.cash, state.nav * risk_fraction
                    ).outcome(scenario, now, state.cash, "FLAT")
                else:
                    displaced.append(e.episode_id)
        old = closing[0] if closing else current
        if old and previous is not None:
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
        if closing:
            work, snapshot = closing
            work.book(
                replace(
                    step,
                    state=snapshot,
                    finished=tuple(
                        o
                        for o in step.finished
                        if o.intent.key.startswith(work.episode.episode_id + ":")
                    ),
                ),
                previous,
            )
            finish(work, now, snapshot.cash)
            closing = None
            step = replace(
                step,
                postings=(),
                finished=tuple(
                    o
                    for o in step.finished
                    if not o.intent.key.startswith(work.episode.episode_id + ":")
                ),
            )
        if current:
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
                    # Lifecycle has already expired orders and flattened this step.
                    # Check commitments immediately before terminal processing.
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
        records(),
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

    def total(field):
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


def _window(bundle, start, end):
    """Bound each independent replay by time, never by observed winning exit."""
    times = bundle.funding_times
    tape = bundle.records
    i = bisect_left(tape, start, key=lambda r: r.available_ms)
    j = bisect_right(tape, end, key=lambda r: r.available_ms)
    if i >= j:
        raise ResearchError("Missing decision window")
    # Preserve every observation through the bound. Use the next real trade as
    # a lifecycle terminator only. Still-working labels are unknown there.
    while j < len(tape):
        j += 1
        if tape[j - 1].value.trade is not None:
            break
    rows = tape[i:j]
    last = rows[-1]
    if not last.terminal:
        rows = (*rows[:-1], replace(last, terminal=True, allow_decision=False))
    return replace(
        bundle,
        records=rows,
        # Availability selects observations, but settlements use event time.
        funding_times=times[
            bisect_left(times, rows[0].time_ms) : bisect_right(times, last.time_ms)
        ],
        mark_gap_windows=tuple(
            (a, b) for a, b in bundle.mark_gap_windows if a <= end and b >= start
        ),
        unpriceable_funding_times=tuple(
            t for t in bundle.unpriceable_funding_times if start <= t <= end
        ),
    )


@exact
def _flat(e, path):
    return _Working(
        e, PLANS["FLAT"], DEFAULT_INITIAL_CASH, DEFAULT_INITIAL_CASH * path.config.risk_fraction
    ).outcome(path.scenario_id, e.state.decision_ms, DEFAULT_INITIAL_CASH, "FLAT")


def labels(bundle, episodes, path):
    """Yield one paired row per decision. No account history or fitted policy."""
    if isinstance(episodes, Sequence) and len(episodes) <= 4 and len(bundle.records) > 20_000:
        for e in episodes:
            if e.state is None:
                continue
            bound = path.bound(e)
            window = _window(bundle, e.state.decision_ms, bound)
            outcomes = [_flat(e, path)]
            for key in PLANS:
                if key != "FLAT":
                    result = account(window, [e], path, lambda *_, plan=key: plan, _label=True)
                    outcomes.append(result.outcomes[e.episode_id])
            reason = next((v.unsupported_reason for v in outcomes if v.unsupported_reason), None)
            yield Label(e.state, tuple(outcomes), None if reason else bound, reason)
        return
    from .s2_h12_perf import labels_fast

    yield from labels_fast(bundle, episodes, path, workers=1)
