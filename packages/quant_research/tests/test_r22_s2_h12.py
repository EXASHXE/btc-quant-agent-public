"""Invented ETH fixtures only. No data paths or grants."""

import json
from dataclasses import replace

import numpy as np
import pytest
from quant_research._common import ZERO, D, ResearchError
from quant_research.r22.lifecycle import Observation, Record, Terms
from quant_research.r22.replay_adapter import (
    BarObservationContext,
    BarReplayBundle,
    ExecutionCostSpec,
    verify_conservation,
)
from quant_research.r22.s2_bar_studies import (
    EthRecoveryConfig,
    build_synthetic_eth_recovery_fixture,
)
from quant_research.r22.s2_h12_model import (
    ACTIONS,
    REFERENCE,
    Forecast,
    Limits,
    fit,
    fixed,
    paired,
    purge,
    select,
)
from quant_research.r22.s2_h12_replay import Path, _window, account, labels
from quant_research.r22.s2_h12_states import BAR, Episode, State, population

T = 1_300_000
FEATURES = {"spot_acceptance": 0.5, "perp_recovery": 1.0, "volatility": 0.02}
STATE = State(
    "ETHUSDT",
    "SYNTH_ETH_RECOVERY",
    "E1",
    "G1",
    1_000_000,
    T,
    T,
    FEATURES,
    dict.fromkeys(FEATURES, False),
)
E1 = Episode(
    "E1", "G1", T - BAR, 1, D(99), D(99), D("50.1"), T + 3 * BAR, STATE, "CONFIRMED", T, False
)
PATH = Path(
    Terms(D(".01"), D(".001"), D(".1"), D(".05"), 1000, 3000),
    "PROTECTIVE_FIRST",
    "LOW_THEN_HIGH",
    ExecutionCostSpec("invented", D(10), D(10), ZERO, ZERO),
)
IMM = "IMMEDIATE_12H"
WAIT = "SPOT_CONFIRM_12H"


def bar(i, price=100, start=100, spot=100, low=None):
    t = T + i * BAR
    p, s = D(price), D(start)
    z = D(spot) if spot else None
    return BarObservationContext(
        "ETHUSDT",
        "5m",
        BAR,
        i,
        t - BAR,
        t,
        t,
        True,
        False,
        False,
        s,
        max(s, p),
        D(low) if low else min(s, p),
        p,
        D(100),
        D(100) * p,
        s,
        max(s, p),
        min(s, p),
        p,
        z is not None,
        False,
        z,
        z,
        z,
        z,
        D(10),
        D(1000) if z else None,
    )


def tape(
    *,
    capacity=".75",
    race="0",
    collision=None,
    target=200,
    count=4,
    early=100,
    terms=PATH,
    close_fill=False,
    start=T,
    late=None,
):
    rows, contexts, budget, indices = [], {}, {}, {}

    def add(i, t, obs, b=None, terminal=False):
        key = f"row{len(rows)}"
        rows.append(
            Record(
                "ETHUSDT",
                key,
                t,
                t,
                obs,
                "invented",
                terminal=terminal,
                allow_decision=b is not None and not terminal,
            )
        )
        indices[key] = i
        if b:
            contexts[key] = b

    for i in range(count + 1):
        t = start + i * BAR
        px = D(100 if i == 0 else early if i == 1 else late if late and i > 146 else target)
        b = replace(bar(i, px), open_ms=t - BAR, close_ms=t, available_ms=t)
        cap = D(capacity if i == 1 else race if i == 2 else 5)
        budget[i] = cap
        if i:
            opening = D(100 if i <= 2 else px)
            add(i, t - BAR + 500, Observation(opening, opening, cap if i == 1 else ZERO))
            add(i, t - BAR + 1000, Observation(opening, opening, ZERO if close_fill else cap))
        if i == 2:
            add(i, t - BAR + 4000, Observation(D(100), D(100), cap))
            add(
                i,
                t - BAR + 5000,
                Observation(
                    D(100),
                    rate=D(".001"),
                    capacity=cap if collision else ZERO,
                    sequence=collision,
                    allow_discretionary=False,
                    protective_low=D(49) if collision else None,
                ),
            )
        add(i, t, Observation(px, px, cap), b, i == count)
    return BarReplayBundle(
        "ETHUSDT",
        "5m",
        BAR,
        start,
        start + count * BAR + 1,
        "SYNTHETIC",
        "invented",
        tuple(rows),
        (start + BAR + 5000,),
        contexts,
        tuple(contexts)[:-1],
        budget,
        indices,
        (),
        (),
        (),
        (),
        terms.mode,
        "SHARED_CONSERVATIVE_BAR_BUDGET",
        terms.probes,
        0,
    )


