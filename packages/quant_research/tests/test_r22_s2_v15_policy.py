"""Deterministic H6R2 regression checks, with opt-in read-only Round 1 parity."""

import hashlib
import json
import os
from types import SimpleNamespace

import numpy as np
import pytest
from quant_research.r22.s2_h6_data import CLOCK, END, HOUR, PURGE, january
from quant_research.r22.s2_h6_features import NAMES
from quant_research.r22.s2_h6_paths import MENU
from quant_research.r22.s2_v15_policy_account import Replay, lead
from quant_research.r22.s2_v15_policy_data import (
    ARMS,
    BREAK,
    COMP,
    DISLOC,
    GROUPS,
    REJECT,
    SHARED,
    VERSION,
    design,
    load_x0,
    populations,
    released,
)
from quant_research.r22.s2_v15_policy_evaluation import shifts
from quant_research.r22.s2_v15_policy_fit import charge, mature, momentum, select, targets
from quant_research.r22.s2_v15_policy_model import (
    DAY,
    GRID,
    calibrate,
    decide,
    linear,
    ridge_grid,
    trees,
)
from quant_research.r22.s2_v15_policy_parity import audit


def data(n=80):
    d = {
        "time": january(2022) + np.arange(n) * CLOCK,
        "prior_close": np.full(n, 100.0),
        "atr_4h": np.ones(n),
        "valid": np.ones(n, bool),
        "mark_gap_flag": np.zeros(n, bool),
        "actions": np.array(MENU),
    }
    for key in ("feasible", "filled", "stopped", "unresolved_tail"):
        d[key] = np.full((n, 9), key == "feasible", bool)
    for key in ("base_net_r", "adverse_net_r", "base_gross_r"):
        d[key] = np.zeros((n, 9))
    d["blocked_slots"] = np.zeros((n, 9), np.int32)
    d["resolution_ms"] = np.broadcast_to(d["time"][:, None] + HOUR, (n, 9)).copy()
    return d


def test_ridge_unpenalized_in_all_rotations():
    rng = np.random.default_rng(123)
    x = rng.normal(size=(400, 6))
    x[0, 0] = 1000
    x[1, 1] = np.nan
    test = x[:10]
    y = rng.normal(size=(400, 8, 2))
    c = rng.normal(size=(8, 2))
    for values in (np.zeros_like(y), y):
        before = ridge_grid(x, values, test)
        after = ridge_grid(x, values + c, test)
        for p, q in zip(before, after, strict=True):
            np.testing.assert_allclose(q, p + c, rtol=0, atol=1e-14)
            if not values.any():
                np.testing.assert_array_equal(q, np.broadcast_to(c, q.shape))


def test_actual_and_contractual_purge_and_slot_charge():
    d = data()
    d["contract_ms"] = PURGE - 1
    t = d["time"]
    end = t[5] + PURGE
    f = {"r24": np.ones(len(t))}
    d["base_net_r"][:, 2] = 1.0
    d["blocked_slots"][:, 2] = 2
    d["resolution_ms"][4, 8] = end
    assert np.flatnonzero(mature(d, end)).tolist() == [0, 1, 2, 3]
    assert charge(d, f, end)["rho"] == 0.4
    d["base_net_r"][4:, 2] = 10000
    assert charge(d, f, end)["rho"] == 0.4
    d["contract_ms"] = PURGE + 2 * CLOCK
    assert np.flatnonzero(mature(d, end)).tolist() == [0, 1, 2]
    d["base_net_r"][:4, 2] = -1
    log = charge(d, f, end)
    assert log["zero"] and log["rho"] == 0
    d["blocked_slots"][:, 3] = 5
    d["base_net_r"][:, 3] = 2
    np.testing.assert_allclose(targets(d, [0], 0.25)[0, 0], [-1.5, 2.25])
    d["time"][-1] = END - PURGE
    assert not mature(d, END + DAY)[-1]


