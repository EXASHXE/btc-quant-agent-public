"""Deterministic H6R2 regression checks, with opt-in read-only Round 1 parity."""

import hashlib
import json
import os
from decimal import Decimal

import numpy as np
import pytest
from quant_research.r22.s2_h6_data import BAR, CLOCK, END, HOUR, PURGE, january
from quant_research.r22.s2_h6_features import NAMES
from quant_research.r22.s2_h6_paths import MENU
from quant_research.r22.s2_v15_policy_account import Replay
from quant_research.r22.s2_v15_policy_data import (
    ARMS,
    BREAK,
    COMP,
    DISLOC,
    GROUPS,
    REJECT,
    VERSION,
    design,
    load_x0,
    populations,
)
from quant_research.r22.s2_v15_policy_evaluation import account, lead, shifts
from quant_research.r22.s2_v15_policy_fit import charge, mature, select, targets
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


def test_single_slot_risk_and_no_future_filter():
    d = data()
    d["valid"][0] = False
    budgets = []

    def replay(i, a, cost, nav, risk):
        budgets.append(risk)
        return {
            "resolution_ms": d["time"][i] + 5 * HOUR,
            "net_usdt": risk,
            "filled": True,
            "unresolved_tail": False,
            "mark_gap_flag": i == 0,
            "turnover": 100,
            "fees": 0,
            "impact": 0,
            "funding": 0,
            "margin_hours": 1,
        }

    out = account(d, np.arange(4), np.full(4, 2), "BASE_PROXY", replay)
    assert budgets == [100, 101] and out["nav"] == 10201
    assert out["displaced"] == 2 and out["gap_episodes"] == 1
    assert lead(out, {"nav": 10000, "weekly": {}})["ex_best_week_usdt"] == 0


def test_native_replay_prior_volume_timing_and_funding():
    d = data()
    d["contract_ms"] = PURGE
    n = 200
    t = d["time"][0] + np.arange(-1, n - 1) * BAR
    tape = {p + k: np.full(n, 100.0) for p in ("", "m_") for k in ("open", "low", "high", "close")}
    tape.update(time=t, volume=np.full(n, 10000.0), ft=t[[4]], f_funding_rate=np.array([0.001]))
    run = Replay("ETHUSDT", tape, d)
    result = run(0, 2, "BASE_PROXY", Decimal(10000), Decimal(100))
    assert result["filled"] and result["funding"] < 0
    assert result["resolution_ms"] == t[146]
    assert result["net_usdt"] == result["funding"] - result["fees"] - result["impact"]
    tape["volume"][2] = 0
    assert run(0, 2, "BASE_PROXY", Decimal(10000), Decimal(100)) == result
    tape["volume"][1:3] = 0
    assert not run(0, 2, "BASE_PROXY", Decimal(10000), Decimal(100))["filled"]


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

    def replay(i, a, cost, nav, risk):
        return {
            "resolution_ms": int(d["time"][i] + 12 * HOUR),
            "net_usdt": 1 if a == 2 else 0,
            "filled": True,
            "unresolved_tail": False,
            "mark_gap_flag": False,
            "turnover": 100,
            "fees": 0,
            "impact": 0,
            "funding": 0,
            "margin_hours": 1,
        }

    results = runner.evaluate(d, f, idx, rho, signals, replay)
    assert results["H5/lower"]["BASE_PROXY"]["L2"]["shift_lift"]["7d"]["mean"] == pytest.approx(0)
    assert results["H5/lower"]["BASE_PROXY"]["L3"]["displaced"] > 0
    json.dumps([results, folds], allow_nan=False)
