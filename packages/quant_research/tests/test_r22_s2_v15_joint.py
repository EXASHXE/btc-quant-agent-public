"""Offline JOINT contracts. Synthetic paths only."""

import json
from copy import deepcopy
from itertools import pairwise
from types import SimpleNamespace

import numpy as np
import pytest
from quant_research.r22 import s2_v15_joint_model as model
from quant_research.r22.s2_v15_cont_contracts import BO, COSTS, PURGE, paths
from quant_research.r22.s2_v15_cont_model import QUARTERS, split
from quant_research.r22.s2_v15_exec_contracts import DEV_CUTOFF_MS, MS_4H, OOS_START_MS
from quant_research.r22.s2_v15_exec_tape import (
    build_clock_grid_4h,
    make_synthetic_tape,
    make_tape_from_dict,
)
from quant_research.r22.s2_v15_exit_eval import evaluate_19shift_null
from quant_research.r22.s2_v15_joint_cache import CONFIG, calendar, paired, parity
from quant_research.r22.s2_v15_joint_eval import ADV, QX, null, select, shift_index
from quant_research.r22.s2_v15_policy_data import COMP, DISLOC, NAMES
from quant_research.r22.s2_v15_risk_reval_contracts import write_json_strict


def times():
    return np.arange(1640995200000, DEV_CUTOFF_MS, MS_4H)


def test_calendar_and_maturity():
    t = times()
    mask = calendar(t)
    assert (t[mask][0], t[mask][-1], mask.sum()) == (OOS_START_MS, 1777406400000, 7284)
    assert PURGE == 180600000
    assert t[mask][-1] + PURGE < DEV_CUTOFF_MS
    with pytest.raises(ValueError):
        calendar(t + 1)
    with pytest.raises(ValueError):
        calendar(np.delete(t, -20))
    coverage = np.zeros(len(t), int)
    for _, b, e in model.OUTER:
        train, test, audit = split(t, b, e)
        assert audit["overlap"] == audit["violations"] == 0
        assert t[train].max() + PURGE <= b <= t[test].min()
        coverage += test
    np.testing.assert_array_equal(coverage, mask)
    for b, e in pairwise(QUARTERS):
        train, test, audit = split(t, b, e, inner=True)
        assert audit["overlap"] == audit["violations"] == 0
        assert t[train].max() + PURGE <= b <= t[test].min()
        assert t[test].max() + PURGE <= e


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("case", ["stop", "gap", "time", "invalidate"])
@pytest.mark.parametrize("asset", ["ETHUSDT", "BTCUSDT", "SOLUSDT"])
def test_native_managed_ticket(side, case, asset):
    raw = make_synthetic_tape(asset)
    i = 16 * 48
    if case == "stop":
        key = "low" if side > 0 else "high"
        raw[key][i + 3] = raw["m_" + key][i + 3] = 1000 - side * 15
    if case == "gap":
        raw["m_close"][i + 3] = np.nan
    if case == "time":
        raw["close"][i:] += side
        raw["m_close"][i:] += side
    tape = make_tape_from_dict(asset, raw)
    grid = build_clock_grid_4h(tape, eval_start_ms=OOS_START_MS)
    costs = paths(tape.asset)
    kw, episodes = paired(tape, grid, 0, side, costs)
    parity(tape, costs, kw, episodes)
    assert CONFIG.max_leverage == 5
    for e in episodes:
        assert e.filled and e.budget == 250 and e.planned_qty == kw["ticket_override"][1]
        assert e.stopped == (case == "stop")
        assert e.mark_gap_exposed == (case == "gap")
        if case == "time":
            assert e.exit_reason == "TIME"
        if case == "invalidate":
            assert e.exit_reason.startswith("X3_INVAL")


@pytest.mark.parametrize("hybrid,menu", [(False, model.ACTIONS), (True, (1, 2, 3))])
def test_constant_utility_and_ties(hybrid, menu):
    rng = np.random.default_rng(1)
    x = rng.normal(size=(125, 5))
    x[0, 2] = 1e8
    x[1::3, 3] = np.nan
    y = np.broadcast_to(np.arange(len(menu)) * 0.5 - 0.25, (100, len(menu)))
    preds = model.predictions(x[:100], y, x[100:], menu, hybrid, model.GRID)
    np.testing.assert_array_equal(preds, np.broadcast_to(y[0], preds.shape))
    score = np.array([[1, 0, 1, 0, 1, 0], [1, 1, 1, 0, 1, 0], [0, 0, -1, -1, -1, -1]])
    assert model.choose(score, model.ACTIONS).tolist() == [1, 0, 0]