def test_calibration_clips_and_preserves_joint_covariance():
    x = np.arange(42, dtype=float)
    pred = np.column_stack([x, x, x, np.full(len(x), 0.1)]).reshape(-1, 2, 2)
    y = np.column_stack([2 * x + 1, -x, x, np.ones(len(x))]).reshape(-1, 2, 2)
    b, m = linear(pred, y)
    np.testing.assert_array_equal(m, [[1, 0], [1, 0]])
    np.testing.assert_allclose((b + m * pred).mean(0), y.mean(0))
    t = np.arange(len(x)) * DAY
    y[:, 0, 1] = -2 * x
    _, se, info = calibrate(t, np.ones_like(pred), y, pred[:1])
    assert info["weeks"] == 6 and se[0, 0, 0] > 0
    assert se[0, 0, 2] == pytest.approx(0, abs=1e-12)
    with pytest.raises(ValueError):
        calibrate(t[:5], pred[:5], y[:5], pred)


def test_extension_ties_and_unsupported():
    estimates = np.array(
        [
            [[-1, 2], [0, 0]],
            [[1, 0], [0, 1]],
            [[1, 0], [1, 0]],
            [[1, 0.5], [0, 0]],
            [[1, 2], [0, 0]],
            [[np.nan, 0], [1, 0]],
        ]
    )
    feasible = np.ones((6, 9), bool)
    feasible[4, 3] = False
    se = np.zeros((6, 2, 3))
    se[3, 0, 1] = 0.5
    assert decide(estimates, feasible, se).tolist() == [3, 2, 0, 2, 2, 0]


def test_interactions_and_populations():
    f = {k: np.ones(4) for k in (*NAMES, *(k for g in GROUPS.values() for k in g))}
    f.update(sigma=np.array([1, 2, 9, 99]), m1_breakout_dir_12=np.array([0, -1, 0, 1]))
    f[DISLOC] = np.array([0, 0, -1.5, 2])
    f[COMP], f[BREAK], f[REJECT] = (
        np.ones(4) * 2,
        np.array([0, -2, 0, 3]),
        np.array([1, 2, np.nan, 4]),
    )
    x, med, cols = design(f, [0, 1], ARMS["FUSION"])
    assert med == 1.5 and len(set(cols)) == len(cols)
    assert x[:, cols.index("comp_break")].tolist() == [0, -4, 0, 6]
    assert x[:, cols.index("break_disloc")].tolist() == [0, 0, 0, 6]
    assert x[:, cols.index("high_" + REJECT) + len(cols)].tolist() == [0, 0, 1, 0]
    assert x[:, cols.index("high_" + BREAK)].tolist() == [0, -2, 0, 3]
    assert populations(f)["union"].tolist() == [False, True, True, True]
    assert populations(f)["intersection"].tolist() == [False, False, False, True]
    assert "comp_break" not in design(f, [0, 1], ARMS["DROP_M1"])[2]


def test_histogram_deterministic_and_tie_to_ridge():
    rng = np.random.default_rng(44)
    x = rng.normal(size=(256, 4))
    y = rng.normal(size=(256, 2, 2))
    a = trees(x, y, x)
    np.testing.assert_array_equal(a, trees(x, y, x))
    best, info = select(
        np.arange(len(x)) * DAY, np.stack([a] * (len(GRID) + 1)), y, np.ones((256, 9), bool)
    )
    assert best == 0 and info["family"] == "ridge"


def test_cache_guards(tmp_path):
    d = data()
    name = "ETHUSDT_0h.npz"
    path = tmp_path / name
    np.savez(path, **d)
    meta = {
        "status": "READY",
        "contract_version": VERSION,
        "files": {name: {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}},
    }

    def read(dt=0, dp=0):
        (tmp_path / "manifest.json").write_text(json.dumps(meta))
        return load_x0(tmp_path, name, d["time"] + dt, d["prior_close"] + dp)

    assert read()["contract_ms"] == PURGE
    with pytest.raises(ValueError, match="timestamp"):
        read(1)
    with pytest.raises(ValueError, match="prior_close"):
        read(dp=0.001)
    meta["status"] = "BUILDING"
    with pytest.raises(ValueError, match="ready"):
        read()
    meta["status"] = "READY"
    meta["contract_version"] = "unknown"
    with pytest.raises(ValueError, match="contract"):
        read()
    meta["contract_version"] = VERSION
    path.write_bytes(b"modified")
    with pytest.raises(ValueError, match="SHA"):
        read()


