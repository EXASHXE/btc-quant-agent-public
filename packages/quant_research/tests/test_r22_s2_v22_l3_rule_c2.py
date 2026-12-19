"""Offline Unit & Causality Tests for PKG-R22-L3-RULE-C2 (Stage 4A Rule Alphas L3, C2 & Stress)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
from quant_research._common import D
from quant_research.r22.exec_lab.contracts import DataDomain
from quant_research.r22.s2_v15_exec_contracts import ADVERSE_PROXY_COST, MS_5M, make_v15_path
from quant_research.r22.s2_v15_exec_kernel import L3Signal
from quant_research.r22.s2_v15_short72_contracts import SHORT72_CONFIG, X3_24H_EXT
from quant_research.r22.s2_v21_a_stress import run_episode_stress_lifecycle
from quant_research.r22.s2_v22_a2_engine import (
    RISK_TIERS,
    DailyLossConfig,
    PolicyCallbacks,
    UnifiedEngineConfig,
    run_unified_replay,
)
from quant_research.r22.s2_v22_ac_run import FIX_START_MS, make_synthetic_tape
from quant_research.r22.s2_v22_l3_rule_c2 import (
    make_btc_min_notional_100_schedules,
    select_mechanical_forward_schedule,
)
from quant_research.r22.s2_v22_l3_stats import (
    EFFECTIVE_SOL_EXIT_LABEL,
    L3_IMMUTABLE_COUNTERS,
    L3TrialLedger,
    compute_corrected_chronological_lbyo,
    compute_daily_risk_metrics,
    evaluate_l3_simultaneous_mbb,
)
from quant_research.r22.s2_v22_l3_stress import (
    DelayedExitFillPolicy,
    ImmediateTakerExitFillPolicy,
)


def test_corrected_chronological_lbyo_recomputes_true_peak_to_trough_dd() -> None:
    """Corrected LBYO must recompound remaining chronological daily returns and recompute MaxDD."""
    # 2023 drops -20% at end; 2024 booms +100% (best year); 2025 drops another -25% right at start!
    # Naive per-year max(DD_2023, DD_2025) would report 25%, missing the cross-year compounded -40% DD!
    curves = [
        {"date": "2023-06-01", "daily_return": 0.0},
        {"date": "2023-12-31", "daily_return": -0.20},
        {"date": "2024-06-01", "daily_return": 1.00},
        {"date": "2025-01-02", "daily_return": -0.25},
        {"date": "2025-12-31", "daily_return": 0.50},
    ]
    res = compute_corrected_chronological_lbyo(curves)
    assert res["best_year"] == "2024"
    # Remaining path: 1.0 -> 0.80 -> 0.60 (-40% peak-to-trough!) -> 0.90 (-10% net)
    assert math.isclose(res["max_dd"], 0.40, rel_tol=1e-9)
    assert math.isclose(res["net_return"], -0.10, rel_tol=1e-9)
    assert res["remaining_years"] == ["2023", "2025"]


def test_ac02_mechanical_forward_selection_has_zero_same_fold_leakage() -> None:
    """Mutating a future fold's returns MUST NOT alter selections for any earlier or same fold."""
    dates = ["2023-06-01", "2024-06-01", "2025-06-01", "2026-02-01"]
    periods = ["2023", "2024", "2025", "2026_stub"]

    def _mk(vals_map: dict[str, list[float]]) -> dict[str, dict[str, object]]:
        return {
            k: {
                "dates": dates,
                "periods": periods,
                "log_returns": np.asarray(v, dtype=np.float64),
            }
            for k, v in vals_map.items()
        }

    base_map = {
        "P": [0.10, 0.10, 0.10, 0.10],
        "CLK_R_ANY_HI_UNI125": [0.10, 0.25, 0.05, 0.30],
        "CLK_R_MEAN": [0.10, 0.15, 0.30, 0.01],
        "CONST_SYNC_ANY_HI": [0.10, 0.12, 0.10, 0.10],
        "CONST_SYNC_MEAN": [0.10, 0.12, 0.10, 0.10],
        "ALPHA_04_E": [0.15, 0.08, 0.12, 0.10],
    }
    s1 = select_mechanical_forward_schedule(_mk(base_map))
    assert s1["alpha01_fold_choice"]["2023"] == "P"
    assert s1["alpha01_fold_choice"]["2024"] == "CLK_R_ANY_HI_UNI125"
    # 2025 chooses based strictly on 2024: ANY_HI beat CONST_SYNC by +0.13 vs MEAN +0.03
    assert s1["alpha01_fold_choice"]["2025"] == "CLK_R_ANY_HI_UNI125"
    # 2026 chooses based strictly on 2024+2025: MEAN cum 0.45 vs CONST 0.22 (+0.23) > ANY_HI 0.30 (+0.08)
    assert s1["alpha01_fold_choice"]["2026_stub"] == "CLK_R_MEAN"
    # E in 2024 uses 2023 (+0.05 > 0 -> True)
    assert s1["alpha04_period_use_e"]["2024"] is True

    # Perturb 2025 and 2026_stub heavily: 2023, 2024, and 2025 choices MUST stay bit-identical!
    pert_map = {k: list(v) for k, v in base_map.items()}
    pert_map["CLK_R_ANY_HI_UNI125"][2] = -5.0
    pert_map["CLK_R_ANY_HI_UNI125"][3] = -5.0
    pert_map["ALPHA_04_E"][2] = -5.0
    pert_map["ALPHA_04_E"][3] = -5.0
    s2 = select_mechanical_forward_schedule(_mk(pert_map))
    assert s2["alpha01_fold_choice"]["2023"] == s1["alpha01_fold_choice"]["2023"]
    assert s2["alpha01_fold_choice"]["2024"] == s1["alpha01_fold_choice"]["2024"]
    assert s2["alpha01_fold_choice"]["2025"] == s1["alpha01_fold_choice"]["2025"]
    assert s2["alpha04_period_use_e"]["2024"] == s1["alpha04_period_use_e"]["2024"]
    assert s2["alpha04_period_use_e"]["2025"] == s1["alpha04_period_use_e"]["2025"]


