"""Offline Q4 origin, checkpoint and native execution invariants."""

from itertools import pairwise
from types import SimpleNamespace

import numpy as np
import pytest
from quant_research.r22.s2_v15_cont_contracts import (
    AGES,
    ALL,
    BO,
    COND,
    COSTS,
    PURGE,
    RULES,
    eligible,
    paths,
    tracks,
)
from quant_research.r22.s2_v15_cont_exec import (
    account,
    decisions,
    episode,
    exit_age,
    replay_checkpoints,
    schedule,
    signals,
)
from quant_research.r22.s2_v15_cont_labels import FEATURES, checkpoint, fork, live_at
from quant_research.r22.s2_v15_cont_model import (
    QUARTERS,
    calibration,
    fit_track,
    population,
    ridge,
    split,
)
from quant_research.r22.s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_4H,
    MS_DAY,
    OOS_FOLD_STARTS_MS,
    OOS_START_MS,
    V15_PURGE_MS,
)
from quant_research.r22.s2_v15_exec_tape import (
    build_clock_grid_4h,
    make_synthetic_tape,
    make_tape_from_dict,
)
from quant_research.r22.s2_v15_exec_x0_cache import _assert_episode_parity
from quant_research.r22.s2_v15_policy_model import calibrate


def test_ridge_free_intercept_with_clipping_and_missing_features():
    rng = np.random.default_rng(347)
    x = rng.normal(size=(100, 8))
    x[0, 0] = 1e6
    x[:, 3] = np.nan
    x[::7, 2] = np.nan
    q = rng.normal(size=(8, 8))
    const, weights = ridge(x, np.full(100, 0.37), q)
    assert (const == 0.37).all() and (weights == 0).all()
    y = rng.normal(size=100)
    pred, w = ridge(x, y, q)
    shifted, ws = ridge(x, y + 42, q)
    np.testing.assert_allclose(shifted, pred + 42, atol=1e-13, rtol=0)
    np.testing.assert_allclose(ws, w, atol=1e-13, rtol=0)
    q[-1] = 1e50
    np.testing.assert_array_equal(ridge(x, y, q)[0][:, :-1], pred[:, :-1])


def test_origin_jackknife_matches_q3_and_strict_decisions():
    rng = np.random.default_rng(77)
    t = np.repeat(np.arange(140) * MS_DAY, 5)
    p = rng.normal(size=len(t))
    y = 1.3 * p + rng.normal(size=len(t))
    test = np.linspace(-1, 1, 9)
    mu, se, log = calibration(t, p, y, test)

    def paired(a):
        return np.stack([a, a], axis=1)[:, None, :]

    ref, err, _ = calibrate(t, paired(p), paired(y), paired(test))
    np.testing.assert_allclose(mu, ref[:, 0, 0])
    np.testing.assert_allclose(se, err[:, 0, 0])
    assert log["slope"] == 1 and log["weeks"] == 20
    d = decisions(
        {"cal": np.array([0.0, 1.0, 2.0]), "se": np.ones(3), "raw": np.array([1.0, 0.0, -2.0])}
    )
    assert [d[k].tolist() for k in RULES] == [[0, 0, 1], [0, 1, 1], [1, 0, 0]]


@pytest.mark.parametrize("inner", [True, False])
def test_purge_groups_all_sides_and_ages(inner):
    assert PURGE >= max(V15_PURGE_MS, 180_600_000)
    t = np.repeat(np.arange(OOS_START_MS - 365 * MS_DAY, DEV_CUTOFF_MS + MS_DAY, MS_4H), 10)
    bounds = QUARTERS if inner else (*OOS_FOLD_STARTS_MS, DEV_CUTOFF_MS)
    for start, end in pairwise(bounds):
        tr, va, log = split(t, start, end, inner=inner)
        assert not log["overlap"] and not log["violations"]
        assert np.all(t[tr] + PURGE <= start) and np.all(t[va] >= start)
        assert np.all(t[va] + PURGE < DEV_CUTOFF_MS)
        if inner:
            assert np.all(t[va] + PURGE <= end)
        for mask in (tr, va):
            assert np.isin(mask.reshape(-1, 10).sum(1), [0, 10]).all()
    assert (t[eligible(t)] + PURGE < DEV_CUTOFF_MS).all()
    with pytest.raises(ValueError):
        split(t, OOS_START_MS, DEV_CUTOFF_MS + 1)