def test_shift_support_and_fold_isolation():
    t = np.r_[january(2023) + np.arange(311) * CLOCK, january(2024) + np.arange(312) * CLOCK]
    intent = np.arange(len(t))
    rotated, keep = shifts(t, intent)
    assert keep.sum() == 618
    assert rotated.shape == (19, len(t))
    assert rotated[0, 0] == 306 - 24 and rotated[-1, 311] == 311 + 312 - 240
    assert np.all(rotated[:, keep] % 6 == np.broadcast_to(intent[keep], (19, 618)) % 6)


def test_momentum_unsupported_and_zero_flat():
    assert momentum({"r24": np.array([-1.0, 0.0, np.nan, 1.0])}).tolist() == [6, 0, 0, 2]


def test_exit_adapter(monkeypatch):
    from quant_research.r22 import s2_v15_policy_account as adapter

    d = data(6)
    d["time"] += january(2023) - january(2022)
    d["valid"][0] = False
    grid = SimpleNamespace(
        time=d["time"],
        prior_close=d["prior_close"],
        atr_4h=d["atr_4h"],
        atr_4h_dec=[1] * 6,
        bar_idx=np.arange(6) * 48,
    )
    monkeypatch.setattr(adapter, "load_dev_tape", lambda asset: (None, None))
    monkeypatch.setattr(adapter, "build_clock_grid_4h", lambda *a, **kw: grid)

    def execute(tape, signals, path, *, policy_name, start_ms, engine):
        assert start_ms == january(2023) and engine == "fast"
        assert [(s.bar_idx, s.side, s.exit_spec) for s in signals] == [
            (0, 1, adapter.X0_12H),
            (96, -1, adapter.X0_24H),
            (144, -1, adapter.X0_12H),
            (192, 1, adapter.X0_24H),
        ]
        return SimpleNamespace(
            metrics={"max_drawdown": 0.34},
            weekly_returns={1: 0.1, 2: -0.1, 3: 0.05},
            mark_gap_exposed_trades=[1],
            unresolved_tail_trades=0,
        )

    monkeypatch.setattr(adapter, "run_l3_account", execute)
    out = Replay("ETHUSDT", 0, d).account(np.arange(5), [2, 0, 7, 6, 3], "BASE_PROXY", "test")
    assert out["mark_gap_exposed_trades"] == 1 and out["max_drawdown"] == 0.34
    assert lead(out, {"weekly_returns": {1: 0, 2: 0, 3: 0}})["lbwo_return_lead"] == pytest.approx(
        -0.055
    )


@pytest.mark.skipif(os.getenv("H6R2_PARITY") != "1", reason="Requires locked shared DEV cache")
@pytest.mark.parametrize("asset", ["ETHUSDT", "BTCUSDT", "SOLUSDT"])
@pytest.mark.parametrize("hours", [0, 2])
def test_shared_parity(asset, hours):
    t, close, _ = released(asset, hours)
    d = load_x0(SHARED, f"{asset}_{hours}h.npz", t, close)
    replay = Replay(asset, hours, d)
    check = replay.verify()
    assert check["n"] == 64 and check["max_abs_error_r"] <= 1e-10
    idx = np.flatnonzero(d["time"] >= january(2023))[:8]
    for cost in ("BASE_PROXY", "ADVERSE_PROXY"):
        out = replay.account(idx, np.full(len(idx), 2), cost, "sample")
        assert out["initial_nav"] == 10000 and out["filled_trades"] > 0
        assert out["displaced_signals"] > 0 and out["max_drawdown"] >= 0
        assert np.prod(1 + np.array(list(out["weekly_returns"].values()))) - 1 == pytest.approx(
            out["net_return"]
        )