def test_trial_ledger_reconciles_from_prior_10_and_enforces_single_charge(tmp_path: Path) -> None:
    """AC-02 trial ledger preserves immutable counters and charges each new family at most once."""
    led = L3TrialLedger()
    assert led.prior_m_v21 == 10
    assert led.m_v21_cumulative == 10

    r1 = led.log(
        event="eval",
        stage="RULE_L3",
        family_id="ALPHA-01_CLOCK_R",
        variant_id="ANY_HI",
        charge_if_new_family=True,
        verdict="INCONCLUSIVE",
    )
    r2 = led.log(
        event="eval",
        stage="RULE_L3",
        family_id="ALPHA-01_CLOCK_R",
        variant_id="MEAN",
        charge_if_new_family=True,
        verdict="INCONCLUSIVE",
    )
    r3 = led.log(
        event="eval",
        stage="RULE_L3",
        family_id="ALPHA_01_04_JOINT",
        variant_id="JOINT",
        charge_if_new_family=True,
        verdict="INCONCLUSIVE",
    )
    assert r1["m_v21_increment"] == 1
    assert r2["m_v21_increment"] == 0
    assert r3["m_v21_increment"] == 1
    assert led.m_v21_package_delta == 2
    assert led.m_v21_cumulative == 12
    assert led.summary()["within_rule_l3_budget"] is True
    assert led.summary()["within_pre_final_qa_cap"] is True
    assert EFFECTIVE_SOL_EXIT_LABEL == "SOL_X3_PROT@72H"
    assert L3_IMMUTABLE_COUNTERS["M_global"] == 34

    out = tmp_path / "exploration_log.jsonl"
    led.write_jsonl(out)
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3
    assert rows[-1]["m_v21_cumulative"] == 12


def test_btc_min_notional_100_schedule_override() -> None:
    """BTC 100 USDT sensitivity modifies only BTCUSDT min_notional while preserving ETH/SOL."""
    sched = make_btc_min_notional_100_schedules()
    btc = sched["BTCUSDT"].resolve(FIX_START_MS)
    eth = sched["ETHUSDT"].resolve(FIX_START_MS)
    sol = sched["SOLUSDT"].resolve(FIX_START_MS)
    assert btc is not None and btc.min_notional == D("100")
    assert eth is not None and eth.min_notional == D("20")
    assert sol is not None and sol.min_notional == D("5")


