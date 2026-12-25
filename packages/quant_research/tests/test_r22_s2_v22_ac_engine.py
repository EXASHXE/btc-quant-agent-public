"""Unit, fixture, invariant, callback, and C1 Maker tests for PKG-R22-AC-ENGINE."""

from __future__ import annotations

from pathlib import Path

import pytest
from quant_research._common import ZERO, D, ResearchError
from quant_research.r22.exec_lab.contracts import (
    DEV_CUTOFF_MS,
    DataDomain,
    DomainAccessError,
    ExecutionDisabledError,
    StateMachineViolationError,
)
from quant_research.r22.exec_lab.filters import (
    BTCUSDT_MIN_NOTIONAL_100_FIXTURE,
    HISTORICAL_FILTER_SCHEDULES,
    FilterSchedule,
)
from quant_research.r22.s2_v15_exec_contracts import MS_4H, MS_5M, MS_DAY
from quant_research.r22.s2_v15_exec_kernel import L3Signal
from quant_research.r22.s2_v15_short72_contracts import X3_24H_EXT
from quant_research.r22.s2_v22_a2_callbacks import (
    ClockLevelRRiskPolicy,
    ClockRFoldParams,
    RejectionConfirmEntryPolicy,
    Xfast2x5mExitPolicy,
    build_alpha02_callbacks,
    compute_t0_candle_stats,
)
from quant_research.r22.s2_v22_a2_engine import (
    DAILY_LOSS_FRONTIER,
    RISK_TIERS,
    DailyLossConfig,
    PolicyCallbacks,
    UnifiedEngineConfig,
    _DailyLossLockController,
    run_unified_replay,
)
from quant_research.r22.s2_v22_ac_run import (
    FIX_START_MS,
    make_synthetic_tape,
    run_independent_fixtures_suite,
)
from quant_research.r22.s2_v22_c1_maker import (
    CausalMakerConfig,
    CausalMakerFillPolicy,
    quantize_post_only_limit_adverse,
)

# ---------------------------------------------------------------------------
# 1. All 6 Independent Hand-Priced & Native-Event Fixtures
# ---------------------------------------------------------------------------


def test_all_six_independent_hand_priced_fixtures_pass(tmp_path: Path) -> None:
    rep = run_independent_fixtures_suite(tmp_path)
    assert rep["total_count"] == 6
    assert rep["passed_count"] == 6
    assert rep["all_fixtures_passed"] is True
    for name, f in rep["fixtures"].items():
        assert f["passed"] is True, f"Fixture {name} failed: {f}"


# ---------------------------------------------------------------------------
# 2. Explicit Risk Tiers, Never-Round-Up & D1/D2 Daily-Loss Mechanics
# ---------------------------------------------------------------------------


def test_explicit_risk_tiers_binding_and_never_round_up_min_notional() -> None:
    # Verify exact tier specs
    assert RISK_TIERS["P"].sync_risk == D("0.0175")
    assert RISK_TIERS["P"].isolated_risk == D("0.00875")
    assert RISK_TIERS["O"].sync_risk == D("0.025")
    assert RISK_TIERS["O"].isolated_risk == D("0.025")
    assert RISK_TIERS["AGG+Batch"].sync_risk == D("0.025")
    assert RISK_TIERS["AGG+Batch"].isolated_risk == D("0.0125")

    # Small balance (500 USDT) with BTCUSDT min_notional=100 sensitivity fixture:
    # Wide ATR -> raw risk qty < 0.001 or notional < 100 -> MUST reject, NEVER round up!
    tape = make_synthetic_tape("BTCUSDT", 20, base_price=90000.0, volume=1000.0)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("4000"), D("89000"), D("80000"))
    scheds = dict(HISTORICAL_FILTER_SCHEDULES)
    scheds["BTCUSDT"] = FilterSchedule("BTCUSDT", (BTCUSDT_MIN_NOTIONAL_100_FIXTURE,))
    res = run_unified_replay(
        {"BTCUSDT": tape},
        {"BTCUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            initial_cash=D("500"),
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            filter_schedules=scheds,
        ),
    )
    assert res.decisions[0]["status"] == "BLOCKED"
    assert len(res.trades) == 0
    assert res.final_cash == D("500")


