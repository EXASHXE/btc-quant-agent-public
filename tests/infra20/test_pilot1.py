"""Synthetic clocks only, including post-DEV observations. No market files are opened."""

from dataclasses import replace
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.execution_worker import ExecutionWorker

from quant_core.automation_policy import AutomationPolicy
from quant_core.execution_kernel import ExecutionDisabledError
from quant_core.execution_kernel.filters import resolve_effective_filter
from quant_core.pilot1 import (
    CARRY,
    CHALLENGER,
    HOUR,
    NATIVE_TICK,
    PILOT_STRATEGIES,
    POST_DEV,
    PRIMARY,
    STEP,
    SYMBOLS,
    THRESHOLDS,
    exit_policy,
    risk_target,
    thresholds_at,
    wilder_series,
)
from quant_core.pilot1_simulation import PilotSimulation, Ticket, allocate
from quant_core.shadow_v2 import ShadowIsolationError, assert_layer3_eligible
from quant_core.strategy_contracts import StrategyContractError
from quant_core.strategy_v2 import (
    BarV2,
    CrossAssetFrameV2,
    ModelArtifactSpec,
    PositionLifecycleView,
    StrategyPluginV2,
    StrategyStateV2,
)

T = POST_DEV
BTC, ETH, SOL = SYMBOLS
P = PILOT_STRATEGIES[PRIMARY]
ALPHA = PILOT_STRATEGIES[CHALLENGER]
MARKS = {a: D(110) for a in SYMBOLS}


def bar(end, width, o, h, low, c, volume=10000):
    return BarV2(end - width, end, *map(D, (o, h, low, c, volume)))