def test_simultaneous_mbb_and_daily_risk_metrics_deterministic() -> None:
    """Simultaneous MBB produces deterministic CIs and daily risk captures ES95 & streaks."""
    dates = [f"2024-01-{d:02d}" for d in range(1, 31)] + [f"2024-02-{d:02d}" for d in range(1, 29)]
    rng = np.random.default_rng(42)
    pos = np.full(len(dates), 0.01, dtype=np.float64) + rng.normal(0.0, 0.002, len(dates))
    zero = np.zeros(len(dates), dtype=np.float64)
    res1 = evaluate_l3_simultaneous_mbb(
        {"POS": pos, "ZERO": zero}, dates, periods_subset=("2024",), selectable_names=("POS", "ZERO")
    )
    res2 = evaluate_l3_simultaneous_mbb(
        {"POS": pos, "ZERO": zero}, dates, periods_subset=("2024",), selectable_names=("POS", "ZERO")
    )
    assert res1["mbb"]["14d"]["contrasts"]["POS"]["sim_ci95_lo"] > 0.0
    assert res1["mbb"]["14d"]["contrasts"]["POS"]["robust_positive_sim"] is True
    assert res1["mbb"]["14d"]["contrasts"]["POS"]["sim_ci95_lo"] == res2["mbb"]["14d"]["contrasts"]["POS"]["sim_ci95_lo"]

    rets = np.asarray([-0.04, -0.02, -0.01, 0.03, -0.07, 0.02], dtype=np.float64)
    navs = 10000.0 * np.cumprod(1.0 + rets)
    rm = compute_daily_risk_metrics(rets, navs, 10000.0)
    assert rm["worst_loss_streak_days"] == 3
    assert rm["days_ge_3_5pct_loss"] == 2
    assert rm["days_ge_6pct_loss"] == 1
    assert math.isclose(rm["worst_day"], -0.07)


def test_delayed_exit_and_entry_fill_policies_match_native_lifecycle_zero_diff() -> None:
    """Independent two-implementation parity: DelayedExitFillPolicy & ImmediateTakerExitFillPolicy
    on ``run_unified_replay`` MUST match native ``run_episode_stress_lifecycle`` to 0E-19.
    """
    # ETH LONG enters at t0 (bar 1), survives to 4H (bar 48 close=995 -> triggers X3_INVAL_4H!).
    # Under +5m exit delay, bar 49 (t0+4H..t0+4H05m) stays open (price=1005), fills at bar 50 open=1012!
    ov = {
        0: {"open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0},
        2: {"open": 1001.0, "high": 1002.0, "low": 1000.0, "close": 1001.0},
        3: {"open": 1003.0, "high": 1004.0, "low": 1002.0, "close": 1003.0},
        48: {"open": 998.0, "high": 999.0, "low": 994.0, "close": 995.0},
        49: {"open": 1005.0, "high": 1006.0, "low": 1004.0, "close": 1005.0},
        50: {"open": 1012.0, "high": 1013.0, "low": 1011.0, "close": 1012.0},
    }
    tape = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=ov)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    path_adv = make_v15_path("ETHUSDT", cost=ADVERSE_PROXY_COST, config=SHORT72_CONFIG)

    # 1) Exit delay +5m parity
    u_exit = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            asset_paths={"ETHUSDT": path_adv},
        ),
        callbacks=PolicyCallbacks(fill=DelayedExitFillPolicy(delay_bars=1)),
    )
    assert len(u_exit.trades) == 1
    tr_ex = u_exit.trades[0]
    direct_ex, _ = run_episode_stress_lifecycle(
        tape,
        bar_idx=1,
        side=1,
        atr_4h=D("10"),
        exit_spec=X3_24H_EXT,
        path=path_adv,
        cash=D("10000"),
        stop_px=tr_ex.ticket.stop,
        planned_qty=tr_ex.episode.planned_qty,
        start_ms=FIX_START_MS,
        exit_delay_bars=1,
    )
    assert tr_ex.episode.exit_reason == direct_ex.exit_reason == "X3_INVAL_4H"
    assert tr_ex.episode.resolution_ms == direct_ex.resolution_ms == FIX_START_MS + 50 * MS_5M
    assert tr_ex.episode.net_usdt == direct_ex.net_usdt

    # 2) Entry delay +5m parity
    from dataclasses import replace

    path_entry_del = make_v15_path(
        "ETHUSDT",
        cost=ADVERSE_PROXY_COST,
        config=replace(SHORT72_CONFIG, activation_ms=MS_5M + SHORT72_CONFIG.activation_ms),
    )
    u_ent = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            asset_paths={"ETHUSDT": path_entry_del},
        ),
        callbacks=PolicyCallbacks(fill=ImmediateTakerExitFillPolicy()),
    )
    assert len(u_ent.trades) == 1
    tr_en = u_ent.trades[0]
    direct_en, _ = run_episode_stress_lifecycle(
        tape,
        bar_idx=1,
        side=1,
        atr_4h=D("10"),
        exit_spec=X3_24H_EXT,
        path=path_adv,
        cash=D("10000"),
        stop_px=tr_en.ticket.stop,
        planned_qty=tr_en.episode.planned_qty,
        start_ms=FIX_START_MS,
        entry_delay_bars=1,
    )
    assert tr_en.episode.first_fill_ms == direct_en.first_fill_ms
    assert tr_en.episode.exit_reason == direct_en.exit_reason
    assert tr_en.episode.net_usdt == direct_en.net_usdt