def test_d1_preserves_open_position_while_d2_flattens_and_cancels_pending() -> None:
    # Multi-asset shared-margin D1 vs D2 test at exact 3.5% frontier:
    # ETH and SOL both enter at t0 (bar 1, fill bar 2 @ 1000 / 100) with 2.5% risk each (stops 850 / 85).
    # At bar 10, both drop 80% toward stop (880 / 88) -> ~4.0% combined unrealized loss (>= 3.5%)
    # while NEITHER stop is touched!
    # Later Day-1 BTC signal at t0+4H must be BLOCKED in both D1 and D2.
    # D1 keeps ETH & SOL open to recover at bar 48; D2 flattens both early at bar 12!
    t_eth_ov = {
        10: {"open": 1000.0, "high": 1000.0, "low": 880.0, "close": 880.0},
        12: {"open": 880.0, "high": 880.0, "low": 880.0, "close": 880.0},
        48: {"open": 1050.0, "high": 1050.0, "low": 1050.0, "close": 1050.0},
    }
    t_sol_ov = {
        10: {"open": 100.0, "high": 100.0, "low": 88.0, "close": 88.0},
        12: {"open": 88.0, "high": 88.0, "low": 88.0, "close": 88.0},
        48: {"open": 105.0, "high": 105.0, "low": 105.0, "close": 105.0},
    }
    tape_eth = make_synthetic_tape("ETHUSDT", 300, base_price=1000.0, overrides=t_eth_ov)
    tape_sol = make_synthetic_tape("SOLUSDT", 300, base_price=100.0, overrides=t_sol_ov)
    tape_btc = make_synthetic_tape("BTCUSDT", 300, base_price=20000.0)
    sig_eth = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("100"), D("990"), D("900"))  # stop = 850
    sig_sol = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("99"), D("90"))  # stop = 85
    sig_btc = L3Signal(FIX_START_MS + MS_4H, 49, 1, X3_24H_EXT, D("200"), D("19900"), D("19000"))

    res_d1 = run_unified_replay(
        {"ETHUSDT": tape_eth, "SOLUSDT": tape_sol, "BTCUSDT": tape_btc},
        {"ETHUSDT": [sig_eth], "SOLUSDT": [sig_sol], "BTCUSDT": [sig_btc]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(mode="D1", limit_fraction=D("0.035")),
        ),
    )
    res_d2 = run_unified_replay(
        {"ETHUSDT": tape_eth, "SOLUSDT": tape_sol, "BTCUSDT": tape_btc},
        {"ETHUSDT": [sig_eth], "SOLUSDT": [sig_sol], "BTCUSDT": [sig_btc]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
            daily_loss=DailyLossConfig(mode="D2", limit_fraction=D("0.035")),
        ),
    )
    # Both D1 and D2 block the later Day-1 BTC signal
    btc_d1 = next(d for d in res_d1.decisions if d["asset"] == "BTCUSDT")
    btc_d2 = next(d for d in res_d2.decisions if d["asset"] == "BTCUSDT")
    assert btc_d1["status"] == "BLOCKED" and "DAILY_LOSS_LOCK" in btc_d1["reasons"]
    assert btc_d2["status"] == "BLOCKED" and "DAILY_LOSS_LOCK" in btc_d2["reasons"]

    # D1 kept ETH alive past bar 12 (exited normally at X3/TIME), D2 flattened ETH early with DAILY_LOSS_D2_FLATTEN!
    eth_tr_d1 = next(t for t in res_d1.trades if t.episode.asset == "ETHUSDT")
    eth_tr_d2 = next(t for t in res_d2.trades if t.episode.asset == "ETHUSDT")
    assert eth_tr_d2.episode.exit_reason == "DAILY_LOSS_D2_FLATTEN"
    assert eth_tr_d2.episode.resolution_ms < FIX_START_MS + MS_4H
    assert eth_tr_d1.episode.exit_reason != "DAILY_LOSS_D2_FLATTEN"
    assert eth_tr_d1.episode.resolution_ms > FIX_START_MS + MS_4H
    assert len(DAILY_LOSS_FRONTIER) == 4


