"""Offline H6 invariants with deterministic synthetic 5m tapes."""

import numpy as np
import pytest
from quant_research.r22 import s2_h5_features as h5
from quant_research.r22.s2_h6_account import account
from quant_research.r22.s2_h6_data import BAR, CLOCK, HOUR, OHLC, january
from quant_research.r22.s2_h6_features import BASE, features
from quant_research.r22.s2_h6_model import choose, fit_fold
from quant_research.r22.s2_h6_paths import (
    COSTS,
    HORIZONS,
    PURGE,
    direct,
    measures,
    plan,
    shared,
)
from quant_research.r22.s2_h6_stats import interval

ASSET = "ETHUSDT"


def fixture(n=800):
    t = january(2023) - CLOCK + np.arange(n) * BAR
    data = {
        "time": t,
        "ft": np.array([t[7] + 17, t[20]]),
        "f_funding_rate": np.array([0.0002, -0.0001]),
        "f_interval_hours": np.full(2, 8),
    }
    for prefix in ("", "m_", "s_"):
        for key, value in zip(OHLC, (100.0, 101.0, 99.0, 100.0), strict=True):
            data[prefix + key] = np.full(n, value)
    for key in ("volume", "quote_volume", "trade_count"):
        data[key] = np.full(n, 1000.0)
    return data


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("stop", [None, 7, 20, 95])
@pytest.mark.parametrize("cost", COSTS)
def test_shared_exact_decimal_postings(side, stop, cost):
    tape = fixture()
    if stop:
        tape["low" if side > 0 else "high"][stop] = 100 - side * 4
    p = plan(ASSET, tape, 1, side, 0.01)
    execution = cost.to_lifecycle_execution()
    paths = shared(p, tape, execution)
    for h, path in zip(HORIZONS, paths, strict=True):
        assert path == direct(p, tape, h, execution)
        assert path[-1].quantity == 0
        if stop == 7:
            assert len(path) == 2 and path[-1].phase == "PROTECTIVE"
            assert path[-1].time_ms == tape["ft"][0]
        if stop is None:
            assert len(path) == 4 and path[-1].phase == "TERMINAL"
            assert path[1].time_ms == tape["ft"][0]
            assert path[0].time_ms == p.origin + BAR
            assert path[-1].time_ms == p.origin + 2 * BAR + h * HOUR


def test_nonfill_and_outage():
    tape = fixture()
    p = plan(ASSET, tape, 1, -1, 0.01)
    execution = COSTS[0].to_lifecycle_execution()
    tape["volume"][2] = 0
    assert shared(p, tape, execution) == [()] * 4
    assert not measures(()).any()
    tape["volume"][2] = 1
    tape["volume"][51:54] = 0
    path = shared(p, tape, execution)[0]
    assert path == direct(p, tape, 4, execution)
    assert path[-1].time_ms == tape["time"][54]
    tape["m_close"][0] = np.nan
    assert plan(ASSET, tape, 1, -1, 0.01) is None


def test_h5_canonical_and_future_invariance():
    tape = fixture(2000)
    idx = 1536
    x = np.arange(len(tape["time"]))
    for prefix in ("", "s_"):
        for field in OHLC:
            tape[prefix + field] += np.sin(x / (11 if prefix else 9))
    tape["quote_volume"] += x % 93
    t = int(tape["time"][idx])
    tape["ft"] = np.array([t - 8 * HOUR, t + 1])
    bars = [
        h5.ObservedBar(
            ASSET,
            source,
            int(op),
            int(op) + BAR,
            int(op) + BAR,
            *(tape[prefix + k][i] for k in OHLC),
            1000.0,
            tape["quote_volume"][i],
            1000,
        )
        for i, op in enumerate(tape["time"][:idx])
        for source, prefix in (("perp", ""), ("spot", "s_"))
    ]
    expected = h5.compute_h5_features(ASSET, t, bars)
    original = features(tape, np.array([t]))["x"][0]
    np.testing.assert_allclose(original[len(BASE) :], list(expected.features.values()), atol=1e-9)
    assert original[len(BASE) - 1] == 0.0002
    tape["f_funding_rate"][1] = 9
    tape["close"][idx:] += 20
    np.testing.assert_allclose(features(tape, np.array([t]))["x"][0], original)


def test_purges_no_hindsight_and_flat():
    rng = np.random.default_rng(7)
    t = np.arange(january(2022), january(2024), CLOCK)
    x = rng.normal(size=(len(t), 10))
    y = rng.normal(size=(len(t), 9, 7))
    y[:, 0] = 0
    valid = np.ones(len(t), bool)
    feasible = np.ones(y.shape[:2], bool)
    pred, policies, meta = fit_fold(x, y, t, valid, feasible, 2023)
    assert meta["inner_last_mature_ms"] < meta["validation_start_ms"]
    assert meta["outer_last_mature_ms"] < meta["test_start_ms"]
    y[t + PURGE >= january(2023)] = 10000
    p2, s2, m2 = fit_fold(x, y, t, valid, feasible, 2023)
    np.testing.assert_array_equal(pred, p2)
    assert meta == m2
    np.testing.assert_array_equal(policies["ML9"], s2["ML9"])
    np.testing.assert_array_equal(np.sort(s2["ML9"]), np.sort(s2["ACTIVITY_MATCHED"]))
    assert set(s2["ML5"]) <= {0, 1, 2, 5, 6}
    assert choose(np.array([[0, -1, 2, 0]]), [1, 2, 3], np.array([[1, 1, 0, 1]]))[0] == 0
    assert interval(t, np.ones(len(t)))["blocks"] < len(t) / 12


def test_slot_carry_and_displacement():
    tape = fixture()
    i = np.array([1, 49, 97])
    feat = {"time": tape["time"][i], "i": i, "x": np.full((3, 6), 0.01)}
    signals = np.array([2, 1, 1])
    expected = np.zeros((3, 9))
    path = shared(plan(ASSET, tape, 1, 1, 0.01), tape, COSTS[0].to_lifecycle_execution())[1]
    expected[0, 2] = measures(path)[0]
    # Move the first decision to the previous fold, keeping the full tape pre-2024.
    delta = january(2024) - january(2023)
    for key in ("time", "ft"):
        tape[key] += delta
    feat["time"] += delta
    results, status, _ = account(ASSET, tape, feat, signals, COSTS[0], expected)
    assert status.tolist() == [1, 2, 2]
    assert results["2024"]["carried_in"] == 1
    assert results["ALL"]["displaced"] == 2
    assert results["ALL"]["net_usdt"] == pytest.approx(expected[0, 2] * 100)
    assert results["ALL"]["return"] == pytest.approx(expected[0, 2] / 1000)
    assert results["2025"]["return"] == 0


def test_short_gap_and_mark_mask():
    from quant_research.r22.s2_h6_paths import build_labels

    tape = fixture()
    for field in OHLC:
        tape[field][10] += 5
    tape["m_high"][12] = np.nan
    p = plan(ASSET, tape, 1, -1, 0.01)
    execution = COSTS[0].to_lifecycle_execution()
    path = shared(p, tape, execution)[0]
    assert path == direct(p, tape, 4, execution)
    assert path[-1].reference == 106
    feat = {"i": np.array([1]), "x": np.full((1, 6), 0.01)}
    assert not build_labels(ASSET, tape, feat)["valid"][0]