def test_ac03_d2_intrabar_vs_close5m_trigger_distinction() -> None:
    """AC-03: Intrabar adverse mark breach triggers D2 even when 5m close recovers above threshold."""
    # ETH LONG enters at bar 2 open=1000 (stop=950 via ATR=33.3 -> large size so a 4% drop hits >3.5% NAV)
    # Use tier O (2.5% risk) with tight stop=990 (ATR=6.67 -> ~25 ETH -> 15 USDT drop = -375 USDT = -3.75% NAV!)
    # Bar 3 has low=985 (stop NOT hit if stop=980; Wait: stop=980, risk=2.5% => qty = 250 / 20.5 = 12.19 ETH;
    # At mark low=960 -> unrealized loss = -487 USDT = -4.87% > 3.5%, but stop=950 NOT hit; close recovers to 995!)
    ov = {
        0: {"open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0},
        3: {
            "open": 1000.0,
            "high": 1000.0,
            "low": 988.0,
            "close": 998.0,
            "m_open": 1000.0,
            "m_high": 1000.0,
            "m_low": 960.0,
            "m_close": 998.0,
        },
        4: {"open": 998.0, "high": 998.0, "low": 998.0, "close": 998.0},
    }
    tape = make_synthetic_tape("ETHUSDT", 20, base_price=1000.0, overrides=ov)
    # ATR=15 -> stop = 1000 - 22.5 = 977.5 (NOT hit by perp low=988, while m_low=960 breaches 3.5% NAV!)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("15"), D("990"), D("900"))

    res_close = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(
                mode="D2", limit_fraction=D("0.035"), adverse_intrabar_mark_check=False
            ),
            verify_exec_lab_safety=True,
        ),
    )
    res_ib = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(
                mode="D2", limit_fraction=D("0.035"), adverse_intrabar_mark_check=True
            ),
            verify_exec_lab_safety=True,
        ),
    )
    locks_close = sum(1 for e in res_close.daily_loss_events if e["kind"] == "RISK_LOCK_SET")
    locks_ib = sum(1 for e in res_ib.daily_loss_events if e["kind"] == "RISK_LOCK_SET")
    assert locks_close == 0
    assert locks_ib == 1
    assert res_ib.safety_audit["exec_lab_conserved"] is True
    assert res_ib.trades[0].episode.exit_reason == "DAILY_LOSS_D2_FLATTEN"


def test_score_unified_l3_arbitrary_initial_cash_restores_metrics_globals() -> None:
    """score_unified_l3 supports non-10k compounding balances and restores V2.0 globals."""
    from quant_research.r22 import s2_v20_port_metrics as v20m
    from quant_research.r22.s2_v22_l3_stats import score_unified_l3

    ov = {
        0: {"open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0},
        48: {"open": 998.0, "high": 999.0, "low": 994.0, "close": 995.0},
    }
    tape = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=ov)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    cfg = UnifiedEngineConfig(
        tier=RISK_TIERS["P"],
        adverse=True,
        initial_cash=D("500"),
        start_ms=FIX_START_MS,
        data_domain=DataDomain.SYNTHETIC_EXECUTION,
        require_dev_calendar=False,
    )
    res = run_unified_replay({"ETHUSDT": tape}, {"ETHUSDT": [sig]}, cfg)
    summary, curves, _ = score_unified_l3(
        res, {"ETHUSDT": tape}, cfg.tier.spec, arm_id="P:500", cost_profile="ADVERSE_PROXY"
    )
    assert math.isclose(summary["initial_cash"], 500.0)
    assert math.isclose(summary["final_nav"], float(res.final_nav), rel_tol=1e-9)
    assert len(curves) >= 1
    assert v20m.INITIAL == D("10000")
    assert math.isclose(v20m.CASH, 10000.0)