def test_utc_rollover_rejects_stale_day_and_is_same_day_idempotent(tmp_path: Path) -> None:
    ctrl = _DailyLossLockController(
        cfg=DailyLossConfig(mode="D1", limit_fraction=D("0.035"), lock_jsonl_path=tmp_path / "dl.jsonl"),
        initial_cash=D("10000"),
        start_ms=FIX_START_MS,
    )
    newly, loss = ctrl.check_daily_loss(nav=D("9500"), now_ms=FIX_START_MS + MS_4H)
    assert newly is True and loss == D("0.05")
    assert ctrl.daily_loss_locked is True

    # Same-day rollover MUST be an idempotent no-op and MUST NOT clear lock
    same = ctrl.on_utc_midnight_rollover(new_day_ms=FIX_START_MS + 2 * MS_4H, closing_nav=D("9500"))
    assert same["idempotent_noop"] is True
    assert same["cleared_daily_loss"] is False
    assert ctrl.daily_loss_locked is True

    # Stale earlier-day rollover MUST raise StateMachineViolationError
    with pytest.raises(StateMachineViolationError):
        ctrl.on_utc_midnight_rollover(new_day_ms=FIX_START_MS - MS_DAY, closing_nav=D("9500"))

    # Clean subsequent UTC day clears DAILY_LOSS_LIMIT and rebases day_start_nav
    nxt = ctrl.on_utc_midnight_rollover(new_day_ms=FIX_START_MS + MS_DAY, closing_nav=D("9600"))
    assert nxt["idempotent_noop"] is False
    assert nxt["cleared_daily_loss"] is True
    assert ctrl.daily_loss_locked is False
    assert ctrl.day_start_nav == D("9600")


# ---------------------------------------------------------------------------
# 3. Stage-1 Surviving Callbacks (ALPHA-01, ALPHA-02, ALPHA-04) & Exclusions
# ---------------------------------------------------------------------------


def test_excluded_stage1_mechanisms_rejected() -> None:
    fp = {
        "2025": ClockRFoldParams(
            fold_name="2025",
            fold_start_ms=FIX_START_MS,
            fold_end_ms=FIX_START_MS + 365 * MS_DAY,
            train_opp_n=100,
            train_sync_group_n=30,
            thr_any_hi_q89=0.5,
            thr_clk_mean_q89=0.4,
            train_any_hi_sync_rate=0.2,
            train_clk_mean_sync_rate=0.1,
            const_sync_mult_any_hi=D("1.05"),
            const_sync_mult_mean=D("1.025"),
        )
    }
    with pytest.raises(ResearchError, match="CLK_R_MAX"):
        ClockLevelRRiskPolicy(mode="CLK_R_MAX", fold_params=fp)  # type: ignore[arg-type]

    with pytest.raises(ResearchError, match="Xfast-1H"):
        Xfast2x5mExitPolicy(required_consecutive_5m=12)


