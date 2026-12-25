"""Parity, edge-case, and synthetic scale tests for H12 replay performance primitives.

Outcome-free synthetic fixtures ONLY — zero empirical DATA-03 or Holdout reads.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import replace

import pytest
from quant_research._common import DAY, ZERO, D, ResearchError, exact
from quant_research.r22 import lifecycle as life
from quant_research.r22 import s2_report
from quant_research.r22.market import DEV_CUTOFF_MS
from quant_research.r22.replay_adapter import Observation, Record, verify_conservation
from quant_research.r22.s2_bar_studies import DEFAULT_INITIAL_CASH, EthRecoveryConfig
from quant_research.r22.s2_h12_model import REFERENCE, Limits, fit, fixed
from quant_research.r22.s2_h12_perf import (
    account_fast,
    labels_fast,
    labels_for_scenarios,
    prepare_tape_index,
)
from quant_research.r22.s2_h12_perf_bench import (
    SyntheticScaleSpec,
    build_16_execution_paths,
    build_synthetic_scale_bundle,
    generate_synthetic_eth_scale_frames,
    project_synthetic_streams,
    sample_host_memory,
    sample_process_group_rss_mib,
    summarize_episodes,
    verify_r5_ordinary_admission,
)
from quant_research.r22.s2_h12_replay import (
    PLANS,
    Account,
    Label,
    Path,
    _flat,
    _Working,
    account,
    labels,
)
from quant_research.r22.s2_h12_states import BAR, population
from test_r22_s2_h12 import E1, IMM, PATH, WAIT, T, episode, tape

# ---------------------------------------------------------------------------
# Untouched ef7d79f reference implementation for bit-for-bit Decimal parity
# ---------------------------------------------------------------------------


def _ref_window_ef7d79f(bundle, start, end):
    times = bundle.funding_times
    tape_rows = bundle.records
    i = bisect_left(tape_rows, start, key=lambda r: r.available_ms)
    j = bisect_right(tape_rows, end, key=lambda r: r.available_ms)
    if i >= j:
        raise ResearchError("Missing decision window")
    while j < len(tape_rows):
        j += 1
        if tape_rows[j - 1].value.trade is not None:
            break
    rows = tape_rows[i:j]
    last = rows[-1]
    if not last.terminal:
        rows = (*rows[:-1], replace(last, terminal=True, allow_decision=False))
    return replace(
        bundle,
        records=rows,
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
def _ref_account_ef7d79f(
    bundle,
    episodes,
    path: Path,
    choose,
    *,
    name="policy",
    chunks=None,
    observe=None,
    _label=False,
):
    """Exact pre-optimization ef7d79f account() reference."""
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
    for batch in scheduled.values():
        batch.sort(key=lambda e: (e.origin_ms, e.episode_id))
    choices, displaced, results, daily = {}, [], {}, {}
    current = previous = closing = None
    last_bar = last_time = -1
    remaining = dd = ZERO
    peak = DEFAULT_INITIAL_CASH
    problem = None
    gaps = set()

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
        for chunk in chunks if chunks is not None else (bundle.records,):
            for row in chunk:
                if chunks is not None and (
                    index >= len(bundle.records) or row != bundle.records[index]
                ):
                    raise ResearchError("Chunks must partition one tape")
                index += 1
                idx = bundle.source_to_bar_index[row.source]
                if idx != last_bar:
                    last_bar = idx
                    remaining = bundle.bar_budgets_by_index[idx]
                cap = min(row.value.capacity, remaining)
                if row.value.capacity != cap:
                    row = replace(row, value=replace(row.value, capacity=cap))
                yield row

    def policy(row, state):
        nonlocal current, closing
        b = bundle.context_by_source[row.source]
        now = row.available_ms
        if now != b.available_ms or not b.close_ms <= now <= b.close_ms + path.lag_ms:
            raise ResearchError("Unbounded decision latency")
        actions = ()
        if current and b.gap_before:
            gaps.add(current.episode.episode_id)
        if current:
            if current.activation is not None and not state.quantity and not state.orders:
                closing, current = (current, state), None
            else:
                actions = current.act(b, state, path)
                if current.activation is None and current.reason:
                    finish(current, now, state.cash)
                    current = None
        for e in scheduled.pop(now, ()):
            key = e.episode_id
            plan = PLANS[choose(e.state, scenario)]
            choices[key] = plan.plan_id
            if plan.plan_id == "FLAT":
                results[key] = _Working(
                    e, plan, state.cash, state.nav * path.config.risk_fraction
                ).outcome(scenario, now, state.cash, "FLAT")
            elif current or state.orders or state.quantity:
                displaced.append(key)
            else:
                current = _Working(e, plan, state.cash, state.nav * path.config.risk_fraction)
                actions = current.act(b, state, path)
                if current.activation is None and current.reason:
                    finish(current, now, state.cash)
                    current = None
        return actions

    def reduce(step):
        nonlocal previous, last_time, remaining, current, closing, peak, dd, problem
        row, state = step.record, step.state
        now = row.available_ms
        if observe:
            observe(step)
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED"):
                remaining = max(ZERO, remaining - abs(p.delta))
            peak = max(peak, p.nav)
            dd = max(dd, 1 - p.nav / peak)
        daily[now // DAY] = state.nav
        if row.allow_decision and now in scheduled:
            for e in scheduled.pop(now):
                plan = PLANS[choose(e.state, scenario)]
                choices[e.episode_id] = plan.plan_id
                if plan.plan_id == "FLAT":
                    results[e.episode_id] = _Working(
                        e, plan, state.cash, state.nav * path.config.risk_fraction
                    ).outcome(scenario, now, state.cash, "FLAT")
                else:
                    displaced.append(e.episode_id)
        old = closing[0] if closing else current
        if old and previous is not None:
            elapsed = now - last_time
            until = min(
                (o.cancel_ms for o in previous.orders if o.cancel_ms is not None), default=now
            )
            old.capital += previous.margin * elapsed + previous.reserved * (
                min(now, until) - last_time
            )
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
        execution=path.cost.to_lifecycle_execution(),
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


def _ref_labels_ef7d79f(bundle, episodes, path):
    for e in episodes:
        if e.state is None:
            continue
        bound = path.bound(e)
        window = _ref_window_ef7d79f(bundle, e.state.decision_ms, bound)
        outcomes = [_flat(e, path)]
        for key in PLANS:
            if key != "FLAT":
                res = _ref_account_ef7d79f(
                    window, [e], path, lambda *_, plan=key: plan, _label=True
                )
                outcomes.append(res.outcomes[e.episode_id])
        reason = next((v.unsupported_reason for v in outcomes if v.unsupported_reason), None)
        yield Label(e.state, tuple(outcomes), None if reason else bound, reason)


# ---------------------------------------------------------------------------
# 1. Exact Parity Across All H12 Lifecycle Edge Cases
# ---------------------------------------------------------------------------


def test_edge_cases_exact_parity_against_ef7d79f():
    """Verify 100% bit-for-bit Decimal parity across every H12 lifecycle edge case."""
    cases = [
        # Partial fill + cancel race + residual protection
        (tape(), [E1], PATH),
        (tape(race=".25"), [E1], PATH),
        (tape(race="1.25"), [E1], replace(PATH, terms=replace(PATH.terms, cancel_ms=500))),
        # Nonfill waits (EXPIRED, INVALIDATED), zero capacity nonfill, unresolved terminal
        (tape(), [replace(E1, resolution="EXPIRED", resolved_ms=T + 3 * BAR)], PATH),
        (tape(), [replace(E1, resolution="INVALIDATED", resolved_ms=T + 3 * BAR)], PATH),
        (
            tape(capacity="0", target=100),
            [E1],
            replace(PATH, terms=replace(PATH.terms, cancel_ms=0)),
        ),
        (tape(target=100), [E1], PATH),
        # Unpriceable funding and mark gap windows
        (replace(tape(), unpriceable_funding_times=(T + 1234,)), [E1], PATH),
        (replace(tape(), mark_gap_windows=((T + 1, T + BAR),)), [E1], PATH),
        (replace(tape(), mark_gap_windows=((T + 3 * BAR, T + 4 * BAR),)), [E1], PATH),
        # Funding priority collision (UNKNOWN vs PROTECTIVE_FIRST vs FUNDING_FIRST)
        (tape(race="5", capacity="2", collision="UNKNOWN"), [E1], PATH),
        (
            tape(race="5", capacity="2", collision="UNKNOWN"),
            [E1],
            replace(PATH, priority="FUNDING_FIRST"),
        ),
        # Delayed spot confirmation resizing at same budget
        (tape(early=110, race="3", target=240), [replace(E1, resolved_ms=T + BAR)], PATH),
        # 12H vs 24H TIME exit divergence (close_fill True and False)
        (tape(target=100, count=293, capacity="2", close_fill=True), [E1], PATH),
        (tape(target=100, count=293, capacity="2", close_fill=False), [E1], PATH),
        # TRUNCATED wait at terminal
        (
            tape(),
            [replace(episode(2, T + 3 * BAR), resolution="TRUNCATED", resolved_ms=None)],
            PATH,
        ),
        # High-then-low + slow 300s activation + stress fee
        (
            tape(
                terms=replace(
                    PATH, terms=replace(PATH.terms, activation_ms=BAR), probes="HIGH_THEN_LOW"
                )
            ),
            [E1],
            replace(PATH, terms=replace(PATH.terms, activation_ms=BAR), probes="HIGH_THEN_LOW"),
        ),
        (tape(), [E1], replace(PATH, cost=replace(PATH.cost, taker_fee_bps=D(20)))),
    ]

    for b, eps, p in cases:
        ref = list(_ref_labels_ef7d79f(b, eps, p))
        idx = prepare_tape_index(b, terms=p.terms)
        opt_replay = list(labels(b, eps, p))
        opt_w1 = list(labels_fast(b, eps, p, index=idx, workers=1))
        opt_w2 = list(labels_fast(b, eps, p, index=idx, workers=2, chunk_size=1))
        assert opt_replay == ref
        assert opt_w1 == ref
        assert opt_w2 == ref


@pytest.mark.parametrize("lag", [0, 100])
def test_lagged_funding_at_first_event_parity(lag):
    b = tape()
    first = b.records[0]
    start = T + lag
    decision = replace(
        first,
        available_ms=start,
        value=replace(first.value, rate=D(".002"), sequence="FUNDING_FIRST"),
    )
    contexts = dict(b.context_by_source)
    contexts[first.source] = replace(contexts[first.source], available_ms=start)
    b = replace(
        b,
        records=(decision, *b.records[1:]),
        observation_lag_ms=lag,
        context_by_source=contexts,
        funding_times=(T, *b.funding_times),
    )
    p = replace(PATH, lag_ms=lag)
    e = episode(1, start)
    idx = prepare_tape_index(b, terms=p.terms)
    ref = list(_ref_labels_ef7d79f(b, [e], p))
    assert list(labels(b, [e], p)) == ref
    assert list(labels_fast(b, [e], p, index=idx, workers=1)) == ref


def test_probe_order_parity_low_vs_high():
    for order in ("LOW_THEN_HIGH", "HIGH_THEN_LOW"):
        p = replace(PATH, probes=order)
        b = tape(terms=p, capacity="2")
        obs = [
            Observation(D(49), capacity=D(2), protective_low=D(49), allow_discretionary=False),
            Observation(D(150), capacity=D(2), protective_high=D(150), allow_discretionary=False),
        ]
        if order == "HIGH_THEN_LOW":
            obs.reverse()
        probes = tuple(
            Record(
                "ETHUSDT",
                f"probe{i}",
                T + BAR + 2000 + i,
                T + BAR + 2000 + i,
                value,
                "invented",
                allow_decision=False,
            )
            for i, value in enumerate(obs)
        )
        b = replace(
            b,
            records=tuple(sorted((*b.records, *probes), key=lambda r: r.time_ms)),
            source_to_bar_index={**b.source_to_bar_index, **{v.source: 2 for v in probes}},
            bar_budgets_by_index={**b.bar_budgets_by_index, 2: D(2)},
        )
        idx = prepare_tape_index(b, terms=p.terms)
        ref = list(_ref_labels_ef7d79f(b, [E1], p))
        assert list(labels_fast(b, [E1], p, index=idx, workers=1)) == ref


def test_continuous_account_multi_chunk_parity_and_no_reset():
    """Continuous account state must remain strictly sequential across chunks and match ef7d79f."""
    start = T + 4 * 400 * BAR
    first = episode(4, start, BAR)
    second = episode(5, start + BAR)
    third = episode(6, start + 3 * BAR)
    wait = replace(episode(7, start + 6 * BAR), resolution="TRUNCATED", resolved_ms=None)
    b = tape(start=start, capacity=".75", race="0", count=7)
    decisions = [first, second, third, wait]
    chunks = [b.records[:2], b.records[2:6], b.records[6:]]
    idx = prepare_tape_index(b, terms=PATH.terms)

    for plan_id in (REFERENCE, WAIT, IMM, "FLAT"):
        ref_acc = _ref_account_ef7d79f(b, decisions, PATH, fixed(plan_id), chunks=chunks)
        steps_fast: list[life.Step] = []
        opt_acc = account(b, decisions, PATH, fixed(plan_id), chunks=chunks)
        fast_acc = account_fast(
            b, decisions, PATH, fixed(plan_id), index=idx, chunks=chunks, observe=steps_fast.append
        )
        assert opt_acc == ref_acc
        assert fast_acc == ref_acc
        assert verify_conservation(steps_fast, DEFAULT_INITIAL_CASH) == 0

    with pytest.raises(ResearchError, match="partition"):
        account_fast(
            b, decisions, PATH, fixed(IMM), index=idx, chunks=[b.records[:2], b.records[3:]]
        )


# ---------------------------------------------------------------------------
# 2. Multi-Origin, All-16-Scenario Parity (workers=1, 2, 4)
# ---------------------------------------------------------------------------


def test_multi_origin_16_scenarios_exact_parity():
    """Exact parity across all 16 paths, workers=1/2/4, and labels_for_scenarios."""
    cfg = EthRecoveryConfig()
    spec = SyntheticScaleSpec(
        n_bars=2_400,
        density="high",
        seed=20261215,
        mark_gap_count=2,
        off_grid_funding_count=12,
    )
    frames = generate_synthetic_eth_scale_frames(spec)
    streams = project_synthetic_streams(frames)
    bundles = {
        "LOW_THEN_HIGH": build_synthetic_scale_bundle(
            streams, frames, intrabar_probe_order="LOW_THEN_HIGH"
        ),
        "HIGH_THEN_LOW": build_synthetic_scale_bundle(
            streams, frames, intrabar_probe_order="HIGH_THEN_LOW"
        ),
    }
    indexes = {k: prepare_tape_index(b) for k, b in bundles.items()}
    episodes = list(
        population(
            (
                bundles["LOW_THEN_HIGH"].context_by_source[k]
                for k in bundles["LOW_THEN_HIGH"].decision_sources
            ),
            cfg,
        )
    )
    origins = [e for e in episodes if e.state is not None]
    assert len(origins) >= 12

    paths_16 = build_16_execution_paths(config=cfg)
    assert len(paths_16) == 16
    assert len({p.scenario_id for p in paths_16}) == 16

    # Reference outputs across all 16 paths on exact ef7d79f
    ref_by_scen = {
        p.scenario_id: tuple(_ref_labels_ef7d79f(bundles[p.probes], origins, p)) for p in paths_16
    }

    # Verify labels_for_scenarios at workers=1 and workers=4 (including priority dedup + collision re-eval)
    scen_w1 = labels_for_scenarios(
        bundles, origins, paths_16, indexes_by_probe=indexes, workers=1, chunk_size=5
    )
    scen_w4 = labels_for_scenarios(
        bundles, origins, paths_16, indexes_by_probe=indexes, workers=4, chunk_size=4
    )
    assert set(scen_w1.keys()) == set(ref_by_scen.keys())
    assert set(scen_w4.keys()) == set(ref_by_scen.keys())
    for p in paths_16:
        sid = p.scenario_id
        assert scen_w1[sid] == ref_by_scen[sid]
        assert scen_w4[sid] == ref_by_scen[sid]

    # Verify labels_fast directly at workers=1, 2, 4 on primary & stress paths
    for p in (paths_16[0], paths_16[1], paths_16[-1]):
        b = bundles[p.probes]
        idx = indexes[p.probes]
        sid = p.scenario_id
        assert tuple(labels_fast(b, origins, p, index=idx, workers=1)) == ref_by_scen[sid]
        assert (
            tuple(labels_fast(b, origins, p, index=idx, workers=2, chunk_size=5))
            == ref_by_scen[sid]
        )
        assert (
            tuple(labels_fast(b, origins, p, index=idx, workers=4, chunk_size=3))
            == ref_by_scen[sid]
        )

    # Verify continuous account parity (fixed + learned policy fit from labels_for_scenarios)
    p0 = paths_16[0]
    b0 = bundles[p0.probes]
    idx0 = indexes[p0.probes]
    asof = origins[len(origins) // 2].state.decision_ms + 300 * BAR
    if asof < DEV_CUTOFF_MS:
        model = fit(scen_w4[p0.scenario_id], asof, p0.scenario_id)
        lim = Limits(500.0, 100_000.0)
        pol = lambda s, sc: (
            model.policy(lim, "joint")(s, sc) if s.decision_ms >= model.asof else "FLAT"
        )
        ref_acc = _ref_account_ef7d79f(b0, origins, p0, pol, name="joint")
        fast_acc = account_fast(b0, origins, p0, pol, index=idx0, name="joint")
        assert fast_acc == ref_acc


# ---------------------------------------------------------------------------
# 3. TapeIndex O(log G) Queries, Validation Fallback & Input Guards
# ---------------------------------------------------------------------------


def test_tape_index_gap_and_unpriceable_queries_exact():
    b = tape()
    # Unsorted, nested, overlapping, and disjoint gap windows
    gaps = ((500, 900), (100, 400), (200, 300), (150, 600), (1200, 1300))
    uft = (1000, 250, 750, 1500)
    b2 = replace(b, mark_gap_windows=gaps, unpriceable_funding_times=uft)
    idx = prepare_tape_index(b2)
    points = [
        0,
        50,
        100,
        150,
        200,
        250,
        300,
        400,
        500,
        600,
        750,
        900,
        1000,
        1100,
        1200,
        1300,
        1500,
        1600,
    ]
    for s in points:
        for e in points:
            if e < s:
                continue
            expected_gap = any(a <= e and end >= s for a, end in gaps)
            expected_uft = any(s <= t <= e for t in uft)
            assert idx.has_mark_gap_overlap(s, e) is expected_gap
            assert idx.has_unpriceable_funding(s, e) is expected_uft


def test_malformed_bundle_disables_early_exit_and_preserves_lifecycle_error():
    b = tape()
    # Corrupt last record with off-tick trade price -> lifecycle.replay must still raise ResearchError
    bad_last = replace(b.records[-1], value=replace(b.records[-1].value, trade=D("100.005")))
    bad_bundle = replace(b, records=(*b.records[:-1], bad_last))
    idx = prepare_tape_index(bad_bundle, terms=PATH.terms)
    assert idx.validation_for_terms(PATH.terms)[0] is False
    with pytest.raises(ResearchError, match="tick"):
        list(labels_fast(bad_bundle, [E1], PATH, index=idx, workers=1))


def test_perf_input_validation_errors():
    b = tape()
    idx = prepare_tape_index(b)
    with pytest.raises(ResearchError, match="workers"):
        list(labels_fast(b, [E1], PATH, workers=0))
    with pytest.raises(ResearchError, match="chunk_size"):
        list(labels_fast(b, [E1], PATH, chunk_size=0))
    other = tape(count=5)
    with pytest.raises(ResearchError, match="TapeIndex"):
        list(labels_fast(other, [E1], PATH, index=idx))
    with pytest.raises(ResearchError, match="Missing bundle"):
        labels_for_scenarios({"LOW_THEN_HIGH": b}, [E1], [replace(PATH, probes="HIGH_THEN_LOW")])


# ---------------------------------------------------------------------------
# 4. Synthetic Scale Generator & R5 Telemetry Contracts
# ---------------------------------------------------------------------------


def test_synthetic_generator_determinism_density_and_holdout_boundary():
    cfg = EthRecoveryConfig()
    counts = {}
    for density in ("low", "medium", "high"):
        spec = SyntheticScaleSpec(n_bars=6_000, density=density, seed=20261215)
        f1 = generate_synthetic_eth_scale_frames(spec)
        f2 = generate_synthetic_eth_scale_frames(spec)
        assert f1["eval_end_ms"] <= DEV_CUTOFF_MS
        assert f1["perp_df"].equals(f2["perp_df"])
        assert f1["spot_df"].equals(f2["spot_df"])
        streams = project_synthetic_streams(f1)
        b = build_synthetic_scale_bundle(streams, f1)
        eps = list(population((b.context_by_source[k] for k in b.decision_sources), cfg))
        counts[density] = summarize_episodes(eps)["decision_origins"]
    assert counts["low"] < counts["medium"] < counts["high"]


def test_r5_telemetry_and_admission_thresholds():
    mem = sample_host_memory()
    assert mem["mem_total_mib"] > 0
    assert mem["mem_available_mib"] >= 0
    assert sample_process_group_rss_mib() > 0

    admitted_hi = verify_r5_ordinary_admission(
        {
            "mem_available_mib": 2000.0,
            "swap_free_mib": 100.0,
            "psi_memory": {"full": {"avg10": 0.0}},
        }
    )
    assert admitted_hi["admitted"] is True

    hold_low_mem = verify_r5_ordinary_admission(
        {
            "mem_available_mib": 600.0,
            "swap_free_mib": 2000.0,
            "psi_memory": {"full": {"avg10": 0.0}},
        }
    )
    assert hold_low_mem["admitted"] is False

    hold_low_swap = verify_r5_ordinary_admission(
        {"mem_available_mib": 900.0, "swap_free_mib": 256.0, "psi_memory": {"full": {"avg10": 0.0}}}
    )
    assert hold_low_swap["admitted"] is False