def test_deferred_entry_safety_shadow_uses_decision_close_no_overfill() -> None:
    """Deferred t+5m entry (ALPHA-04 E) aligns safety_engine ref_px to decision_close (zero overfill)."""
    from quant_research.r22.s2_v22_a2_callbacks import RejectionConfirmEntryPolicy

    # Bar 0 (signal bar): rejection candle (close=1000, long upper wick high=1020 -> top_wick_ratio > 0.45)
    # Bar 1 (t0..t0+5m wait bar): closes higher at 1004 (> ch12_high=990, stop=985 not crossed)
    # Wait close (1004) != t0 sig_close (1000); using stale sig_close in safety_engine caused qty mismatch/overfill.
    ov = {
        0: {"open": 995.0, "high": 1020.0, "low": 994.0, "close": 1000.0},
        1: {"open": 1000.0, "high": 1005.0, "low": 999.0, "close": 1004.0},
        2: {"open": 1004.0, "high": 1005.0, "low": 1003.0, "close": 1004.0},
        3: {"open": 1004.0, "high": 1005.0, "low": 1003.0, "close": 1004.0},
        48: {"open": 998.0, "high": 999.0, "low": 994.0, "close": 995.0},
    }
    tape = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=ov)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    res = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            initial_cash=D("500"),
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            verify_exec_lab_safety=True,
        ),
        callbacks=PolicyCallbacks(entry=RejectionConfirmEntryPolicy()),
    )
    assert len(res.trades) == 1
    assert res.trades[0].episode.filled
    assert res.safety_audit["exec_lab_conserved"] is True
    assert res.decisions[0].get("confirm_ms") == FIX_START_MS + MS_5M


def test_safety_entry_qty_mismatch_fails_closed(monkeypatch) -> None:
    """Fail-closed: entry admission qty mismatch between safety_engine and engine MUST raise."""
    from dataclasses import replace

    import pytest
    from quant_research.r22.exec_lab.contracts import IntentKind
    from quant_research.r22.exec_lab.state_machine import (
        ExecutionSafetyEngine,
        StateMachineViolationError,
    )

    orig_admit = ExecutionSafetyEngine.admit_and_reserve_order

    def _tampered_admit(self, *args, **kwargs):
        res = orig_admit(self, *args, **kwargs)
        sig = kwargs.get("signal") if "signal" in kwargs else args[0]
        if (
            res.admitted
            and res.order_request is not None
            and sig.intent_kind == IntentKind.ENTRY
        ):
            bad_req = replace(res.order_request, qty=res.order_request.qty + D("0.001"))
            return replace(res, order_request=bad_req)
        return res

    monkeypatch.setattr(ExecutionSafetyEngine, "admit_and_reserve_order", _tampered_admit)

    ov = {
        0: {"open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0},
        48: {"open": 998.0, "high": 999.0, "low": 994.0, "close": 995.0},
    }
    tape = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=ov)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))

    with pytest.raises(StateMachineViolationError, match="exec_lab safety qty mismatch"):
        run_unified_replay(
            {"ETHUSDT": tape},
            {"ETHUSDT": [sig]},
            UnifiedEngineConfig(
                tier=RISK_TIERS["P"],
                adverse=True,
                start_ms=FIX_START_MS,
                data_domain=DataDomain.SYNTHETIC_EXECUTION,
                require_dev_calendar=False,
                verify_exec_lab_safety=True,
            ),
        )