def test_alpha01_clock_r_any_hi_and_mean_uplift_and_clip() -> None:
    # ETH has high R (+0.90), BTC has modest R (+0.20) on a sync=2 same-side batch at FIX_START_MS (2025)
    t_eth = make_synthetic_tape(
        "ETHUSDT",
        60,
        base_price=1000.0,
        overrides={0: {"open": 1000.0, "high": 1105.0, "low": 1000.0, "close": 1100.0}},
    )
    t_btc = make_synthetic_tape(
        "BTCUSDT",
        60,
        base_price=20000.0,
        overrides={0: {"open": 20000.0, "high": 20400.0, "low": 19900.0, "close": 20200.0}},
    )
    # Check exact candle R scores
    st_eth = compute_t0_candle_stats(t_eth, 1, 1)
    st_btc = compute_t0_candle_stats(t_btc, 1, 1)
    assert st_eth.r_score > 0.85
    assert st_btc.r_score < 0.30

    fp = {
        "2025": ClockRFoldParams(
            fold_name="2025",
            fold_start_ms=FIX_START_MS,
            fold_end_ms=FIX_START_MS + 365 * MS_DAY,
            train_opp_n=100,
            train_sync_group_n=30,
            thr_any_hi_q89=0.80,
            thr_clk_mean_q89=0.70,  # mean is ~0.55 < 0.70 -> CLK_R_MEAN does NOT trigger, ANY_HI DOES!
            train_any_hi_sync_rate=0.20,
            train_clk_mean_sync_rate=0.10,
            const_sync_mult_any_hi=D("1.05"),
            const_sync_mult_mean=D("1.025"),
        )
    }
    sig_e = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("1050"), D("950"))
    sig_b = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("200"), D("20100"), D("19500"))

    pol_any = ClockLevelRRiskPolicy(mode="CLK_R_ANY_HI_UNI125", fold_params=fp)
    res_any = run_unified_replay(
        {"ETHUSDT": t_eth, "BTCUSDT": t_btc},
        {"ETHUSDT": [sig_e], "BTCUSDT": [sig_b]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
        ),
        callbacks=PolicyCallbacks(risk=pol_any),
    )
    # BOTH ETH & BTC get uniform 1.25x uplift (0.0175 * 1.25 = 0.021875 <= 0.025)
    for d in res_any.decisions:
        assert D(d["target_exact"]) == D("0.021875")
    assert pol_any.uplifted_batches == 1

    # CLK_R_MEAN does not trigger (mean ~ 0.55 < 0.70) -> remains base 0.0175
    pol_mean = ClockLevelRRiskPolicy(mode="CLK_R_MEAN", fold_params=fp)
    res_mean = run_unified_replay(
        {"ETHUSDT": t_eth, "BTCUSDT": t_btc},
        {"ETHUSDT": [sig_e], "BTCUSDT": [sig_b]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
        ),
        callbacks=PolicyCallbacks(risk=pol_mean),
    )
    for d in res_mean.decisions:
        assert D(d["target_exact"]) == D("0.0175")
    assert pol_mean.uplifted_batches == 0

    # Clip at 2.5% when run on tier O (0.025 * 1.25 = 0.03125 -> clipped to 0.025!)
    pol_clip = ClockLevelRRiskPolicy(mode="CLK_R_ANY_HI_UNI125", fold_params=fp)
    res_clip = run_unified_replay(
        {"ETHUSDT": t_eth, "BTCUSDT": t_btc},
        {"ETHUSDT": [sig_e], "BTCUSDT": [sig_b]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["O"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
        ),
        callbacks=PolicyCallbacks(risk=pol_clip),
    )
    for d in res_clip.decisions:
        assert D(d["target_exact"]) == D("0.025")


def test_alpha02_xfast_2x5m_streak_reset_and_trigger() -> None:
    # Frozen prior-12 channel high = 1005. Entry fills at bar 2 @ 1010 (sig_close=1010, stop=995).
    # Bar 3: close=1004 (inside 1) -> does NOT trigger!
    # Bar 4: close=1008 (outside) -> resets streak to 0!
    # Bar 5: close=1004 (inside 1) -> does NOT trigger!
    # Bar 6: close=1003 (inside 2 AND <= sig_close=1010 & <= prev_4h=1010) -> XFAST_2 triggers at close_6!
    ov = {
        0: {"open": 1000.0, "high": 1012.0, "low": 1000.0, "close": 1010.0},
        3: {"open": 1010.0, "high": 1010.0, "low": 1004.0, "close": 1004.0},
        4: {"open": 1004.0, "high": 1009.0, "low": 1004.0, "close": 1008.0},
        5: {"open": 1008.0, "high": 1008.0, "low": 1004.0, "close": 1004.0},
        6: {"open": 1004.0, "high": 1004.0, "low": 1003.0, "close": 1003.0},
        8: {"open": 1002.0, "high": 1002.0, "low": 1002.0, "close": 1002.0},
    }
    tape = make_synthetic_tape("ETHUSDT", 30, base_price=1010.0, overrides=ov)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("1005"), D("950"))
    cb, pol = build_alpha02_callbacks()
    res = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(
            tier=RISK_TIERS["P"],
            adverse=True,
            start_ms=FIX_START_MS,
            data_domain=DataDomain.SYNTHETIC_EXECUTION,
            require_dev_calendar=False,
        ),
        callbacks=cb,
    )
    assert pol.triggers_count == 1
    assert pol.trigger_events[0]["trigger_ms"] == FIX_START_MS + 6 * MS_5M
    assert res.trades[0].episode.exit_reason == "XFAST_2"
    assert res.trades[0].episode.resolution_ms == FIX_START_MS + 7 * MS_5M