def test_side_alignment_and_missingness():
    x = np.array([[1, 3, 4, np.nan, 0, 0, 0, 1]] * 2)
    out = model.orient(
        x, ["r24", "sigma", "m2_stretch_high_atr", "m2_stretch_low_atr"], np.array([1, -1])
    )
    np.testing.assert_equal(out[1], [-1, 3, np.nan, 4, 0, 0, 1, 0, -1])
    np.testing.assert_equal(out[0, :-1], x[0])


def test_future_labels_and_thresholds_do_not_change_meta_decisions(monkeypatch):
    # Use the complete first two quarterly fits, including challenger and jackknife.
    t = times()
    monkeypatch.setattr(model, "OUTER", model.OUTER[:1])
    monkeypatch.setattr(model, "QUARTERS", QUARTERS[:3])
    rng = np.random.default_rng(31)
    side = rng.choice([-1, 1], len(t)) * (np.arange(len(t)) % 3 == 0)
    f = {
        k: rng.normal(size=len(t))
        for k in (*NAMES, COMP, DISLOC, "m1_breakout_dir_12", "m1_prior_comp_active")
    }
    y = np.zeros((len(t), 7))
    y[:, 3] = f["r24"] + 0.2
    y[:, -3] = -f["r24"] + 0.2
    rhos = {k: {"rho": 0.002} for k in QUARTERS[:3]}

    def run():
        return model.fit(t, f, np.ones(len(t), bool), y, np.zeros_like(y), rhos, "H5", BO, side)

    a, info = run()
    q, _ = model.q40_sides(t, f[COMP], side)
    future = t + PURGE > OOS_START_MS
    y[future] = 1000
    f[COMP][(t < OOS_START_MS) & future] += 100
    f["sigma"][(t < OOS_START_MS) & future] += 500
    b, changed = run()
    q2, _ = model.q40_sides(t, f[COMP], side)
    first = (t >= OOS_START_MS) & (t < model.OUTER[0][2])
    np.testing.assert_array_equal(q[first], q2[first])
    for k in a:
        np.testing.assert_array_equal(a[k], b[k])
        assert not np.any(a[k][side[calendar(t)] == 0])
    prefix = "HYB_FILTER_X3:" + BO + ":H5_META"
    assert 0 < np.count_nonzero(a[prefix + ":META_TOPQ40"]) < np.count_nonzero(side[first])
    for k in ("calibration", "topq40_threshold", "vol_median", "family", "ridge_lambda"):
        assert info[prefix]["2023"][k] == changed[prefix]["2023"][k]


def test_intact_null_matches_reference_and_preserves_joint_actions():
    t = times()
    t = t[calendar(t)]
    rng = np.random.default_rng(5)
    side = rng.integers(-1, 2, len(t))
    labels = rng.normal(size=(len(t), 9))
    labels[:, 0] = 0
    ref = evaluate_19shift_null(
        SimpleNamespace(time=t),
        side,
        "X0@24H",
        COSTS[0],
        oos_full_day_mask=calendar(t),
        x0_arrays={"base_net_r": labels},
        adaptive_outcomes={},
        train_sel_by_year={},
    )
    idx = shift_index(t)
    net = model.managed(
        {"base_net_r": labels}, {"base_net_r": labels[:, 1:3]}, "base_net_r", len(t)
    )
    actual = null(t, side * 2, net, idx)
    assert actual["rank_of_20"] == ref["cand_rank_of_20"]
    np.testing.assert_allclose(actual["shift_means"], ref["null_shift_means"])
    assert actual["paired_lift"]["t_7d"] == pytest.approx(ref["t_7d"])
    for _, b, e in model.OUTER:
        rows = np.flatnonzero((t >= b) & (t < e))
        for s in idx:
            np.testing.assert_array_equal(np.sort(s[rows]), rows)
            np.testing.assert_array_equal(s[rows] % 6, rows % 6)