def test_deferred_entry_passes_exact_decision_close_and_expires_cleanly_on_reentry(
    monkeypatch,
) -> None:
    """Negative & provenance path for ALPHA-04 deferred entry:
    (1) Confirmed deferred entry passes decision_close (bar 1 close) rather than stale sig_close;
    (2) Re-entry inside channel on the 5m wait bar expires cleanly with zero safety admissions.
    """
    from quant_research.r22.exec_lab.contracts import IntentKind
    from quant_research.r22.exec_lab.state_machine import ExecutionSafetyEngine
    from quant_research.r22.s2_v22_a2_callbacks import RejectionConfirmEntryPolicy

    observed_ref_px: list[object] = []
    orig_admit = ExecutionSafetyEngine.admit_and_reserve_order

    def _spy_admit(self, *args, **kwargs):
        sig = kwargs.get("signal") if "signal" in kwargs else args[0]
        if sig.intent_kind == IntentKind.ENTRY:
            observed_ref_px.append(sig.decision_mid)
        return orig_admit(self, *args, **kwargs)

    monkeypatch.setattr(ExecutionSafetyEngine, "admit_and_reserve_order", _spy_admit)

    # Case 1: Confirmed deferred entry with distinct bar-1 close (1004 != sig_close 1000)
    ov_confirm = {
        0: {"open": 995.0, "high": 1020.0, "low": 994.0, "close": 1000.0},
        1: {"open": 1000.0, "high": 1005.0, "low": 999.0, "close": 1004.0},
        2: {"open": 1004.0, "high": 1005.0, "low": 1003.0, "close": 1004.0},
        48: {"open": 998.0, "high": 999.0, "low": 994.0, "close": 995.0},
    }
    tape_confirm = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=ov_confirm)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    run_unified_replay(
        {"ETHUSDT": tape_confirm},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            initial_cash=D("500"),
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            verify_exec_lab_safety=True,
        ),
        callbacks=PolicyCallbacks(entry=RejectionConfirmEntryPolicy()),
    )
    assert observed_ref_px == [D("1004")]

    # Case 2: Wait bar falls back inside ch12_high (988 <= 990) -> expires, zero entry admissions
    observed_ref_px.clear()
    ov_expire = {
        0: {"open": 995.0, "high": 1020.0, "low": 994.0, "close": 1000.0},
        1: {"open": 1000.0, "high": 1001.0, "low": 987.0, "close": 988.0},
    }
    tape_expire = make_synthetic_tape("ETHUSDT", 20, base_price=1000.0, overrides=ov_expire)
    res_exp = run_unified_replay(
        {"ETHUSDT": tape_expire},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            initial_cash=D("500"),
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            verify_exec_lab_safety=True,
        ),
        callbacks=PolicyCallbacks(entry=RejectionConfirmEntryPolicy()),
    )
    assert len(res_exp.trades) == 0
    assert observed_ref_px == []
    assert res_exp.safety_audit["exec_lab_conserved"] is True


def test_ac03_intrabar_mark_negative_paths_d1_no_flatten_and_below_limit_no_lock() -> None:
    """Negative paths for AC-03 adverse_intrabar_mark_check:
    (1) D1 locks on intrabar breach without flattening the existing position;
    (2) Intrabar drawdown strictly below limit_fraction does NOT trigger a false lock.
    """
    ov = {
        0: {"open": 1000.0, "high": 1000.0, "low": 1000.0, "close": 1000.0},
        3: {
            "open": 1000.0,
            "high": 1000.0,
            "low": 988.0,
            "close": 998.0,
            "m_open": 1000.0,
            "m_high": 1000.0,
            "m_low": 960.0,
            "m_close": 998.0,
        },
        4: {"open": 998.0, "high": 998.0, "low": 998.0, "close": 998.0},
        48: {"open": 998.0, "high": 999.0, "low": 994.0, "close": 995.0},
    }
    tape = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=ov)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("15"), D("990"), D("900"))

    # (1) D1 at 3.5%: intrabar mark (~-4.4% NAV) sets lock, does NOT flatten existing position
    res_d1 = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(
                mode="D1", limit_fraction=D("0.035"), adverse_intrabar_mark_check=True
            ),
            verify_exec_lab_safety=True,
        ),
    )
    locks_d1 = sum(1 for e in res_d1.daily_loss_events if e["kind"] == "RISK_LOCK_SET")
    assert locks_d1 == 1
    assert len(res_d1.trades) == 1
    assert res_d1.trades[0].episode.exit_reason == "X3_INVAL_4H"
    assert res_d1.safety_audit["exec_lab_conserved"] is True

    # (2) D2 at 6.0%: intrabar drawdown (~-4.4% NAV) is below 6.0% -> zero false locks
    res_hi = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(
                mode="D2", limit_fraction=D("0.060"), adverse_intrabar_mark_check=True
            ),
            verify_exec_lab_safety=True,
        ),
    )
    locks_hi = sum(1 for e in res_hi.daily_loss_events if e["kind"] == "RISK_LOCK_SET")
    assert locks_hi == 0
    assert len(res_hi.trades) == 1
    assert res_hi.trades[0].episode.exit_reason == "X3_INVAL_4H"
    assert res_hi.safety_audit["exec_lab_conserved"] is True