def test_alpha04_e_expires_on_stop_cross_and_channel_reentry() -> None:
    # Case 1: wait bar crosses frozen stop (1005 - 15 = 990) -> E_WAIT_STOP_CROSSED
    t_stop = make_synthetic_tape(
        "ETHUSDT",
        20,
        base_price=1005.0,
        overrides={
            0: {"open": 1000.0, "high": 1030.0, "low": 999.0, "close": 1005.0},
            1: {"open": 1005.0, "high": 1006.0, "low": 989.0, "close": 1006.0},
        },
    )
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("995"), D("900"))
    pol1 = RejectionConfirmEntryPolicy()
    res1 = run_unified_replay(
        {"ETHUSDT": t_stop},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        callbacks=PolicyCallbacks(entry=pol1),
    )
    assert pol1.expired_stop_crossed == 1
    assert res1.decisions[0]["status"] == "BLOCKED"
    assert "E_WAIT_STOP_CROSSED" in res1.decisions[0]["reasons"]

    # Case 2: wait bar does NOT cross stop, but closes <= ch12_high (995) -> E_WAIT_CHANNEL_REENTRY
    t_ch = make_synthetic_tape(
        "ETHUSDT",
        20,
        base_price=1005.0,
        overrides={
            0: {"open": 1000.0, "high": 1030.0, "low": 999.0, "close": 1005.0},
            1: {"open": 1005.0, "high": 1006.0, "low": 994.0, "close": 995.0},
        },
    )
    pol2 = RejectionConfirmEntryPolicy()
    res2 = run_unified_replay(
        {"ETHUSDT": t_ch},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        callbacks=PolicyCallbacks(entry=pol2),
    )
    assert pol2.expired_channel_reentry == 1
    assert res2.decisions[0]["status"] == "BLOCKED"
    assert "E_WAIT_CHANNEL_REENTRY" in res2.decisions[0]["reasons"]


# ---------------------------------------------------------------------------
# 4. Deliverable C1 Maker Mechanics: Zero-k0, Touch, Protective Priority, Hybrid, Rejects
# ---------------------------------------------------------------------------


def test_c1_adverse_tick_rounding_and_protective_first_on_short() -> None:
    # Off-tick adverse outward rounding: LONG sell rounds UP (ceil), SHORT buy rounds DOWN (floor)
    assert quantize_post_only_limit_adverse(D("100.004"), D("0.01"), pos_side=1) == D("100.01")
    assert quantize_post_only_limit_adverse(D("100.006"), D("0.01"), pos_side=-1) == D("100.00")

    # SHORT position under LOW_THEN_HIGH: on bar k0+1 (bar 51), BOTH low < limit (Maker penetration)
    # AND high >= stop (hard stop!) happen on the SAME bar.
    # PROTECTIVE_FIRST MUST supersede Maker penetration -> ZERO Maker fill, 100% PROTECTIVE!
    ov = {
        48: {"open": 1005.0, "high": 1005.0, "low": 1005.0, "close": 1005.0},  # SHORT X3_INVAL_4H!
        49: {"open": 1005.0, "high": 1005.0, "low": 1005.0, "close": 1005.0},
        50: {"open": 1005.0, "high": 1005.0, "low": 990.0, "close": 1005.0},   # k0: low < 1005 -> ZERO k0 fill!
        51: {"open": 1005.0, "high": 1020.0, "low": 990.0, "close": 1015.0},   # k0+1: BOTH low<1005 & high>=stop(1015)!
    }
    tape = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=ov)
    sig = L3Signal(FIX_START_MS, 1, -1, X3_24H_EXT, D("10"), D("1050"), D("1005"))  # SHORT stop = 1015.00
    pol = CausalMakerFillPolicy(
        CausalMakerConfig(
            name="SHORT_PROT_FIRST",
            style="FIXED_TTL2",
            bound="OPTIMISTIC_PROXY",
            ttl_bars=2,
            maker_fee_bps=D("2.0"),
            post_only_reject_mode="NONE",
        )
    )
    res = run_unified_replay(
        {"ETHUSDT": tape},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        callbacks=PolicyCallbacks(fill=pol),
    )
    assert pol.traces[("ETHUSDT", FIX_START_MS)].k0_maker_fills == 0
    assert pol.traces[("ETHUSDT", FIX_START_MS)].maker_filled_qty == ZERO
    assert res.trades[0].episode.stopped is True
    assert [p.phase for p in res.postings] == ["OPEN", "PROTECTIVE"]