def row(bundle, ep=E1, path=PATH):
    return next(labels(bundle, [ep], path))


def get(r, k=IMM):
    return next(v for v in r.outcomes if v.plan_id == k)


def test_common_state_and_partial_postings(tmp_path):
    steps = []
    b = tape()
    a = account(b, [E1], PATH, fixed(IMM), observe=steps.append)
    assert verify_conservation(steps, D(10000)) == 0
    assert steps[0].state.reserved == D("20.4002")
    opening = next(p for s in steps for p in s.postings if p.phase == "OPEN")
    assert (opening.time_ms, opening.price, opening.fee, opening.cash) == (
        T + 1000,
        D("100.1"),
        D(".075075"),
        D("9924.849925"),
    )
    closing = next(p for s in steps for p in s.postings if p.phase == "EXIT")
    assert (closing.price, closing.fee, closing.cash) == (
        D("199.8"),
        D(".14985"),
        D("10074.475075"),
    )
    pending = next(s.state for s in steps if s.record.time_ms == T + BAR)
    assert pending.reserved == D("12.750125") and pending.reserved_risk == D("62.50")
    cancelled = next(s for s in steps if any(o.status == "CANCELLED" for o in s.finished))
    assert cancelled.finished[0].remaining == D("1.25")
    assert cancelled.state.protected == D(".75") and cancelled.state.reserved == 0
    assert cancelled.state.open_risk == D("37.5")
    r = row(b)
    v = get(r)
    assert v == a.outcomes["E1"]
    assert (v.planned_qty, v.filled_qty, v.status) == (2, D(".75"), "PARTIAL")
    assert (v.planned_risk, v.filled_risk, v.peak_risk) == (100, D("37.5"), 100)
    assert (v.fees, v.impact, v.funding) == (D(".224925"), D(".225"), D("-.075"))
    assert v.net_usdt == D("74.475075") and v.net_r == D(".74475075")
    assert (
        v.capital_time
        == D("20.4002") * 1000
        + D("12.750125") * (BAR - 1000 + 3000)
        + D("7.5") * (2 * BAR - 1000)
        + D(15) * 1000
    )
    assert json.loads(v.serialize())["outcome"]["filled_qty"] == "0.75"
    assert all(o.budget == 100 for o in r.outcomes)
    assert get(r, WAIT).activation_ms == v.activation_ms == T + 1000
    assert get(r, "FLAT").net_usdt == 0
    assert a.report["final_nav"] == closing.cash
    (tmp_path / "partial.json").write_text(v.serialize() + "\n", encoding="utf-8")


def test_cancel_race_and_shared_capacity():
    v = get(row(tape(race=".25")))
    assert v.cancel_requested_ms == T + BAR and v.filled_qty == 1 and v.funding == D("-.1")
    assert v.filled_risk == 50
    # Longer cancellation latency admits another fill before effectiveness.
    p = replace(PATH, terms=replace(PATH.terms, cancel_ms=500))
    assert get(row(tape(race="1.25"), path=p)).filled_qty == D(".75")


def test_nonfill_waits_unknown_and_costs():
    for why in ("EXPIRED", "INVALIDATED"):
        e = replace(E1, resolution=why, resolved_ms=T + 3 * BAR)
        v = get(row(tape(), e), WAIT)
        assert v.status == "NONFILL" and v.net_usdt == 0 and v.exit_reason == why
    v = get(
        row(
            tape(capacity="0", target=100),
            path=replace(PATH, terms=replace(PATH.terms, cancel_ms=0)),
        )
    )
    assert v.status == "NONFILL" and v.net_usdt == 0 and v.capital_time > 0
    r = row(tape(target=100))
    assert get(r).net_usdt is None and get(r).fees is None and get(r).unsupported_reason
    assert get(r, "FLAT").net_usdt == 0 and r.max_maturity_ms is None
    assert paired(r, IMM, "FLAT") is None
    assert json.loads(get(r).serialize())["outcome"]["net_usdt"] is None
    assert get(row(replace(tape(), unpriceable_funding_times=(T + 1234,)))).net_usdt is None