def frame(t=T, *, signal=True, close=110, low=109, volume=10000, symbols=(BTC, ETH)):
    data = {}
    for a in symbols:
        data[a] = {
            "5m": (
                bar(t - STEP, STEP, 110, 111, 109, 110, volume),
                bar(t, STEP, 110, 111, low, close),
            )
        }
        if signal:
            history = [
                bar(t - i * 4 * HOUR, 4 * HOUR, 100, 103 + i // 15, 97 - i // 15, 100)
                for i in range(194, 0, -1)
            ]
            history.append(bar(t, 4 * HOUR, 100, 121 if a == ETH else 110, 100, 110))
            data[a]["4h"] = tuple(history)
            data[a]["1h"] = tuple(
                bar(t - i * HOUR, HOUR, 100, 101, 99, 100 + (i % 2 if i > 23 else 0))
                for i in range(82, -1, -1)
            )
    return CrossAssetFrameV2("1" * 64, t, t, symbols, "SYNTHETIC", "FIXTURE", "2" * 64, data)


def test_frozen_post_dev_table_boundary_and_batch():
    assert ModelArtifactSpec.from_json(THRESHOLDS.to_json()) == THRESHOLDS
    assert (
        THRESHOLDS.artifact_sha256
        == "46c8cb892da10c6cfdb4381b6692b402a6609ea54f73db6e8ff72634dc654400"
    )
    assert thresholds_at(T - 1)[0] != CARRY
    assert thresholds_at(T)[1] == {
        BTC: D("0.48019936927337403"),
        ETH: D("0.48449982041614875"),
        SOL: D("0.4985436207192796"),
        "thr_any_hi_q89": D("0.7866785967796182"),
    }
    for plugin, risk in [(P, "0.0175"), (ALPHA, "0.021875")]:
        assert isinstance(plugin, StrategyPluginV2)
        for symbol in (BTC, ETH):
            d = plugin.evaluate_v2(frame(), symbol)
            assert d.requested_risk_fraction == D(risk)
            assert d.batch_sync_count == 2 and d.filter_meta["threshold_regime"] == CARRY
            assert d.filter_meta["uplift"] == (plugin is ALPHA)
            assert d.execution_hint.profile == "TAKER"
        assert plugin.evaluate_v2(frame(symbols=(BTC,)), BTC).requested_risk_fraction == D(".00875")
    assert ALPHA.evaluate_v2(frame(1672531200000), ETH).decision_kind == "DEFER"
    assert ALPHA.evaluate_v2(frame(1672531200000), BTC).requested_risk_fraction == D(".0175")
    r = thresholds_at(T)[1]["thr_any_hi_q89"]
    assert risk_target(2, [r, D(0)], r) == (D(".021875"), True)
    for missing in (None, D("NaN"), D("Infinity"), r - D("1e-16")):
        assert risk_target(2, [missing, D(0)], r) == (D(".0175"), False)


@pytest.mark.parametrize(
    "close,low,delay,reason",
    [
        (111, 108, 1, "E_CONFIRMED_5M"),
        (103, 103, 1, "E_WAIT_CHANNEL_REENTRY"),
        (110, 90, 1, "E_WAIT_STOP_CROSSED"),
        (110, 109, 2, "E_WAIT_EXPIRED"),
    ],
)
def test_defer_restart_and_expiry(close, low, delay, reason):
    d = ALPHA.evaluate_v2(frame(), ETH)
    assert d.decision_kind == "DEFER" and d.expiry_ms == T + STEP
    state = StrategyStateV2.from_json(
        d.next_state.to_json(), expected_sha256=d.next_state.state_sha256
    )
    wait = frame(T + delay * STEP, signal=False, close=close, low=low)
    result = ALPHA.evaluate_v2(wait, ETH, state=state)
    assert result.reasons == (reason,) and result.batch_sync_count == 2
    assert not result.next_state.payload.get("pending_confirmation")
    assert result.filter_meta["threshold_regime"] == CARRY
    if reason == "E_CONFIRMED_5M":
        assert result.decision_kind == "ENTRY_INTENT" and result.entry_price == D(111)
        assert result.stop_price == d.stop_price and result.requested_risk_fraction == D(".021875")
    else:
        assert result.decision_kind == "NO_ACTION"


def test_effective_tick_and_native_terms():
    switch = 1764547200000
    for a, t, tick, native, minimum in [
        (BTC, T, "0.10", "0.01", 50),
        (SOL, switch - 4 * HOUR, "0.001", "0.001", 5),
        (SOL, switch, "0.01", "0.001", 5),
        (ETH, T, "0.01", "0.01", 20),
    ]:
        d = P.evaluate_v2(frame(t, symbols=(a,)), a)
        eff = resolve_effective_filter(a, t)
        assert eff.tick_size == D(tick) and eff.min_notional == D(minimum)
        assert NATIVE_TICK[a] == D(native) and d.stop_price % eff.tick_size == 0
        raw = d.entry_price - D("1.5") * D(d.filter_meta["atr"])
        assert d.stop_price <= raw < d.stop_price + eff.tick_size


def test_breakout_warmup_gaps_and_float_rejection():
    f = frame()
    four = f.bars[BTC]["4h"]
    series = wilder_series(four)
    assert series[:14] == [None] * 14
    assert series[14] == sum(b.high - b.low for b in four[1:15]) / 14
    assert wilder_series(four[:40] + four[41:])[40:55] == [None] * 14 + [
        wilder_series(four[41:])[14]
    ]
    assert D(P.evaluate_v2(f, BTC).filter_meta["atr"]) == series[-1]
    for key, bars in [
        ("4h", four[-74:]),
        ("4h", four[:-3] + four[-2:]),
        ("1h", f.bars[BTC]["1h"][-78:]),
        ("4h", four[:-1] + (replace(four[-1], close=four[-2].high),)),
    ]:
        g = replace(f, bars={BTC: {**f.bars[BTC], key: bars}})
        assert P.evaluate_v2(g, BTC).decision_kind == "NO_ACTION"
    with pytest.raises(StrategyContractError):
        replace(four[-1], close=110.0)


def test_x3_prot_trail_cap_and_position_restart():
    for a in SYMBOLS:
        policy = exit_policy(a)
        cap = 24 if a == ETH else 72
        assert policy.params["x3_checkpoints_hours"] == tuple(range(4, cap, 4))
        entry = P.evaluate_v2(frame(symbols=(a,)), a)
        pos = PositionLifecycleView(
            a, "LONG", D(108), D(1), D(1), T + STEP, T + STEP, entry.stop_price
        )

        def active(hours, price, state=entry.next_state, a=a, pos=pos):
            t = T + hours * HOUR
            b = bar(t, STEP, price, price, price, price)
            f = replace(frame(t, signal=False, symbols=(a,)), bars={a: {"5m": (b,)}})
            return P.evaluate_v2(f, a, state=state, position=pos)

        assert active(4, 110).reasons == ("X3_INVAL_4H",)
        assert active(cap, 107).reasons == ("TIME",)
        if cap == 72:
            protected = active(24, 140).next_state
            restored = StrategyStateV2.from_json(protected.to_json())
            assert active(25, 120, restored).reasons == ("X3P_TRAIL",)
            assert (
                active(25, 120, restored).decision_sha256
                == active(25, 120, protected).decision_sha256
            )
            assert active(25, 108, restored).reasons == ("X3P_FLOOR_TRAIL",)


def test_allocations_pending_and_partial_protection():
    req = Ticket(1, D(".021875"), D(10), D(100), D(".00001"), D(".0001"))
    grants = allocate(dict.fromkeys(SYMBOLS, req), D(0), D(0), D(0), D(0))
    assert sum(q[0] for q in grants.values()) == D(".0525")
    sim = PilotSimulation(CHALLENGER, T)
    sim.cycle(frame(), MARKS)
    assert set(sim.active) == {BTC}
    sim.cycle(frame(T + STEP, signal=False, close=111), MARKS)
    assert set(sim.active) == {BTC, ETH} and not sim.postings
    sim.cycle(frame(T + 2 * STEP, signal=False, volume=10), MARKS)
    assert sim.engine.positions[BTC] == D(1) and sim.engine.confirmed_protection_qty(BTC) == D(1)
    sim.cycle(frame(T + 3 * STEP, signal=False), MARKS)
    assert sim.engine.positions[BTC] == sim.active[BTC].qty
    assert not sim.engine.has_uncovered_protection()


def test_governance_even_if_allowlisted(tmp_path):
    for plugin in (P, ALPHA):
        with pytest.raises(ShadowIsolationError):
            assert_layer3_eligible(plugin, observation_mode="ELIGIBLE")
    assert ALPHA.spec_v2.governance_ceiling == "SHADOW_ONLY" and not ALPHA.paper and P.paper
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    with pytest.raises(ShadowIsolationError):
        ExecutionWorker(cfg, pilot_strategy_id=CHALLENGER)
    with pytest.raises(ExecutionDisabledError):
        ExecutionWorker(Config(tmp_path), pilot_strategy_id=PRIMARY)
    worker = ExecutionWorker(
        cfg, now=lambda: T, policy=AutomationPolicy(strategy_allowlist=(CHALLENGER,))
    )
    result = worker.execute_command(
        command_id="test",
        idempotency_key="abc",
        command_type="CONFIRM",
        payload={"strategy_id": CHALLENGER, "governance_ceiling": "ELIGIBLE", "confirm": True},
    )
    assert not result["accepted"] and result["reason"] == "SHADOW_ONLY_BLOCKED_FROM_LAYER3"
    assert not worker.engine.orders


def test_stage_a_worker_restart_and_api(tmp_path):
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    now = [T]
    worker = ExecutionWorker(cfg, pilot_strategy_id=PRIMARY, now=lambda: now[0])
    runtime = create_app(cfg, now=lambda: now[0], execution_worker=worker).state.pilot
    observed = runtime.run_cycle(frame(), marks=MARKS)
    assert set(observed) == {PRIMARY, CHALLENGER}
    assert all(len(records) == 2 for records in observed.values())
    for i in (1, 2):
        now[0] = T + i * STEP
        runtime.run_cycle(frame(now[0], signal=False), marks=MARKS)
    assert worker.engine.positions[BTC] and not worker.engine.has_uncovered_protection()
    fresh = ExecutionWorker(cfg, pilot_strategy_id=PRIMARY, now=lambda: now[0])
    assert (
        fresh.engine.cash == worker.engine.cash
        and fresh.engine.positions == worker.engine.positions
    )
    assert fresh.pilot.states[BTC].state_sha256 == worker.pilot.states[BTC].state_sha256
    assert fresh.engine.ledger.verify_event_ordering()["local_processing_monotonic"]
    now[0] += STEP
    fresh.run_pilot_cycle(frame(now[0], signal=False), MARKS)
    client = TestClient(create_app(cfg, now=lambda: now[0]))
    for path, key in [("opportunities", "opportunities"), ("ops", "strategy_manifests")]:
        rows = client.get("/v1/" + path).json()[key]
        rows = [row for row in rows if row["strategy_id"] in PILOT_STRATEGIES]
        assert {(row["strategy_id"], row["observation_mode"]) for row in rows} == {
            (PRIMARY, "SIMULATION"),
            (PRIMARY, "SHADOW_OBSERVATION"),
            (CHALLENGER, "SHADOW_OBSERVATION"),
        }
        for row in rows:
            assert row["spec_sha256"] == PILOT_STRATEGIES[row["strategy_id"]].digest
            assert row["artifact_sha256"] == THRESHOLDS.artifact_sha256
            assert row["batch_sync_count"] == 2 and row["filter_meta"]["threshold_regime"] == CARRY
            assert row["exit_policy"]["policy_kind"] in {"X3", "X3_PROT"}


def test_short_channel_and_unavailable_sibling():
    f = frame()
    bars = f.bars[BTC]["4h"]
    short = bar(T, 4 * HOUR, 100, 100, 90, 90)
    g = replace(f, bars={**f.bars, BTC: {**f.bars[BTC], "4h": (*bars[:-1], short)}})
    d = ALPHA.evaluate_v2(g, BTC)
    assert d.direction == "SHORT" and d.stop_price > d.entry_price
    assert d.batch_sync_count == 1 and d.requested_risk_fraction == D(".00875")
    unavailable = replace(f, availability_mask={ETH: {"bars_4h": False}})
    assert ALPHA.evaluate_v2(unavailable, BTC).batch_sync_count == 1


def test_ledger_fill_and_funding_exact():
    sim = PilotSimulation(PRIMARY, T)
    sim.cycle(frame(symbols=(BTC,)), MARKS)
    sim.cycle(frame(T + STEP, signal=False), MARKS)
    assert not sim.postings
    t = T + 2 * STEP
    sim.cycle(frame(t, signal=False, volume=10), MARKS, [(t, BTC, D(".001"), D(110))])
    fill, funding = sim.postings
    assert fill["time_ms"] == T + STEP and fill["qty"] == D(1)
    assert fill["price"] == D("110.055") and fill["fee"] == D(".0550275")
    assert funding["funding"] == D("-.11") and sim.engine.cash == D("9889.7799725")
    assert sim.engine.marked_nav() == D("9999.7799725")


def test_paper_atomic_recovery_and_kill_switch(tmp_path, monkeypatch):
    now = [T]
    cfg = Config(tmp_path, trade_mode="SIMULATION")
    worker = ExecutionWorker(cfg, pilot_strategy_id=PRIMARY, now=lambda: now[0])
    worker.run_pilot_cycle(frame(), MARKS)
    with pytest.raises(ValueError, match="STALE_PILOT_CYCLE"):
        worker.run_pilot_cycle(frame(), MARKS)
    assert not worker.persistence_uncertain
    now[0] += STEP
    worker.run_pilot_cycle(frame(now[0], signal=False), MARKS)
    now[0] += STEP

    def fail(*args, **kwargs):
        raise OSError("simulated failed commit")

    with monkeypatch.context() as m:
        m.setattr(worker.store, "save_worker_state", fail)
        with pytest.raises(OSError, match="failed commit"):
            worker.run_pilot_cycle(frame(now[0], signal=False), MARKS)
    assert worker.persistence_uncertain
    assert worker.recover_on_restart().zero_diff
    assert not worker.engine.ledger.fill_events and worker.pilot.last_ms == T + STEP
    res = worker.execute_command(
        command_id="halt",
        idempotency_key="halt1",
        command_type="ARM_KILL_SWITCH",
        payload={"confirm": True},
    )
    assert res["accepted"] and not worker.pilot.active
    with pytest.raises(ExecutionDisabledError):
        worker.run_pilot_cycle(frame(now[0], signal=False), MARKS)