def test_c1_post_only_reject_and_hybrid_early_cancel_vs_fixed() -> None:
    # Case A: Post-only GTX reject at k0 (open[k0]=996 > prev_close[k0-1]=995 for LONG sell) -> immediate Taker at open[k0]!
    ov_rej = {
        48: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},
        49: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},
        50: {"open": 996.0, "high": 998.0, "low": 996.0, "close": 998.0},
    }
    tape_rej = make_synthetic_tape("ETHUSDT", 60, base_price=1000.0, overrides=ov_rej)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))
    pol_rej = CausalMakerFillPolicy(
        CausalMakerConfig(name="REJ", style="FIXED_TTL2", bound="OPTIMISTIC_PROXY", post_only_reject_mode="OPEN_TICK_CROSS")
    )
    res_rej = run_unified_replay(
        {"ETHUSDT": tape_rej},
        {"ETHUSDT": [sig]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        callbacks=PolicyCallbacks(fill=pol_rej),
    )
    assert pol_rej.post_only_rejects == 1
    assert res_rej.trades[0].episode.resolution_ms == FIX_START_MS + 49 * MS_5M  # bar 50 open (immediate Taker at k0!)

    # Case B: Hybrid cancels 1 bar earlier than Fixed when bar k0+1 closes adversely (< limit_px)
    ov_hyb = {
        48: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},
        49: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},
        50: {"open": 995.0, "high": 995.0, "low": 995.0, "close": 995.0},  # k0
        51: {"open": 995.0, "high": 995.0, "low": 991.0, "close": 992.0},  # k0+1 adverse close < 995 -> Hybrid cancels!
        52: {"open": 992.0, "high": 992.0, "low": 990.0, "close": 990.0},  # k0+2
        53: {"open": 991.0, "high": 991.0, "low": 991.0, "close": 991.0},  # Hybrid Taker fills here (k0+3)!
        54: {"open": 989.0, "high": 989.0, "low": 989.0, "close": 989.0},  # Fixed Taker fills here (k0+4)!
    }
    tape_hyb = make_synthetic_tape("ETHUSDT", 65, base_price=1000.0, overrides=ov_hyb)
    pol_fix = CausalMakerFillPolicy(CausalMakerConfig(name="FIX", style="FIXED_TTL2", bound="OPTIMISTIC_PROXY", post_only_reject_mode="NONE"))
    pol_hyb = CausalMakerFillPolicy(CausalMakerConfig(name="HYB", style="HYBRID_TTL2", bound="OPTIMISTIC_PROXY", post_only_reject_mode="NONE"))
    r_fix = run_unified_replay(
        {"ETHUSDT": tape_hyb}, {"ETHUSDT": [sig]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        callbacks=PolicyCallbacks(fill=pol_fix),
    )
    r_hyb = run_unified_replay(
        {"ETHUSDT": tape_hyb}, {"ETHUSDT": [sig]},
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        callbacks=PolicyCallbacks(fill=pol_hyb),
    )
    assert r_hyb.trades[0].episode.resolution_ms == r_fix.trades[0].episode.resolution_ms - MS_5M
    assert r_hyb.final_nav > r_fix.final_nav  # Hybrid exited at 991 vs Fixed at 989!


# ---------------------------------------------------------------------------
# 5. Hard Boundaries: TRADE_MODE=DISABLED & Holdout Cutoff Fail-Closed Guards
# ---------------------------------------------------------------------------


def test_hard_boundaries_trade_mode_and_holdout_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    tape = make_synthetic_tape("ETHUSDT", 20, base_price=1000.0)
    sig = L3Signal(FIX_START_MS, 1, 1, X3_24H_EXT, D("10"), D("990"), D("900"))

    monkeypatch.setenv("TRADE_MODE", "ENABLED")
    with pytest.raises(ExecutionDisabledError):
        run_unified_replay(
            {"ETHUSDT": tape},
            {"ETHUSDT": [sig]},
            UnifiedEngineConfig(tier=RISK_TIERS["P"], start_ms=FIX_START_MS, data_domain=DataDomain.SYNTHETIC_EXECUTION, require_dev_calendar=False),
        )
    monkeypatch.setenv("TRADE_MODE", "DISABLED")

    with pytest.raises(DomainAccessError):
        run_unified_replay(
            {"ETHUSDT": tape},
            {"ETHUSDT": [sig]},
            UnifiedEngineConfig(tier=RISK_TIERS["P"], start_ms=FIX_START_MS, data_domain=DataDomain.SEALED_HOLDOUT, require_dev_calendar=False),
        )
    assert DEV_CUTOFF_MS == 1_777_593_600_000