def test_terminal_wait_preserves_account_but_not_training_label():
    b = tape()
    wait = replace(episode(2, T + 3 * BAR), resolution="TRUNCATED", resolved_ms=None)
    prior = account(b, [E1], PATH, fixed(WAIT))
    a = account(b, [E1, wait], PATH, fixed(WAIT))
    assert a.report["unsupported"] is None
    for key in ("final_nav", "net_return", "max_drawdown", "trade_stats", "capital_usdt_ms"):
        assert a.report[key] == prior.report[key] is not None
    v = a.outcomes["E2"]
    assert (v.status, v.exit_reason, v.activation_ms) == ("NONFILL", "TRUNCATED_WAIT", None)
    assert v.net_usdt == v.filled_qty == v.peak_risk == v.capital_time == 0

    label = row(b, wait)
    assert label.max_maturity_ms is None
    assert get(label, WAIT).unsupported_reason == "UNRESOLVED_TERMINAL"
    assert get(label, WAIT).net_usdt is None


def test_terminal_wait_after_activation_keeps_partial_fill_and_terminal_costs():
    b = tape(target=100)
    a = account(b, [E1], PATH, fixed(WAIT))
    v = a.outcomes["E1"]
    assert (v.status, v.exit_reason, v.filled_qty) == ("PARTIAL", "TERMINAL", D(".75"))
    assert v.fees > 0 and v.net_usdt == a.report["final_nav"] - D(10000) < 0
    assert get(row(b), WAIT).unsupported_reason == "UNRESOLVED_TERMINAL"


@pytest.mark.parametrize("lag", [0, 100])
def test_window_funding_at_first_event_settles_once(lag):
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
    path = replace(PATH, lag_ms=lag)
    e = episode(1, start)
    window = _window(b, start, path.bound(e))
    assert window.records[0].time_ms == start - lag
    steps = []
    a = account(window, [e], path, fixed(IMM), observe=steps.append, _label=True)
    settlements = [
        (p.time_ms, p.funding) for s in steps for p in s.postings if p.phase == "FUNDING"
    ]
    assert settlements == [(T, ZERO), (T + BAR + 5000, D("-.075"))]
    assert window.funding_times == b.funding_times
    assert a.outcomes["E1"] == get(row(b, e, path))


def test_empty_window_cannot_use_a_later_trade_as_its_only_record():
    b = tape()
    with pytest.raises(ResearchError, match="Missing decision window"):
        _window(b, T + 1, T + 499)
    with pytest.raises(ResearchError, match="Missing decision window"):
        _window(b, b.eval_end_ms, b.eval_end_ms + BAR)


def test_delayed_confirmation_resizes_at_same_budget():
    e = replace(E1, resolved_ms=T + BAR)
    r = row(tape(early=110, race="3", target=240), e)
    spot = get(r, WAIT)
    assert spot.activation_ms == T + BAR + 1000 and spot.budget == get(r).budget == 100
    assert spot.planned_qty < get(r).planned_qty and spot.net_usdt != get(r).net_usdt
    assert paired(r, WAIT, IMM) == spot.net_usdt - get(r).net_usdt


def test_funding_priority_and_known_order():
    other = replace(PATH, priority="FUNDING_FIRST")

    def price(seq, p):
        return get(row(tape(race="5", capacity="2", collision=seq), path=p))

    a, b = price("UNKNOWN", PATH), price("UNKNOWN", other)
    assert a.exit_reason == b.exit_reason == "PROTECTIVE"
    assert a.net_usdt - b.net_usdt == D(".2") and a.net_usdt < 0
    assert price("PROTECTIVE_FIRST", other).net_usdt == a.net_usdt
    assert price("FUNDING_FIRST", PATH).net_usdt == b.net_usdt
    assert a.scenario_id != b.scenario_id
    with pytest.raises(ResearchError, match="path"):
        row(tape(), path=replace(PATH, probes="HIGH_THEN_LOW"))


@pytest.mark.parametrize("close_fill", [True, False])
def test_completed_bars_since_fill(close_fill):
    r = row(tape(target=100, count=293, capacity="2", close_fill=close_fill))
    for k, n in [(IMM, 144), (REFERENCE, 288)]:
        v = get(r, k)
        assert v.exit_reason == "TIME"
        assert v.maturity_ms == T + (n + int(close_fill)) * BAR + (BAR if close_fill else 1000)
        assert v.net_usdt < 0