def test_sol_guard_and_no_counterfactual_side_in_m1_fit():
    bo = np.array([0, 1, -1])
    with pytest.raises(ValueError, match="Forbidden"):
        population("SOLUSDT", ALL, bo)
    assert tracks("SOLUSDT") == (COND,)
    assert population("SOLUSDT", COND, bo).tolist() == [
        [False, False],
        [True, False],
        [False, True],
    ]
    for asset in ("BTCUSDT", "ETHUSDT"):
        assert population(asset, ALL, bo).all()


I = 16 * 48
HOLD = [1] * 5
EXIT = [0] * 5


def market():
    return make_synthetic_tape(
        n_bars=1650,
        start_ms=OOS_START_MS - 16 * MS_4H,
        funding_times=(OOS_START_MS + MS_4H, OOS_START_MS + 2 * MS_4H),
        funding_rates=(0.0001, 0.0002),
    )


def prepare(raw):
    tape = make_tape_from_dict("ETHUSDT", raw, quality="SYNTHETIC")
    return tape, build_clock_grid_4h(tape, eval_start_ms=OOS_START_MS)


def test_future_mutation_cannot_change_checkpoint_or_decision():
    raw = market()
    path = paths("ETHUSDT")[0]

    def observe():
        tape, grid = prepare(raw)
        e = episode(tape, grid, 0, 1, path, HOLD)
        assert live_at(tape, e, 4)
        return np.array(checkpoint(tape, grid, 0, 4, e, path.execution)), e

    x, e = observe()
    assert x[FEATURES.index("open_R")] < 0
    raw["low"][I + 48 :] = raw["m_low"][I + 48 :] = 970
    raw["close"][I + 48 :] = raw["m_close"][I + 48 :] = 980
    raw["f_funding_rate"][1] = -1
    z, changed = observe()
    assert not e.stopped and changed.stopped
    np.testing.assert_array_equal(x, z)
    # The next open shares the close timestamp but is strictly later in replay.
    raw["m_open"][I + 48] = 1.0
    forced_x, forced = observe()
    assert forced.exit_reason == "FORCED"
    np.testing.assert_array_equal(x, forced_x)
    rng = np.random.default_rng(37)
    p, _ = ridge(rng.normal(size=(64, len(x))), rng.normal(size=64), np.stack((x, z)))
    for rule in decisions({"raw": p, "cal": p, "se": np.zeros_like(p)}).values():
        np.testing.assert_array_equal(rule[:, 0], rule[:, 1])


def test_stopped_hold_label_retained_no_later_forks():
    raw = market()
    raw["low"][I + 55] = raw["m_low"][I + 55] = 974.0
    tape, grid = prepare(raw)
    args = tape, grid, 0, 1, paths("ETHUSDT")[0]
    e = episode(*args, EXIT)
    h = episode(*args, [1, 0, 1, 1, 1])
    assert h.stopped and not e.stopped
    assert live_at(tape, h, 4) and not live_at(tape, h, 8)
    assert fork(e, h) == (float(h.net_r - e.net_r), h.blocked_slots - e.blocked_slots)
    assert np.isnan(fork(h, h)).all()