@pytest.mark.skipif(os.getenv("H6R2_PARITY") != "1", reason="Requires locked local DEV cache")
@pytest.mark.parametrize(
    "asset,expected",
    [
        (
            "ETHUSDT",
            [
                (2589, 2202, 2178, 0.0300, 0.0069, 0.887, -0.0595, -0.0413),
                (3599, 2877, 2055, 0.0335, 0.0058, 0.900, -0.0399, -0.0381),
            ],
        ),
        (
            "BTCUSDT",
            [
                (3316, 2956, 2801, 0.0128, -0.0060, 0.947, -0.0459, -0.0407),
                (4342, 3771, 2569, 0.0221, -0.0036, 0.979, -0.0565, -0.0546),
            ],
        ),
        (
            "SOLUSDT",
            [
                (3125, 2556, 2837, 0.0227, -0.0010, 0.963, -0.0708, -0.0418),
                (5460, 3116, 3199, 0.0306, -0.0012, 0.968, -0.0655, -0.0139),
            ],
        ),
    ],
)
def test_original_parity(asset, expected):
    for (name, row), ref in zip(audit(asset).items(), expected, strict=True):
        assert row["max_error"] < 3e-15 and row["discrepancies"] == 0
        assert row["nonflat"] == list(ref[:3])
        np.testing.assert_allclose(row["before_after_bias"], ref[3:5], atol=0.00005)
        assert round(row["share48"], 3) == ref[5]
        if (asset, name) == ("BTCUSDT", "H5"):
            # Independent augmented least squares and math.fsum on all 7,284 clocks.
            # Direct rounding differs from the adjudication by one final digit.
            assert row["n"] == 7284
            assert row["net"] == pytest.approx(-411.17561833877966 / 7284, abs=3e-15)
            assert round(row["net"], 4) == -0.0564 and ref[6] == -0.0565
            assert row["delta"] == pytest.approx(-137.5109750008005 / 2516, abs=3e-15)
            assert round(row["delta"], 4) == -0.0547 and ref[7] == -0.0546
        else:
            assert round(row["net"], 4) == ref[6]
            assert round(row["delta"], 4) == ref[7]


def test_calendar_pipeline_smoke(tmp_path, monkeypatch):
    from quant_research.r22 import s2_v15_policy_runner as runner

    n = len(np.arange(january(2022), END - PURGE, CLOCK))
    d = data(n)
    d["contract_ms"] = PURGE
    d["base_net_r"][:, 2] = 0.1
    d["adverse_net_r"][:, 2] = 0.05
    d["filled"][:, 2] = True
    f = {k: np.ones(n) for k in (*NAMES, *(k for g in GROUPS.values() for k in g))}
    f["m1_prior_comp_active"][::2] = 0
    monkeypatch.setattr(runner, "ARMS", {"H5": ()})
    idx, rho, signals, folds = runner.predictions(d, f, tmp_path, "synthetic")
    assert [len(v["inner"]) for v in folds["H5"].values()] == [2, 6, 10, 14]
    assert d["time"][idx[0]] == january(2023)
    assert d["time"][idx[-1]] + PURGE < END
    assert np.all(signals["H5/lower_gate"][idx % 2 == 0] == 0)
    assert np.all(signals["H5/lower"] == 2)

    def account(idx, actions, cost, name):
        return {
            "weekly_returns": {1: 0.0, 2: 0.0},
            "mark_gap_exposed_trades": 0,
            "intended_signals": int(np.count_nonzero(actions)),
        }

    replay = SimpleNamespace(account=account)
    results = runner.evaluate(d, f, idx, rho, signals, replay)
    assert results["H5/lower"]["BASE_PROXY"]["L2"]["shift_lift"]["7d"]["mean"] == pytest.approx(0)
    assert results["H5/lower"]["BASE_PROXY"]["L3"]["intended_signals"] == len(idx)
    json.dumps([results, folds], allow_nan=False)