def test_state_contract():
    assert STATE.extend({"h5.slope": None}, {"h5.slope": True}, T - 1).feature_available_ms == T
    assert dict(STATE.features) == FEATURES
    with pytest.raises(TypeError):
        STATE.features["perp_recovery"] = 0.0
    for kwargs in (
        {"origin_ms": T + 1},
        {"feature_available_ms": T + 1},
        {"decision_ms": True},
        {"features": {"a": float("nan")}, "missing_flags": {"a": False}},
        {"missing_flags": {}},
        {"missing_flags": dict.fromkeys(FEATURES, 0)},
    ):
        with pytest.raises(ResearchError):
            replace(STATE, **kwargs)
    with pytest.raises(ResearchError):
        STATE.extend({"h5.a": 1.0}, {"h5.a": False}, T + 1)
    with pytest.raises(ResearchError):
        STATE.extend({"net_usdt": 1.0}, {"net_usdt": False}, T)


def test_population_and_prefix():
    cfg = EthRecoveryConfig(
        macro_bars=2,
        macro_lookback=1,
        pullback_bars=1,
        atr_blocks=1,
        accept_bars=1,
        setup_expiry_bars=3,
    )
    bars = [
        bar(0, 110, 100),
        bar(1, 108, 110),
        bar(2, 108, 109),
        bar(3, 112, 108, spot=None),
        bar(4, 113, 112, spot=120),
    ]
    events = list(population(bars, cfg))
    assert len(events) == 2 and events[0].episode_group == events[1].episode_group
    assert all(e.state.decision_ms == T + 3 * BAR and e.resolved_ms == T + 4 * BAR for e in events)
    assert all(e.state.missing_flags["spot_acceptance"] for e in events)
    prefix = list(population(bars[:-1], cfg))
    assert [e.state for e in events] == [e.state for e in prefix]
    assert prefix[0].resolution == "TRUNCATED"
    assert (
        next(iter(population(bars[:2] + [bar(2, 110, 110, low=90)], cfg))).resolution
        == "INVALIDATED"
    )
    assert (
        next(iter(population(bars[:2] + [bar(i, 109, 109) for i in range(2, 5)], cfg))).resolution
        == "EXPIRED"
    )
    same = next(iter(population(bars[:2] + [bar(2, 111, 108, spot=120)], cfg)))
    assert same.state.decision_ms == same.resolved_ms == T + 2 * BAR
    assert same.origin_ms == T + BAR
    assert next(iter(population(bars[:2] + [bar(3)], cfg))).resolution == "GAP"


def test_accepted_a_synthetic_bridge():
    b, cfg, terms = build_synthetic_eth_recovery_fixture()
    episodes = list(population((b.context_by_source[k] for k in b.decision_sources), cfg))
    path = Path(terms, "PROTECTIVE_FIRST", b.intrabar_probe_order, config=cfg)
    assert any(e.state and e.spot_missing for e in episodes)
    priced = list(labels(b, episodes, path))
    assert priced and all(len(r.outcomes) == 5 for r in priced)
    assert len(account(b, episodes, path, fixed(REFERENCE)).choices) == len(priced)


def episode(i, when, delay=0):
    state = replace(
        STATE,
        episode_id=f"E{i}",
        episode_group=f"G{i}",
        decision_ms=when,
        feature_available_ms=when,
        origin_ms=when - BAR,
    )
    return replace(
        E1,
        episode_id=state.episode_id,
        episode_group=state.episode_group,
        state=state,
        origin_ms=state.origin_ms,
        resolved_ms=when + delay,
        expiry_ms=when + 3 * BAR,
    )


def test_constraints_change_choice_without_cost_or_probability_recharge():
    scores = {IMM: Forecast(7, -10, 50, 0.01), REFERENCE: Forecast(5, -5, 10, 1)}
    assert select(scores, Limits(10, 50)) == IMM
    assert select(scores, Limits(9, 50)) == REFERENCE
    assert select(scores, Limits(20, 49)) == REFERENCE
    assert select(scores, Limits(4, 50)) == "FLAT"
    assert select(scores, Limits(20, 50), [REFERENCE]) == REFERENCE
    assert select(dict.fromkeys(ACTIONS, scores[IMM]), Limits(20, 50)) == "FLAT"
    assert select({IMM: Forecast(0, -1, 5, 1)}, Limits(20, 50)) == "FLAT"


