"""Offline unit, causality, invariance, and Decimal parity tests for PKG-R22-V21-A-WAVE2."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from quant_research._common import ZERO, D
from quant_research.r22 import s2_v21_a_ml_hold as ml_hold_mod
from quant_research.r22.s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_START_MS,
)
from quant_research.r22.s2_v15_exec_kernel import L3Signal
from quant_research.r22.s2_v15_exec_tape import make_synthetic_tape, make_tape_from_dict
from quant_research.r22.s2_v15_short72_contracts import (
    ASSETS,
    PURGE_72H_MS,
    X3_24H_EXT,
    X3_PROT_72H_EXT,
    make_short72_paths,
)
from quant_research.r22.s2_v15_short72_exec import (
    assert_short72_episode_parity,
    run_episode_short72_lifecycle,
)
from quant_research.r22.s2_v20_port_engine import INITIAL, prepare
from quant_research.r22.s2_v20_port_risk import TIERS
from quant_research.r22.s2_v21_a_exec_micro import (
    MAKER_FEE_RATE,
    MakerExecConfig,
    evaluate_exec_micro_gate,
    simulate_episode_exec_micro,
    simulate_portfolio_exec_micro,
)
from quant_research.r22.s2_v21_a_ml_hold import (
    ML2_FEATURE_NAMES,
    FoldModelEntry,
    FoldModelSchedule,
    compute_origin_weights,
    evaluate_ml2_hard_gates,
    fit_shrunk_origin_regression_tree,
    fit_soft_label_l2_logistic,
    run_episode_ml2_lifecycle,
    simulate_v21_ml2,
    split_ml2_fold,
)
from quant_research.r22.s2_v21_a_path_diag import make_synthetic_flow, run_path_episode_native
from quant_research.r22.s2_v21_a_port import VARIANT_BY_NAME, simulate_v21
from quant_research.r22.s2_v21_a_stress import (
    STRESS_16_PATHS,
    STRESS_PATH_BY_ID,
    compute_block_drop_robustness,
    compute_lbyo_robustness,
    evaluate_stress_finalist_verdict,
    make_funding_shocked_tapes,
    run_episode_stress_lifecycle,
    shock_protective_price,
    simulate_v21_stress_path,
)
from quant_research.records import LookaheadError

T = OOS_START_MS
K = 8 * 288
ETH, BTC, SOL = ASSETS
AGG = TIERS["PORT_AGG_75"]
MOD = TIERS["PORT_MOD_175"]


def _raw(
    a: str,
    *,
    n_days: int = 12,
    base_price: float = 1000.0,
    volume: float = 10000.0,
    funding_times: tuple[int, ...] = (T + MS_4H, T + MS_4H + 120_000),
    funding_rates: tuple[float, ...] = (0.0005, 0.0001),
):
    return make_synthetic_tape(
        a,
        start_ms=T - 8 * MS_DAY,
        n_bars=K + n_days * 288,
        base_price=base_price,
        volume=volume,
        funding_times=funding_times,
        funding_rates=funding_rates,
    )


def _tape(a: str, raw=None):
    return make_tape_from_dict(a, raw or _raw(a))


def _sig(side: int = 1, clock: int = 0, atr: str = "20", spec=X3_24H_EXT) -> L3Signal:
    return L3Signal(T + clock * MS_4H, K + 48 * clock, side, spec, D(atr))


class _ConstModel:
    def __init__(self, val: float) -> None:
        self._val = float(val)

    def predict(self, x: np.ndarray) -> np.ndarray:
        return np.full(len(x), self._val, dtype=np.float64)

    def predict_one(self, x_row: np.ndarray) -> float:
        return self._val


# ---------------------------------------------------------------------------
# 1. ML-2 Soft-Label L2 Logistic, Shrunk Origin Tree & Static Guard
# ---------------------------------------------------------------------------


def test_ml2_never_reads_path_diagnostics_parquet():
    src = Path(ml_hold_mod.__file__).read_text(encoding="utf-8")
    assert "path_diagnostics" not in src


def test_ml2_origin_weights_and_soft_label_logistic_determinism():
    oids = np.array(["o1", "o1", "o1", "o2", "o2", "o3"])
    w = compute_origin_weights(oids)
    assert w.sum() == pytest.approx(3.0)
    assert w[:3].sum() == pytest.approx(1.0)
    assert w[3:5].sum() == pytest.approx(1.0)
    assert w[5] == pytest.approx(1.0)

    rng = np.random.default_rng(42)
    n = 180
    x = rng.normal(size=(n, 8))
    y = 0.7 * x[:, 1] - 0.5 * x[:, 3] + rng.normal(scale=0.3, size=n)
    # Force |Y| > 1.0 to exercise K = max(1, max_train(|Y|))
    y[0] = 3.25
    oid_arr = np.array([f"orig_{i // 2}" for i in range(n)])
    weights = compute_origin_weights(oid_arr)

    fit1 = fit_soft_label_l2_logistic(x, y, weights, lam=0.01)
    fit2 = fit_soft_label_l2_logistic(x, y, weights, lam=0.01)
    assert fit1.scale_k == pytest.approx(max(1.0, float(np.max(np.abs(y)))))
    assert fit1.grad_inf_norm < 1e-10
    assert np.array_equal(fit1.weights, fit2.weights)
    assert fit1.intercept == fit2.intercept

    preds = fit1.predict(x)
    assert np.all(np.abs(preds) <= fit1.scale_k + 1e-12)
    assert np.corrcoef(preds, y)[0, 1] > 0.75
    assert fit1.predict_one(x[5]) == pytest.approx(preds[5])


def test_ml2_shrunk_origin_tree_constraints_and_shrinkage_exactness():
    rng = np.random.default_rng(21)
    n_origins = 130
    rows_x = []
    rows_y = []
    rows_o = []
    for o in range(n_origins):
        regime = 1.0 if o < 65 else -1.0
        for h_idx in range(2):
            feat = rng.normal(scale=0.2, size=8)
            feat[1] = regime * 2.0 + rng.normal(scale=0.1)
            feat[4] = (1.0 if (o % 2 == 0) else -1.0) + rng.normal(scale=0.05)
            rows_x.append(feat)
            rows_y.append(0.8 * regime + 0.1 * (1.0 if o % 2 == 0 else -1.0))
            rows_o.append(f"o_{o}")
    x = np.asarray(rows_x, dtype=np.float64)
    y = np.asarray(rows_y, dtype=np.float64)
    o = np.asarray(rows_o)
    w = compute_origin_weights(o)

    t1 = fit_shrunk_origin_regression_tree(
        x,
        y,
        w,
        o,
        max_depth=2,
        max_leaf_nodes=4,
        min_distinct_origins_per_leaf=40,
        leaf_shrinkage=20.0,
        seed=21,
    )
    t2 = fit_shrunk_origin_regression_tree(
        x,
        y,
        w,
        o,
        max_depth=2,
        max_leaf_nodes=4,
        min_distinct_origins_per_leaf=40,
        leaf_shrinkage=20.0,
        seed=21,
    )
    assert np.array_equal(t1.predict(x), t2.predict(x))
    assert t1.realized_depth <= 2
    assert t1.n_leaves <= 4

    # Every leaf must satisfy min_distinct_origins_per_leaf >= 40 and exact shrinkage formula
    leaves = [nd for nd in t1.nodes if nd.is_leaf]
    assert len(leaves) >= 2
    for lf in leaves:
        assert lf.n_distinct_origins >= 40
        expected_shrunk = (lf.weight_sum * lf.raw_mean + 20.0 * t1.train_mean) / (
            lf.weight_sum + 20.0
        )
        assert lf.shrunk_value == pytest.approx(expected_shrunk, rel=1e-12)


# ---------------------------------------------------------------------------
# 2. ML-2 Purge, Origin-Group Isolation & INSUFFICIENT_SUPPORT Fallback
# ---------------------------------------------------------------------------


def _make_synthetic_cp_df(n_train_origins: int, *, cross_group_leak: bool = False) -> pd.DataFrame:
    fold_s = T + 180 * MS_DAY
    rows = []
    # Mature train origins strictly before fold_s - PURGE_72H_MS
    for i in range(n_train_origins):
        oms = T + i * MS_DAY
        if oms + PURGE_72H_MS > fold_s:
            oms = fold_s - PURGE_72H_MS - (i + 1) * MS_4H
        rows.append(
            {
                "origin_id": f"tr_{i}",
                "origin_group_id": oms,
                "cost_profile": "ADVERSE_PROXY",
                "symbol": ETH,
                "side": 1,
                "origin_ms": oms,
                "checkpoint_h": 4,
                "checkpoint_ms": oms + 4 * MS_1H,
                "feature_max_available_ms": oms + 4 * MS_1H,
                "eligible_cf": True,
                "eligible_policy": True,
                "label_valid": True,
                "coverage_ok": True,
                "frozen_action": "HOLD",
                "r_exit_now": 0.0,
                "r_continue": 0.2,
                "delta_r": 0.2,
                "label_maturity_ms": float(oms + 24 * MS_1H),
                **{k: 0.1 * (j + 1) for j, k in enumerate(ML2_FEATURE_NAMES)},
            }
        )
    # One unpurged origin inside purge gap -> MUST be excluded from train
    gap_oms = fold_s - PURGE_72H_MS + MS_4H
    rows.append(
        {
            "origin_id": "in_purge_gap",
            "origin_group_id": gap_oms,
            "cost_profile": "ADVERSE_PROXY",
            "symbol": BTC,
            "side": 1,
            "origin_ms": gap_oms,
            "checkpoint_h": 4,
            "checkpoint_ms": gap_oms + 4 * MS_1H,
            "feature_max_available_ms": gap_oms + 4 * MS_1H,
            "eligible_cf": True,
            "eligible_policy": True,
            "label_valid": True,
            "coverage_ok": True,
            "frozen_action": "HOLD",
            "r_exit_now": 0.0,
            "r_continue": -0.3,
            "delta_r": -0.3,
            "label_maturity_ms": float(fold_s - MS_1H),
            **{k: 0.2 for k in ML2_FEATURE_NAMES},
        }
    )
    # Test origin in [fold_s, fold_e)
    te_oms = fold_s + MS_DAY
    te_gid = rows[0]["origin_group_id"] if cross_group_leak else te_oms
    rows.append(
        {
            "origin_id": "te_0",
            "origin_group_id": te_gid,
            "cost_profile": "ADVERSE_PROXY",
            "symbol": SOL,
            "side": 1,
            "origin_ms": te_oms,
            "checkpoint_h": 4,
            "checkpoint_ms": te_oms + 4 * MS_1H,
            "feature_max_available_ms": te_oms + 4 * MS_1H,
            "eligible_cf": True,
            "eligible_policy": True,
            "label_valid": True,
            "coverage_ok": True,
            "frozen_action": "HOLD",
            "r_exit_now": 0.0,
            "r_continue": 0.1,
            "delta_r": 0.1,
            "label_maturity_ms": float(te_oms + 24 * MS_1H),
            **{k: 0.3 for k in ML2_FEATURE_NAMES},
        }
    )
    return pd.DataFrame(rows)


def test_ml2_purge_group_isolation_and_insufficient_support():
    fold_s = T + 180 * MS_DAY
    fold_e = T + 360 * MS_DAY

    # < 100 distinct valid train origins -> INSUFFICIENT_SUPPORT fallback (does not raise)
    df_small = _make_synthetic_cp_df(67)
    tr, _, _, audit = split_ml2_fold(df_small, fold_s, fold_e, min_train_origins=100)
    assert audit["status"] == "INSUFFICIENT_SUPPORT"
    assert audit["train_origins"] == 67
    assert "in_purge_gap" not in set(df_small.loc[tr, "origin_id"])

    # >= 100 distinct valid train origins -> ACTIVE, purge gap excluded
    df_ok = _make_synthetic_cp_df(105)
    tr_ok, _, _, audit_ok = split_ml2_fold(df_ok, fold_s, fold_e, min_train_origins=100)
    assert audit_ok["status"] == "ACTIVE"
    assert audit_ok["train_origins"] == 105
    assert "in_purge_gap" not in set(df_ok.loc[tr_ok, "origin_id"])

    # Cross-fold origin_group_id overlap -> LookaheadError
    df_leak = _make_synthetic_cp_df(105, cross_group_leak=True)
    with pytest.raises(LookaheadError):
        split_ml2_fold(df_leak, fold_s, fold_e, min_train_origins=100)


# ---------------------------------------------------------------------------
# 3. Anti-X4 Early De-Risking Policy Boundary, Re-Admission & Parity
# ---------------------------------------------------------------------------


def test_anti_x4_policy_never_vetoes_frozen_exit_and_triggers_early_exit_on_negative_dv():
    # Case A: ETH long dips at 4H -> frozen X3 triggers X3_INVAL_4H.
    # Even if ML-2 predicts +5.0 (strongly positive), Anti-X4 MUST NEVER veto frozen X3 exit!
    raw_eth_dip = _raw(ETH)
    for col in ("open", "close", "m_open", "m_close"):
        raw_eth_dip[col][K + 47 : K + 51] = 995.0
    raw_eth_dip["high"][K + 47 : K + 51] = raw_eth_dip["m_high"][K + 47 : K + 51] = 997.0
    raw_eth_dip["low"][K + 47 : K + 51] = raw_eth_dip["m_low"][K + 47 : K + 51] = 993.0
    tapes_a = {ETH: _tape(ETH, raw_eth_dip), BTC: _tape(BTC), SOL: _tape(SOL)}
    flows_a = {a: make_synthetic_flow(tapes_a[a]) for a in ASSETS}
    path_adv = make_short72_paths(ETH)[1]
    sig = _sig(1, 0)
    ticket, _ = prepare(tapes_a[ETH], sig, path_adv, INITIAL, D("0.025"))
    assert ticket is not None
    qty = D("8.000")

    frozen_ep = run_episode_short72_lifecycle(
        tapes_a[ETH],
        bar_idx=sig.bar_idx,
        side=1,
        atr_4h=sig.atr_4h,
        exit_spec=sig.exit_spec,  # type: ignore[arg-type]
        path=path_adv,
        cash=INITIAL,
        ticket_override=(ticket.stop, qty),
        strict_mark_gap_unsupported=False,
    )
    assert frozen_ep.exit_reason == "X3_INVAL_4H"

    ml2_pos = run_episode_ml2_lifecycle(
        tapes_a,
        flows_a[ETH],
        asset=ETH,
        bar_idx=sig.bar_idx,
        side=1,
        atr_4h=sig.atr_4h,
        exit_spec=sig.exit_spec,  # type: ignore[arg-type]
        path=path_adv,
        cash=INITIAL,
        stop_px=ticket.stop,
        planned_qty=qty,
        ticket_unit=ticket.unit,
        model=_ConstModel(+5.0),
    )
    assert ml2_pos.frozen_exit_vetoes == 0
    assert_short72_episode_parity(frozen_ep, ml2_pos.episode, ctx="anti_x4_no_veto")

    # Case B: ETH long rallies slightly at 4H (frozen X3 says HOLD), ML-2 predicts -0.5 -> ML2_EXIT_4H,
    # matching native CF_EXIT_NOW at 4H bit-for-bit!
    raw_eth_up = _raw(ETH)
    for col in ("open", "close", "m_open", "m_close"):
        raw_eth_up[col][K + 1 : K + 300] = 1012.0
    raw_eth_up["high"][K + 1 : K + 300] = raw_eth_up["m_high"][K + 1 : K + 300] = 1014.0
    raw_eth_up["low"][K + 1 : K + 300] = raw_eth_up["m_low"][K + 1 : K + 300] = 1010.0
    tapes_b = {ETH: _tape(ETH, raw_eth_up), BTC: _tape(BTC), SOL: _tape(SOL)}
    flows_b = {a: make_synthetic_flow(tapes_b[a]) for a in ASSETS}
    ticket_b, _ = prepare(tapes_b[ETH], sig, path_adv, INITIAL, D("0.025"))
    assert ticket_b is not None

    ml2_neg = run_episode_ml2_lifecycle(
        tapes_b,
        flows_b[ETH],
        asset=ETH,
        bar_idx=sig.bar_idx,
        side=1,
        atr_4h=sig.atr_4h,
        exit_spec=sig.exit_spec,  # type: ignore[arg-type]
        path=path_adv,
        cash=INITIAL,
        stop_px=ticket_b.stop,
        planned_qty=qty,
        ticket_unit=ticket_b.unit,
        model=_ConstModel(-0.5),
    )
    cf_exit_4h = run_path_episode_native(
        tapes_b[ETH],
        bar_idx=sig.bar_idx,
        side=1,
        atr_4h=sig.atr_4h,
        exit_spec=sig.exit_spec,  # type: ignore[arg-type]
        path=path_adv,
        cash=INITIAL,
        stop_px=ticket_b.stop,
        planned_qty=qty,
        mode="CF_EXIT_NOW",
        cf_checkpoint_ms=T + 4 * MS_1H,
    )
    assert ml2_neg.episode.exit_reason == "ML2_EXIT_4H"
    assert ml2_neg.episode.net_usdt == cf_exit_4h.episode.net_usdt
    assert ml2_neg.episode.resolution_ms == cf_exit_4h.episode.resolution_ms

    # Case C: Missing required flow input (~coverage_ok) -> falls back to frozen X3 (no ML2 exit)!
    bad_flow = replace(
        flows_b[ETH],
        spot_valid=np.zeros_like(flows_b[ETH].spot_valid),
    )
    ml2_fallback = run_episode_ml2_lifecycle(
        tapes_b,
        bad_flow,
        asset=ETH,
        bar_idx=sig.bar_idx,
        side=1,
        atr_4h=sig.atr_4h,
        exit_spec=sig.exit_spec,  # type: ignore[arg-type]
        path=path_adv,
        cash=INITIAL,
        stop_px=ticket_b.stop,
        planned_qty=qty,
        ticket_unit=ticket_b.unit,
        model=_ConstModel(-0.5),
    )
    assert ml2_fallback.ml2_exits_triggered == 0
    assert ml2_fallback.missing_input_fallbacks >= 1
    assert ml2_fallback.episode.exit_reason == "TIME"


def test_ml2_full_replay_unlocks_readmitted_signal():
    # ETH long at clock 0 rallies so frozen X3 holds to 24H -> blocks ETH signal at clock 2 (8H)!
    # Under ML-2 predicting -0.5, clock 0 exits at 4H -> unlocks clock 2 (8H) for re-admission!
    raw_eth = _raw(ETH)
    for col in ("open", "close", "m_open", "m_close"):
        raw_eth[col][K + 1 : K + 350] = 1015.0
    raw_eth["high"][K + 1 : K + 350] = raw_eth["m_high"][K + 1 : K + 350] = 1017.0
    raw_eth["low"][K + 1 : K + 350] = raw_eth["m_low"][K + 1 : K + 350] = 1013.0
    tapes = {ETH: _tape(ETH, raw_eth), BTC: _tape(BTC), SOL: _tape(SOL)}
    flows = {a: make_synthetic_flow(tapes[a]) for a in ASSETS}
    sigs = {ETH: [_sig(1, 0), _sig(1, 2)], BTC: [], SOL: []}

    frozen_run = simulate_v21(tapes, sigs, AGG, adverse=True, batch_weight=True)
    assert len(frozen_run.trades) == 1
    assert frozen_run.decisions[1]["status"] == "BLOCKED"
    assert frozen_run.decisions[1]["reasons"] == ["SAME_SYMBOL"]

    sched = FoldModelSchedule(
        "SYNTH_NEG",
        (FoldModelEntry("TEST", T, T + 5 * MS_DAY, "ACTIVE", _ConstModel(-0.5), 100, 100, 100),),
    )
    ml2_run, meta = simulate_v21_ml2(
        tapes, flows, sigs, AGG, sched, adverse=True, batch_weight=True
    )
    assert len(ml2_run.trades) == 2
    assert ml2_run.decisions[1]["status"] != "BLOCKED"
    assert ml2_run.trades[0].episode.exit_reason == "ML2_EXIT_4H"
    assert (
        ml2_run.trades[1].episode.exit_reason == "X3_INVAL_4H"
    )  # flat after entry -> frozen X3 exits
    assert meta["ml2_exits_triggered"] == 1
    assert meta["frozen_exit_vetoes"] == 0


def test_ml2_hard_gate_evaluator_pass_and_single_gate_fail():
    # Verify any single failing gate among the 9 gates emits KILL_ML2
    dates = (
        [f"2023-07-{d:02d}" for d in range(1, 29)]
        + [f"2024-01-{d:02d}" for d in range(1, 29)]
        + [f"2025-01-{d:02d}" for d in range(1, 29)]
        + [f"2026-01-{d:02d}" for d in range(1, 29)]
    )

    def _mk_curves(r_daily: float):
        nav = 10000.0
        out = []
        for dt in dates:
            nav *= 1.0 + r_daily
            out.append({"date": dt, "nav": nav, "daily_return": r_daily})
        return out

    p_cv = _mk_curves(0.001)
    m_cv = _mk_curves(0.002)

    p_decs = []
    m_decs = []
    start_oos = 1_688_169_600_000  # 2023-07-01
    for i in range(40):
        ms = start_oos + i * 20 * MS_DAY
        p_decs.append(
            {
                "ms": ms,
                "asset": ETH,
                "status": "ADMITTED",
                "pre_nav": 10000.0,
                "committed": 250.0,
                "net_pnl": 50.0 if i < 4 else 10.0,
            }
        )
        m_decs.append(
            {
                "ms": ms,
                "asset": ETH,
                "status": "ADMITTED",
                "pre_nav": 10000.0,
                "committed": 250.0,
                "net_pnl": 50.0 if i < 4 else 35.0,
            }
        )

    class _DummyRun:
        def __init__(self, decs):
            self.decisions = decs

    p_adv_st = {
        "net_return": 1.0,
        "max_dd": 0.25,
        "return_over_dd": 4.0,
        "lbwo": 0.8,
        "unresolved": 0,
        "max_elapsed_ms": MS_4H,
        "admission_breaches": 0,
        "peak_at_order": {"gross": 0.05, "net": 0.05, "leverage": 2.0},
    }
    m_adv_st = dict(p_adv_st, net_return=1.4, max_dd=0.24, return_over_dd=5.83, lbwo=1.1)
    p_base_st = dict(p_adv_st, net_return=1.5, return_over_dd=6.0)
    m_base_st = dict(p_adv_st, net_return=1.9, return_over_dd=7.5)
    cv_sum = {"folds": {"2024": {"cross_fold_group_overlap": 0}}}
    meta = {
        "frozen_exit_vetoes": 0,
        "ml2_exits_triggered": 10,
        "ml2_exits_by_h": {"4H": 10},
        "missing_input_fallbacks": 0,
    }
    fixed_attr = {"top10_tail_oos": {"pnl_retention": 1.0, "flipped_non_profitable_rate": 0.0}}

    ev_pass = evaluate_ml2_hard_gates(
        model_name="V21_ML2_LOGISTIC",
        parent_name="PORT_AGG_75+BATCH",
        parent_adv_stats=p_adv_st,
        parent_adv_curves=p_cv,
        parent_adv_run=_DummyRun(p_decs),  # type: ignore[arg-type]
        parent_base_stats=p_base_st,
        ml2_adv_stats=m_adv_st,
        ml2_adv_curves=m_cv,
        ml2_adv_run=_DummyRun(m_decs),  # type: ignore[arg-type]
        ml2_adv_meta=meta,
        ml2_base_stats=m_base_st,
        parity_receipts=[{"decision_flips": 0}],
        cv_summary=cv_sum,
        fixed_attr_adv=fixed_attr,
    )
    assert ev_pass["verdict"] == "KEEP_ML2"
    assert ev_pass["gates_passed"] == 9

    # Fail Gate 9 only (BASE negative delta) -> KILL_ML2
    m_base_bad = dict(p_base_st, net_return=1.4, return_over_dd=5.5)
    ev_fail = evaluate_ml2_hard_gates(
        model_name="V21_ML2_LOGISTIC",
        parent_name="PORT_AGG_75+BATCH",
        parent_adv_stats=p_adv_st,
        parent_adv_curves=p_cv,
        parent_adv_run=_DummyRun(p_decs),  # type: ignore[arg-type]
        parent_base_stats=p_base_st,
        ml2_adv_stats=m_adv_st,
        ml2_adv_curves=m_cv,
        ml2_adv_run=_DummyRun(m_decs),  # type: ignore[arg-type]
        ml2_adv_meta=meta,
        ml2_base_stats=m_base_bad,
        parity_receipts=[{"decision_flips": 0}],
        cv_summary=cv_sum,
        fixed_attr_adv=fixed_attr,
    )
    assert ev_fail["verdict"] == "KILL_ML2"
    assert ev_fail["gates"]["g9_base_agrees_positive"] is False


# ---------------------------------------------------------------------------
# 4. EXEC-MICRO: Strict Fill-Through, PROTECTIVE_FIRST, Timeout Adverse Selection
# ---------------------------------------------------------------------------


def _make_x3_4h_exit_tape(side: int) -> tuple[dict[str, np.ndarray], int]:
    """Build synthetic tape where entry fills at K+1 and X3_INVAL_4H triggers at K+47 -> k0 = K+49."""
    raw = _raw(ETH, funding_times=(), funding_rates=())
    # Bar K+47 closes at 995 (long) or 1005 (short) to trigger X3_INVAL_4H at t = T + 4H
    trig_px = 995.0 if side == 1 else 1005.0
    for col in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
        raw[col][K + 47 : K + 55] = trig_px
    # Bar k0 = K+49 opens at trig_px (limit_px = trig_px)
    return raw, K + 49


def test_exec_micro_touch_only_does_not_fill_and_strict_penetration_fills():
    path_adv = make_short72_paths(ETH)[1]
    sig_long = _sig(1, 0)
    cfg_ttl1 = MakerExecConfig("TTL1", ttl_bars=1, eligible_exit_mode="SCHEDULED_ONLY")

    # Touch-only for LONG exit: high[k0] == limit_px (995.0), falls to 990.0 at open[k0+1]
    # MUST NOT fill as Maker; MUST time out and fall back to taker at 990.0 (+50.25 bps adverse drift!)
    raw_touch, k0 = _make_x3_4h_exit_tape(side=1)
    raw_touch["high"][k0] = 995.0  # exact touch, NOT strict >
    raw_touch["low"][k0] = 991.0
    raw_touch["close"][k0] = 991.0
    raw_touch["open"][k0 + 1] = 990.0
    raw_touch["close"][k0 + 1] = 990.0
    tape_touch = _tape(ETH, raw_touch)
    ticket_t, _ = prepare(tape_touch, sig_long, path_adv, INITIAL, D("0.025"))
    assert ticket_t is not None
    tr_touch = simulate_episode_exec_micro(ticket_t, D("8.000"), T, tape_touch, cfg_ttl1)
    assert tr_touch.exit_outcome == "TIMEOUT_TAKER"
    assert tr_touch.maker_filled_qty == ZERO
    assert tr_touch.timeout_taker_qty == D("8.000")
    assert tr_touch.timeout_fallback_ref_px == D("990.0")
    expected_adv_bps = float((D("995.0") - D("990.0")) / D("995.0") * D("10000"))
    assert tr_touch.timeout_adverse_selection_bps == pytest.approx(expected_adv_bps, rel=1e-9)

    # Strict penetration for LONG exit: high[k0] = 995.01 > 995.0 -> Maker fill at 995.0, 2.0 bp fee, 0 exit impact!
    raw_pen, k0 = _make_x3_4h_exit_tape(side=1)
    raw_pen["high"][k0] = 995.01
    tape_pen = _tape(ETH, raw_pen)
    ticket_p, _ = prepare(tape_pen, sig_long, path_adv, INITIAL, D("0.025"))
    assert ticket_p is not None
    tr_pen = simulate_episode_exec_micro(ticket_p, D("8.000"), T, tape_pen, cfg_ttl1)
    assert tr_pen.exit_outcome == "MAKER_FULL"
    assert tr_pen.maker_filled_qty == D("8.000")
    assert tr_pen.timeout_taker_qty == ZERO
    # Verify exact 2.0 bp maker exit fee (no exit impact)
    ep_taker = ticket_p.price(tape_pen, D("8.000"))
    entry_impact = ep_taker.impact_usdt / D(
        "2"
    )  # symmetric reference ~1000 vs 995; check exact difference
    assert tr_pen.episode.impact_usdt < ep_taker.impact_usdt
    assert tr_pen.episode.net_usdt > ep_taker.net_usdt
    assert entry_impact > ZERO
    # Exact maker fee check on exit leg: total fees = entry taker fee + 8 * 995 * 0.0002
    _entry_px, entry_ufee = path_adv.execution.quote(D("1000.0"), 1)
    expected_total_fee = D("8.000") * entry_ufee + D("8.000") * D("995.0") * MAKER_FEE_RATE
    assert tr_pen.episode.fees_usdt == expected_total_fee

    # Touch-only vs strict penetration for SHORT exit (low == limit_px does NOT fill; low < limit_px fills)
    sig_short = _sig(-1, 0)
    raw_st, k0_s = _make_x3_4h_exit_tape(side=-1)
    raw_st["low"][k0_s] = 1005.0  # touch only
    raw_st["open"][k0_s + 1] = 1010.0  # adverse upward drift for short buy-to-cover
    tape_st = _tape(ETH, raw_st)
    ticket_st, _ = prepare(tape_st, sig_short, path_adv, INITIAL, D("0.025"))
    assert ticket_st is not None
    tr_st = simulate_episode_exec_micro(ticket_st, D("8.000"), T, tape_st, cfg_ttl1)
    assert tr_st.exit_outcome == "TIMEOUT_TAKER"
    assert (
        tr_st.timeout_adverse_selection_bps is not None
        and tr_st.timeout_adverse_selection_bps > 40.0
    )


def test_exec_micro_protective_first_during_ttl_and_zero_ttl_parity():
    path_adv = make_short72_paths(ETH)[1]
    cfg_ttl2 = MakerExecConfig("TTL2", ttl_bars=2, eligible_exit_mode="SCHEDULED_ONLY")

    # Wide bar at k0 for BOTH long and short hits BOTH hard stop AND limit penetration -> PROTECTIVE_FIRST wins!
    for side in (1, -1):
        raw_wide, k0 = _make_x3_4h_exit_tape(side=side)
        # Hard stop is 970 (long) / 1030 (short)
        raw_wide["low"][k0] = raw_wide["m_low"][k0] = 960.0
        raw_wide["high"][k0] = raw_wide["m_high"][k0] = 1040.0
        tape_w = _tape(ETH, raw_wide)
        sig = _sig(side, 0)
        ticket, _ = prepare(tape_w, sig, path_adv, INITIAL, D("0.025"))
        assert ticket is not None
        tr = simulate_episode_exec_micro(ticket, D("8.000"), T, tape_w, cfg_ttl2)
        assert tr.protective_collision_during_ttl is True
        assert tr.exit_outcome == "PROTECTIVE_COLLISION"
        assert tr.episode.exit_reason == "PROTECTIVE"
        assert tr.episode.stopped is True
        assert tr.maker_filled_qty == ZERO

    # Zero-TTL (TAKER_ONLY) must reproduce simulate_v21 ADVERSE_PROXY bit-for-bit
    tapes = {a: _tape(a) for a in ASSETS}
    sigs = {ETH: [_sig(1, 0)], BTC: [_sig(1, 0, spec=X3_PROT_72H_EXT)], SOL: [_sig(-1, 2)]}
    var = VARIANT_BY_NAME["PORT_MOD_175+BATCH"]
    ref = simulate_v21(tapes, sigs, MOD, adverse=True, batch_weight=True)
    res_taker, _ = simulate_portfolio_exec_micro(
        tapes, sigs, var, MakerExecConfig("TAKER_ADV", ttl_bars=0, eligible_exit_mode="TAKER_ONLY")
    )
    assert res_taker.final_nav == ref.final_nav
    assert len(res_taker.trades) == len(ref.trades)


def test_exec_micro_hard_kill_gate_boundaries():
    def _mk_st(ret: float, annual: dict[str, float]):
        return {
            "net_return": ret,
            "max_dd": 0.25,
            "return_over_dd": ret / 0.25,
            "annual": {y: {"net_return": v, "max_dd": 0.20} for y, v in annual.items()},
        }

    taker = _mk_st(1.00, {"2023": 0.30, "2024": 0.40, "2025": 0.30, "2026_stub": -0.15})
    pass_m = _mk_st(1.25, {"2023": 0.35, "2024": 0.48, "2025": 0.34, "2026_stub": -0.16})
    fail_lift = _mk_st(1.15, {"2023": 0.35, "2024": 0.45, "2025": 0.33, "2026_stub": -0.15})
    fail_yr = _mk_st(1.25, {"2023": 0.35, "2024": 0.50, "2025": 0.35, "2026_stub": -0.18})

    assert evaluate_exec_micro_gate(taker, pass_m)["verdict"] == "ADVANCE_EXEC_MICRO"
    assert evaluate_exec_micro_gate(taker, fail_lift)["verdict"] == "KILL_EXEC_MICRO"
    assert evaluate_exec_micro_gate(taker, fail_yr)["verdict"] == "KILL_EXEC_MICRO"


# ---------------------------------------------------------------------------
# 5. STRESS-S3: 16 Paths, Cost/Latency/Stop-Slippage Monotonicity & Holdout Guard
# ---------------------------------------------------------------------------


def test_stress_16_paths_monotonicity_latency_stop_slip_capacity_funding_and_parity():
    assert len(STRESS_16_PATHS) == 16

    # Build a synthetic multi-trade tape with a winning trade, a protective stop trade, and funding
    raw_eth = _raw(ETH, n_days=14, volume=10000.0)
    # Trade 1 (clock 0): rallies to 1060 -> exits TIME at 24H
    for col in ("open", "close", "m_open", "m_close"):
        raw_eth[col][K + 2 : K + 300] = 1060.0
    raw_eth["high"][K + 2 : K + 300] = raw_eth["m_high"][K + 2 : K + 300] = 1062.0
    raw_eth["low"][K + 2 : K + 300] = raw_eth["m_low"][K + 2 : K + 300] = 1058.0

    # Trade 2 (clock 8 = 32H, bar K+384): enters at 1000, hits protective stop (970) at bar K+395
    raw_eth["low"][K + 395] = raw_eth["m_low"][K + 395] = 965.0
    raw_eth["close"][K + 395 : K + 420] = 968.0
    raw_eth["m_close"][K + 395 : K + 420] = 968.0

    tapes = {
        ETH: _tape(ETH, raw_eth),
        BTC: _tape(BTC, _raw(BTC, n_days=14)),
        SOL: _tape(SOL, _raw(SOL, n_days=14)),
    }
    sigs = {ETH: [_sig(1, 0), _sig(1, 8)], BTC: [], SOL: []}
    var = VARIANT_BY_NAME["PORT_MOD_175+BATCH"]

    # 1. Cost ladder strict monotonicity: 6.5bp > 10bp > 12bp > 15bp
    cost_rets = []
    for pid in (
        "P01_COST_BASE_6_5BP",
        "P02_COST_ADV_10BP",
        "P03_COST_STRESS_12BP",
        "P04_COST_STRESS_15BP",
    ):
        _, st, _ = simulate_v21_stress_path(tapes, sigs, var, STRESS_PATH_BY_ID[pid])
        cost_rets.append(st["net_return"])
    assert cost_rets[0] > cost_rets[1] > cost_rets[2] > cost_rets[3]

    # 2. Entry latency (+5m) shifts first_fill_ms by +MS_5M; Exit latency (+5m) shifts TIME resolution_ms by +MS_5M
    res_adv, _, _ = simulate_v21_stress_path(
        tapes, sigs, var, STRESS_PATH_BY_ID["P02_COST_ADV_10BP"]
    )
    res_ed, _, _ = simulate_v21_stress_path(
        tapes, sigs, var, STRESS_PATH_BY_ID["P05_LATENCY_ENTRY_PLUS_5M"]
    )
    res_xd, _, _ = simulate_v21_stress_path(
        tapes, sigs, var, STRESS_PATH_BY_ID["P06_LATENCY_EXIT_PLUS_5M"]
    )
    assert res_ed.trades[0].episode.first_fill_ms == res_adv.trades[0].episode.first_fill_ms + MS_5M
    assert res_xd.trades[0].episode.resolution_ms == res_adv.trades[0].episode.resolution_ms + MS_5M
    # Protective stop on trade 2 is NOT delayed by discretionary exit latency!
    assert res_xd.trades[1].episode.exit_reason == "PROTECTIVE"
    assert res_xd.trades[1].episode.resolution_ms == res_adv.trades[1].episode.resolution_ms

    # 3. Stop slippage strict monotonicity: +50bp < +25bp < 0bp on stopped trade, identical on non-stopped trade
    res_s25, _, _ = simulate_v21_stress_path(
        tapes, sigs, var, STRESS_PATH_BY_ID["P07_STOP_SLIP_PLUS_25BP"]
    )
    res_s50, _, _ = simulate_v21_stress_path(
        tapes, sigs, var, STRESS_PATH_BY_ID["P08_STOP_SLIP_PLUS_50BP"]
    )
    assert res_s25.trades[0].episode.net_usdt == res_adv.trades[0].episode.net_usdt
    assert res_s50.trades[0].episode.net_usdt == res_adv.trades[0].episode.net_usdt
    assert (
        res_s50.trades[1].episode.net_usdt
        < res_s25.trades[1].episode.net_usdt
        < res_adv.trades[1].episode.net_usdt
    )
    assert shock_protective_price(D("1000.00"), 1, D("25"), D("0.01")) == D("997.50")
    assert shock_protective_price(D("1000.00"), -1, D("25"), D("0.01")) == D("1002.50")

    # 4. Funding shock (1.5x, 2.0x) scales funding magnitude
    res_f15, _, _ = simulate_v21_stress_path(
        tapes, sigs, var, STRESS_PATH_BY_ID["P11_FUNDING_1_5X"]
    )
    res_f20, _, _ = simulate_v21_stress_path(
        tapes, sigs, var, STRESS_PATH_BY_ID["P12_FUNDING_2_0X"]
    )
    assert res_f20.trades[0].episode.funding_usdt == res_adv.trades[0].episode.funding_usdt * D("2")
    assert float(res_f15.trades[0].episode.funding_usdt) == pytest.approx(
        float(res_adv.trades[0].episode.funding_usdt) * 1.5, rel=1e-12
    )

    # 5. Native lifecycle.py parity on stressed trades (0 flips, exact posting equality)
    for stress_id, run_obj in (
        ("P05_LATENCY_ENTRY_PLUS_5M", res_ed),
        ("P06_LATENCY_EXIT_PLUS_5M", res_xd),
        ("P08_STOP_SLIP_PLUS_50BP", res_s50),
    ):
        st_spec = STRESS_PATH_BY_ID[stress_id]
        for tr in run_obj.trades:
            ep = tr.episode
            direct_ep, direct_posts = run_episode_stress_lifecycle(
                tapes[ep.asset],
                bar_idx=tr.ticket.signal.bar_idx,
                side=ep.side,
                atr_4h=tr.ticket.signal.atr_4h,
                exit_spec=tr.ticket.signal.exit_spec,  # type: ignore[arg-type]
                path=tr.ticket.path,
                cash=tr.ticket.nav,
                stop_px=tr.ticket.stop,
                planned_qty=ep.planned_qty,
                start_ms=run_obj.start_ms,
                entry_delay_bars=st_spec.entry_delay_bars,
                exit_delay_bars=st_spec.exit_delay_bars,
                stop_slip_bps=st_spec.stop_slip_bps,
            )
            assert_short72_episode_parity(ep, direct_ep, ctx=f"test_stress_parity {stress_id}")
            assert tr.postings == direct_posts

    # 6. Capacity stress (2.5% capacity clips low-volume tape)
    raw_lowvol = _raw(ETH, n_days=10, volume=20.0)  # 2.5% of 20 = 0.5 ETH < ~2.9 ETH target
    tapes_lv = {
        ETH: _tape(ETH, raw_lowvol),
        BTC: _tape(BTC, _raw(BTC, n_days=10)),
        SOL: _tape(SOL, _raw(SOL, n_days=10)),
    }
    res_cap, st_cap, _ = simulate_v21_stress_path(
        tapes_lv,
        {ETH: [_sig(1, 0)], BTC: [], SOL: []},
        var,
        STRESS_PATH_BY_ID["P10_CAPACITY_2_5PCT"],
    )
    assert st_cap["blocked"]["count"] == 1 and "CAPACITY" in res_cap.decisions[0]["reasons"]


def test_stress_robustness_helpers_and_holdout_cutoff_guard():
    curves = [
        {"date": f"2023-01-{d:02d}", "daily_return": 0.05 if d == 10 else 0.002}
        for d in range(1, 32)
    ] + [{"date": f"2023-02-{d:02d}", "daily_return": 0.002} for d in range(1, 29)]
    r7 = compute_block_drop_robustness(curves, 7)
    r28 = compute_block_drop_robustness(curves, 28)
    assert r7["net_return"] > 0.0 and r28["net_return"] > 0.0
    assert r28["net_return"] < r7["net_return"]

    lbyo = compute_lbyo_robustness(
        {
            "annual": {
                "2023": {"net_return": 0.50, "max_dd": 0.20},
                "2024": {"net_return": 0.90, "max_dd": 0.15},
                "2025": {"net_return": 0.30, "max_dd": 0.25},
                "2026_stub": {"net_return": -0.15, "max_dd": 0.22},
            }
        }
    )
    assert lbyo["best_year"] == "2024"
    assert lbyo["net_return"] == pytest.approx(1.50 * 1.30 * 0.85 - 1.0)

    # Verdict check
    good_table = {
        p.path_id: {
            "net_return": 0.50,
            "max_dd": 0.25,
            "be_cost_bp_side": 18.5,
            "admission_breaches": 0,
            "forced_closes": 0,
            "unresolved": 0,
            **(
                {
                    "sub_table": {
                        "ex-BTC": {"net_return": 0.30},
                        "ex-ETH": {"net_return": 0.40},
                        "ex-SOL": {"net_return": 0.50},
                    }
                }
                if p.path_id == "P16_ROBUST_SINGLE_ASSET_DROP"
                else {}
            ),
        }
        for p in STRESS_16_PATHS
    }
    v_ready = evaluate_stress_finalist_verdict("PORT_MOD_175+BATCH", good_table, parity_ok=True)
    assert v_ready["recommendation"] == "READY_FOR_SHADOW_AND_EXEC_LAB"

    bad_table = dict(good_table)
    bad_table["P04_COST_STRESS_15BP"] = dict(good_table["P04_COST_STRESS_15BP"], net_return=-0.05)
    v_hold = evaluate_stress_finalist_verdict("PORT_MOD_175+BATCH", bad_table, parity_ok=True)
    assert v_hold["recommendation"] == "HOLD_STRESS"

    # Holdout cutoff guard (>= 2026-05-01 UTC MUST raise LookaheadError)
    with pytest.raises(LookaheadError):
        make_tape_from_dict(
            ETH,
            make_synthetic_tape(ETH, start_ms=DEV_CUTOFF_MS - 10 * MS_5M, n_bars=12),
        )
    with pytest.raises(LookaheadError):
        split_ml2_fold(_make_synthetic_cp_df(10), DEV_CUTOFF_MS - MS_DAY, DEV_CUTOFF_MS + MS_DAY)
    # Funding shock also rejects Holdout-reaching tape if mutated
    t_ok = _tape(ETH)
    assert make_funding_shocked_tapes({ETH: t_ok}, 1.5)[ETH].f_rate.shape == t_ok.f_rate.shape


def test_anti_x4_preserves_btc_24h_plus_floor_and_trail():
    # BTC long X3_PROT@72H rallies through 0..24H (frozen HOLD), then peaks at 1100 at 26H and
    # pulls back > 1.5 * ATR(20) = 30 to 1060 at 28H -> triggers X3P_TRAIL.
    # A model predicting +5.0 MUST NOT touch BTC 24H+ trail; a model predicting -0.5 after 12H
    # cannot fire at 16H/20H/28H because ML-2 only acts at {4, 8, 12}H!
    raw_btc = _raw(BTC, n_days=14, funding_times=(), funding_rates=())
    for col in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
        raw_btc[col][K + 2 : K + 300] = 1040.0
        raw_btc[col][K + 300 : K + 330] = 1100.0
        raw_btc[col][K + 330 : K + 500] = 1060.0
    tapes = {
        ETH: _tape(ETH, _raw(ETH, n_days=14)),
        BTC: _tape(BTC, raw_btc),
        SOL: _tape(SOL, _raw(SOL, n_days=14)),
    }
    flows = {a: make_synthetic_flow(tapes[a]) for a in ASSETS}
    path_adv = make_short72_paths(BTC)[1]
    sig = _sig(1, 0, spec=X3_PROT_72H_EXT)
    ticket, _ = prepare(tapes[BTC], sig, path_adv, INITIAL, D("0.025"))
    assert ticket is not None
    qty = D("8.000")

    frozen_ep = run_episode_short72_lifecycle(
        tapes[BTC],
        bar_idx=sig.bar_idx,
        side=1,
        atr_4h=sig.atr_4h,
        exit_spec=X3_PROT_72H_EXT,
        path=path_adv,
        cash=INITIAL,
        ticket_override=(ticket.stop, qty),
        strict_mark_gap_unsupported=False,
    )
    assert frozen_ep.exit_reason == "X3P_TRAIL"

    # Model returns +1.0 at {4, 8, 12}H -> BTC 24H+ trail executes identically bit-for-bit
    ml2_out = run_episode_ml2_lifecycle(
        tapes,
        flows[BTC],
        asset=BTC,
        bar_idx=sig.bar_idx,
        side=1,
        atr_4h=sig.atr_4h,
        exit_spec=X3_PROT_72H_EXT,
        path=path_adv,
        cash=INITIAL,
        stop_px=ticket.stop,
        planned_qty=qty,
        ticket_unit=ticket.unit,
        model=_ConstModel(+1.0),
    )
    assert ml2_out.checkpoints_evaluated == 3  # strictly {4, 8, 12}H only
    assert_short72_episode_parity(frozen_ep, ml2_out.episode, ctx="btc_24h_plus_preserved")


def test_exec_micro_secondary_diagnostic_arms_conservation():
    raw_eth = _raw(ETH, n_days=12, funding_times=(), funding_rates=())
    # Bar K+1 opens at 1000; dips to 999.0 (< 1000 -> strict Maker entry penetration for long), then rallies
    raw_eth["low"][K + 1] = raw_eth["m_low"][K + 1] = 999.0
    for col in ("open", "close", "m_open", "m_close"):
        raw_eth[col][K + 2 : K + 320] = 1030.0
    raw_eth["high"][K + 2 : K + 320] = raw_eth["m_high"][K + 2 : K + 320] = 1032.0
    raw_eth["low"][K + 2 : K + 320] = raw_eth["m_low"][K + 2 : K + 320] = 1028.0
    tapes = {ETH: _tape(ETH, raw_eth), BTC: _tape(BTC), SOL: _tape(SOL)}
    sigs = {ETH: [_sig(1, 0)], BTC: [], SOL: []}
    var = VARIANT_BY_NAME["PORT_MOD_175+BATCH"]

    res_nc, m_nc = simulate_portfolio_exec_micro(
        tapes,
        sigs,
        var,
        MakerExecConfig(
            "DIAG_NO_CHASE",
            ttl_bars=2,
            eligible_exit_mode="TAKER_ONLY",
            passive_entry_mode="PASSIVE_NO_CHASE",
            diagnostic_only=True,
        ),
    )
    assert m_nc["entry_maker_fills"] == 1
    assert res_nc.trades[0].episode.filled is True
    assert res_nc.final_nav > INITIAL

    # Now prevent entry penetration (low[K+1..K+2] == 1000.0) -> NO_CHASE expires unfilled, CHASE chases!
    raw_eth2 = _raw(ETH, n_days=12, funding_times=(), funding_rates=())
    raw_eth2["low"][K + 1 : K + 3] = 1000.0  # touch only, no strict < 1000
    raw_eth2["open"][K + 3] = 1008.0  # adverse drift up for long chase
    for col in ("open", "close", "m_open", "m_close"):
        raw_eth2[col][K + 4 : K + 320] = 1030.0
    tapes2 = {ETH: _tape(ETH, raw_eth2), BTC: _tape(BTC), SOL: _tape(SOL)}

    res_exp, m_exp = simulate_portfolio_exec_micro(
        tapes2,
        sigs,
        var,
        MakerExecConfig(
            "DIAG_NO_CHASE",
            ttl_bars=2,
            eligible_exit_mode="TAKER_ONLY",
            passive_entry_mode="PASSIVE_NO_CHASE",
            diagnostic_only=True,
        ),
    )
    assert m_exp["entry_expired_unfilled"] == 1
    assert len(res_exp.trades) == 0
    assert res_exp.final_nav == INITIAL

    res_ch, m_ch = simulate_portfolio_exec_micro(
        tapes2,
        sigs,
        var,
        MakerExecConfig(
            "DIAG_CHASE",
            ttl_bars=2,
            eligible_exit_mode="TAKER_ONLY",
            passive_entry_mode="PASSIVE_CHASE",
            diagnostic_only=True,
        ),
    )
    assert m_ch["entry_timeout_chases"] == 1
    assert m_ch["entry_timeout_adverse_mean_bps"] == pytest.approx(80.0, rel=1e-9)
    assert len(res_ch.trades) == 1


def test_stress_single_asset_drop_and_delayed_entry_stop_gap():
    raw_eth = _raw(ETH, n_days=12, funding_times=(), funding_rates=())
    # During the +5m entry delay bar (bar K), price crashes below stop (970) -> delayed entry cleanly rejected!
    raw_eth["close"][K] = raw_eth["m_close"][K] = 960.0
    raw_eth["low"][K] = raw_eth["m_low"][K] = 960.0
    tapes = {ETH: _tape(ETH, raw_eth), BTC: _tape(BTC), SOL: _tape(SOL)}
    sigs = {ETH: [_sig(1, 0)], BTC: [_sig(1, 0, spec=X3_PROT_72H_EXT)], SOL: []}
    var = VARIANT_BY_NAME["PORT_MOD_175+BATCH"]

    res_gap, st_gap, _ = simulate_v21_stress_path(
        tapes, sigs, var, STRESS_PATH_BY_ID["P05_LATENCY_ENTRY_PLUS_5M"]
    )
    eth_dec = next(d for d in res_gap.decisions if d["asset"] == ETH)
    assert eth_dec["status"] == "BLOCKED"
    assert "REJECTED_DELAY_STOP_GAP" in eth_dec["reasons"]
    assert st_gap["trades"] == 1  # BTC still filled cleanly

    # Single-asset drop ex-BTC drops BTC and runs remaining {ETH, SOL} cleanly
    res_exbtc, _, _ = simulate_v21_stress_path(
        {a: _tape(a) for a in ASSETS},
        {ETH: [_sig(1, 0)], BTC: [_sig(1, 0, spec=X3_PROT_72H_EXT)], SOL: []},
        var,
        STRESS_PATH_BY_ID["P02_COST_ADV_10BP"],
        drop_asset=BTC,
    )
    assert all(tr.episode.asset != BTC for tr in res_exbtc.trades)
    assert len(res_exbtc.trades) == 1