def test_bar_and_simplest_rule():
    learned = "NML_JOINT:H5:lower"
    result = {}
    for name in (*model.PEERS, QX, learned):
        result[name] = {"L2": {}, "L3": {}}
        for cost in COSTS:
            result[name]["L2"][cost] = {
                "mean": 0.01,
                "null": {"paired_lift": {"mean": 0.001, "t_7d": 1.01}},
            }
            result[name]["L3"][cost] = {
                "net_return": 0 if name in model.PEERS else 0.1,
                "lbwo": dict.fromkeys((*model.PEERS, QX), 0.02),
            }
    assert select(result)["winner"] == QX
    result[learned]["L3"][ADV]["net_return"] = 0.2
    assert select(result)["winner"] == QX
    result[learned]["L2"][ADV]["mean"] = 0.02
    assert select(result)["winner"] == learned
    result[learned]["L3"][ADV]["lbwo"][QX] = 0
    assert select(result)["winner"] == QX
    # Beating a fixed exit does not justify replacing a stronger rule with its clone.
    fixed = model.Q40 + ":X0@12H"
    result[fixed] = deepcopy(result[QX])
    result[learned]["L3"][ADV]["lbwo"][fixed] = 0.03
    assert select(result)["winner"] == fixed
    result.pop(fixed)
    result[learned]["L3"][ADV]["lbwo"][model.CONST] = 0
    result[QX]["L2"][ADV]["null"]["paired_lift"]["t_7d"] = 1
    assert select(result)["winner"] == model.CASH


def test_json_strict(tmp_path):
    path = tmp_path / "report.json"
    write_json_strict(path, {"cash": None})
    for invalid in (float("nan"), float("inf")):
        with pytest.raises(ValueError):
            write_json_strict(path, {"bad": invalid})
    assert json.loads(path.read_text()) == {"cash": None}


def test_gap_bar_and_annual_peer_lead():
    data = {}
    for name in (*model.PEERS, QX):
        data[name] = {"L2": {}, "L3": {}}
        for cost in COSTS:
            two = {"mean": 0.02, "null": {"paired_lift": {"mean": 0.01, "t_7d": 2.0}}}
            three = {
                "net_return": 0.2 if name == QX else 0.0,
                "lbwo": dict.fromkeys(model.PEERS, 0.02),
            }
            data[name]["L2"][cost] = {**two, "gap_free": deepcopy(two)}
            data[name]["L3"][cost] = {**three, "gap_free": deepcopy(three)}
    assert select(data)["winner"] == QX
    data[QX]["L3"][ADV]["gap_free"]["lbwo"][model.MOM] = -0.01
    assert select(data)["winner"] == model.CASH
    assert data[QX]["failures"] == ["gap sensitivity"]


def test_cross_asset_cash_and_concurrent_drawdowns():
    from quant_research.r22.s2_v15_joint_report import (
        ASSETS,
        MS_DAY,
        STUB_2026_START_MS,
        diagnostics,
    )

    first = STUB_2026_START_MS // MS_DAY
    inputs = {}
    for a, ret in zip(ASSETS, (0.01, 0.02, 0.0), strict=True):
        inputs[a] = {
            "selected_weekly": {ADV: {"1": ret, "2": -ret}},
            "selected_daily": {ADV: [[first - 1, 100], [first, 100 * (1 - ret)], [first + 1, 101]]},
        }
    result = diagnostics(inputs, ADV)
    assert result["correlation"][0][1] == pytest.approx(1.0)
    assert result["correlation"][0][2] is None
    assert result["overlap_days"]["ETHUSDT/BTCUSDT"] == 1
    assert result["three_way_days"] == 0
    assert result["weekly_equal_weight"]["net_return"] == pytest.approx(-0.0001)


def test_identical_tape_accounts_preserve_policy_names():
    from quant_research.r22.s2_v15_joint_eval import GX, level_three

    tape = make_tape_from_dict("ETHUSDT", make_synthetic_tape())
    grid = build_clock_grid_4h(tape, eval_start_ms=OOS_START_MS)
    tapes = {k: np.zeros(1, np.int8) for k in (*model.PEERS, GX, QX)}
    tapes[QX][0] = 3
    result = {k: {"L3": {}} for k in tapes}
    weeks = level_three(tape, grid, np.array([0]), tapes, np.ones(1, bool), result)
    assert set(weeks) == set(COSTS)
    for k, row in result.items():
        assert row["L3"][ADV]["policy"] == k
        assert row["L3"][ADV]["filled_trades"] == int(k == QX)