def test_purge_weights_training_only_and_scenario_isolation():
    r = row(tape())
    asof = r.max_maturity_ms
    assert asof == E1.expiry_ms + 2 * 1000 + 3000 + (1 + 1 + 288 + 2) * BAR
    assert purge([r], asof) == ([], {"E1": "PURGED"})
    assert purge([replace(r, max_maturity_ms=None)], asof + 1)[1] == {"E1": "UNRESOLVED_MATURITY"}
    assert purge(
        [replace(r, outcomes=tuple(replace(v, maturity_ms=None) for v in r.outcomes))], asof + 1
    )[1]
    repeated = replace(r, state=replace(STATE, episode_id="E2"))
    separate = replace(
        r,
        state=replace(
            STATE, episode_id="E3", episode_group="G2", features={**FEATURES, "perp_recovery": 3.0}
        ),
    )
    future = replace(
        r,
        state=replace(
            STATE, episode_id="F", decision_ms=asof + 1, features={**FEATURES, "perp_recovery": 1e9}
        ),
        outcomes=tuple(replace(v, net_usdt=D("999999")) for v in r.outcomes),
    )
    train = [r, repeated, separate]
    model = fit([future, *train], asof + 1, PATH.scenario_id)
    assert model.groups == 2 and model.weights == {"E1": 0.5, "E2": 0.5, "E3": 1}
    assert model.excluded == {"F": "FUTURE"}
    assert model.scaler.mean_[model.names.index("perp_recovery")] == 2
    baseline = fit(train, asof + 1, PATH.scenario_id)
    np.testing.assert_array_equal(model.ridge.coef_, baseline.ridge.coef_)
    np.testing.assert_array_equal(model.tail.coef_, baseline.tail.coef_)
    assert model.fixed_peer == "FLAT"
    with pytest.raises(ResearchError, match="Mixed"):
        model.predict(STATE, PATH.scenario_id)
    with pytest.raises(ResearchError, match="Mixed"):
        model.predict(future.state, "wrong")
    with pytest.raises(ResearchError, match="Mixed"):
        fit(train, asof + 1, "wrong")
    with pytest.raises(ResearchError, match="Mixed"):
        fit([r, replace(separate, outcomes=separate.outcomes[:-1])], asof + 1, PATH.scenario_id)
    ablated = fit(train, asof + 1, PATH.scenario_id, perpetual_only=True)
    assert not any("spot" in k for k in ablated.names)
    assert not set(ablated.names) & {"funding", "net_usdt", "filled_qty"}
    test = replace(future.state, features=FEATURES)
    assert ablated.predict(test, PATH.scenario_id) == ablated.predict(
        test.extend({"h5.noise": 123.0}, {"h5.noise": False}, T), PATH.scenario_id
    )


def test_two_scenario_fits_keep_negative_outcomes_and_nonfills():
    for p in (PATH, replace(PATH, priority="FUNDING_FIRST")):
        data = [
            row(
                tape(race="5", capacity="2", collision="UNKNOWN"),
                replace(episode(i, T), resolution="EXPIRED", resolved_ms=T + 3 * BAR),
                p,
            )
            for i in (1, 2)
        ]
        assert get(data[0], WAIT).net_usdt == 0 and get(data[0], IMM).net_usdt < 0
        m = fit(data, T + 400 * BAR, p.scenario_id)
        assert m.fixed_peer == "FLAT"
        test = episode(3, T + 401 * BAR).state
        forecasts = m.predict(test, p.scenario_id)
        assert forecasts[WAIT].mean > forecasts[IMM].mean
        assert forecasts[WAIT].fill_probability < forecasts[IMM].fill_probability
        assert m.policy(Limits(1000, 10000), "filter")(test, p.scenario_id) == "FLAT"
        if p is PATH:
            first = forecasts
        else:
            assert first[IMM].mean > forecasts[IMM].mean