@pytest.mark.parametrize(
    ("mode", "seq", "h"),
    [("exit", EXIT, 4), ("stop", EXIT, 4), ("hold", HOLD, 24), ("clip", [1, 0, 1, 0, 0], 8)],
)
@pytest.mark.parametrize("cost", [0, 1])
def test_decimal_parity(mode, seq, h, cost):
    raw = market()
    if mode == "stop":
        raw["low"][I + 12] = raw["m_low"][I + 12] = 980.0
    if mode == "clip":
        raw["volume"][I : I + 2] = 100.0
        raw["volume"][I + 96 : I + 99] = 30.0
    tape, grid = prepare(raw)
    path = paths("ETHUSDT")[cost]
    args = tape, grid, 0, 1, path, seq
    fast, native = episode(*args), episode(*args, direct=True)
    _assert_episode_parity(fast, native, ctx=mode)
    _assert_episode_parity(replay_checkpoints(*args), native, ctx=mode)
    assert fast.budget == 250 and fast.filled and fast.stopped == (mode == "stop")
    assert exit_age(seq) == h and schedule(np.array(seq)) == h
    assert (
        native.net_usdt
        == native.gross_usdt - native.fees_usdt - native.impact_usdt + native.funding_usdt
    )
    if mode == "clip":
        assert native.capacity_clipped and native.filled_qty < native.planned_qty
        assert (
            native.late_fill_qty > 0 and native.resolution_ms > OOS_START_MS + 2 * MS_4H + 300_000
        )
    if mode != "stop":
        assert native.resolution_ms >= OOS_START_MS + (h // 4) * MS_4H + 300_000


def test_l3_native_and_fast_single_slot():
    tape, grid = prepare(market())
    sides = np.zeros(grid.n_clocks, dtype=int)
    sides[:8] = [1, -1, 1, -1, 1, -1, 1, -1]
    actions = np.ones((grid.n_clocks, 2, len(AGES)), dtype=int)
    actions[0, 0, 0] = 0
    sigs = signals(grid, sides, eligible(grid.time), RULES[0], {}, schedule(actions))
    for path in paths("ETHUSDT"):
        acc, audit = account(tape, sigs, path, "X4", verify=True)
        assert audit["mismatches"] == 0 and acc.metrics["filled_trades"] == 2
        assert acc.metrics["displaced_signals"] == 6


def test_conditional_forecasts_ignore_other_sides_and_outer_labels():
    rng = np.random.default_rng(89)
    t = np.arange(OOS_START_MS - 365 * MS_DAY, DEV_CUTOFF_MS - PURGE, 7 * MS_DAY)
    grid = SimpleNamespace(time=t)
    streams = {BO: np.ones(len(t), dtype=int)}
    shape = len(t), 2, 5
    shadow = {
        "features": rng.normal(size=(*shape, len(FEATURES))),
        "delta": rng.normal(size=(2, *shape, 2)),
    }
    rho = {k: {"rho": 0.01} for k in QUARTERS}
    args = "SOLUSDT", COND, grid, streams, shadow, rho
    before, audit = fit_track(*args)
    shadow["delta"][:, :, 1] += 500
    shadow["delta"][:, t >= OOS_START_MS] -= 500
    after, changed = fit_track(*args)
    year = (t >= OOS_START_MS) & (t < OOS_FOLD_STARTS_MS[1])
    for c in COSTS:
        assert audit[c]["outer"][2023] == changed[c]["outer"][2023]
        for k in ("raw", "cal", "se", "constant"):
            assert np.isfinite(before[c][k][year]).all()
            np.testing.assert_array_equal(before[c][k][year], after[c][k][year])


def test_streaming_exit_consumes_only_first_checkpoint_short():
    tape, grid = prepare(market())
    path = paths("ETHUSDT")[0]
    # A second read would fail. Native stop and reduce-only sizing apply to shorts too.
    witness = replay_checkpoints(tape, grid, 0, -1, path, [0])
    native = episode(tape, grid, 0, -1, path, EXIT, direct=True)
    _assert_episode_parity(witness, native, ctx="X4 short")
    assert native.funding_usdt > 0