def test_end_to_end_labels_fit_roll_and_competing_accounts():
    # Invented repeated pattern. Longer hold differs, delayed spot uses a new quote.
    train = []
    for i in (1, 2, 3):
        when = T + i * 400 * BAR
        b = tape(start=when, early=110, capacity="2", race="3", count=293, target=120, late=130)
        train.append(row(b, episode(i, when, BAR)))
    start = T + 4 * 400 * BAR
    model = fit(train, start, PATH.scenario_id)
    limits = Limits(150, 10000)
    assert model.fixed_peer == REFERENCE
    first = episode(4, start, BAR)
    for mode in ("filter", "joint", "peer"):
        assert model.policy(limits, mode)(first.state, PATH.scenario_id) == REFERENCE
    assert model.policy(Limits(150, 0))(first.state, PATH.scenario_id) == "FLAT"
    second = episode(5, start + BAR)
    third = episode(6, start + 3 * BAR)
    b = tape(start=start, capacity=".75", race="0", count=7)
    decisions = [first, second, third]
    next_fit = fit(train, start + BAR, PATH.scenario_id)

    def rolling(state, scenario):
        active = next_fit if state.decision_ms >= next_fit.asof else model
        return active.policy(limits)(state, scenario)

    a = account(b, decisions, PATH, rolling, chunks=[b.records[:2], b.records[2:6], b.records[6:]])
    assert a == account(b, decisions, PATH, fixed(REFERENCE))
    assert a.displaced == ("E5",) and a.outcomes["E4"].status == "PARTIAL"
    assert a.outcomes["E6"].budget == D("100.74475075")
    assert a.choices == dict.fromkeys(["E4", "E5", "E6"], REFERENCE)
    other = account(b, decisions, PATH, lambda s, _: "FLAT" if s == first.state else IMM)
    assert other.displaced == ("E6",) and other.outcomes["E5"].filled_qty > 0
    assert other.report["final_nav"] != a.report["final_nav"]
    assert account(b, decisions, PATH, fixed("FLAT")).report["final_nav"] == 10000
    assert get(row(b, second)).filled_qty > 0


def test_simultaneous_decisions_ignore_future_gate_order_and_preserve_wait():
    later = episode(2, T)
    wait = replace(E1, resolution="EXPIRED", resolved_ms=T + 3 * BAR)
    b = tape()
    a = account(b, [later, wait], PATH, fixed(WAIT))
    assert a == account(b, [wait, later], PATH, fixed(WAIT))
    assert a.displaced == ("E2",) and a.outcomes["E1"].exit_reason == "EXPIRED"
    assert get(row(b, later), WAIT).net_usdt > 0
    assert get(row(b, replace(wait, resolution="GAP")), WAIT).net_usdt is None
    with pytest.raises(ResearchError, match="partition"):
        account(b, [later], PATH, fixed(IMM), chunks=[b.records[:2], b.records[3:]])
    with pytest.raises(ResearchError, match="clock"):
        row(b, replace(E1, resolved_ms=T + 4 * BAR))


def test_high_first_cost_and_latency_are_separate_paths():
    slow = replace(PATH, terms=replace(PATH.terms, activation_ms=BAR), probes="HIGH_THEN_LOW")
    v = get(row(tape(terms=slow), path=slow))
    assert v.first_fill_ms == T + BAR
    assert v.scenario_id != PATH.scenario_id
    stress = replace(PATH, cost=replace(PATH.cost, taker_fee_bps=D(20)))
    assert get(row(tape(), path=stress)).net_usdt < get(row(tape())).net_usdt
    assert get(row(tape(), path=stress)).scenario_id != PATH.scenario_id


def test_extension_is_opt_in_and_does_not_reprice_labels():
    extended = replace(E1, state=STATE.extend({"h5.trend": 1.0}, {"h5.trend": False}, T))
    r = row(tape(), extended)
    assert r.outcomes == row(tape()).outcomes
    missing = replace(E1, state=STATE.extend({"h5.trend": None}, {"h5.trend": True}, T))
    assert row(tape(), missing).outcomes == r.outcomes
    rows = [r, row(tape(), episode(2, T))]
    model = fit(rows, T + 400 * BAR, PATH.scenario_id, extensions=("h5.trend",))
    assert model.names[-1] == "h5.trend"
    assert model.scaler.mean_[len(model.names) - 1] == 0.5
    with pytest.raises(ResearchError, match="extension"):
        fit(rows, T + 400 * BAR, PATH.scenario_id, extensions=("net_usdt",))


def test_later_gap_cannot_change_resolved_pnl():
    b = tape()
    clean = get(row(b))
    assert get(row(replace(b, mark_gap_windows=((T + 3 * BAR, T + 4 * BAR),)))) == clean
    gap = replace(b, mark_gap_windows=((T + 1, T + BAR),))
    a = account(gap, [E1], PATH, fixed(IMM))
    assert a.report["final_nav"] is None and a.outcomes["E1"].net_usdt is None
    assert account(gap, [E1], PATH, fixed("FLAT")).report["final_nav"] == 10000


def test_original_intrabar_probe_order_is_preserved():
    for order in ("LOW_THEN_HIGH", "HIGH_THEN_LOW"):
        path = replace(PATH, probes=order)
        b = tape(terms=path, capacity="2")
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
        v = get(row(b, path=path))
        assert v.exit_reason == "PROTECTIVE"
        assert v.maturity_ms == T + BAR + 2000 + int(order == "HIGH_THEN_LOW")
