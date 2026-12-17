"""Offline unit, causality, invariance, and Decimal parity tests for PKG-R22-V21-A-WAVE1."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from quant_research._common import ZERO, D, ResearchError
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
from quant_research.r22.s2_v15_short72_exec import assert_short72_episode_parity
from quant_research.r22.s2_v20_port_risk import TIERS, Exposure, Request, allocate_batch
from quant_research.r22.s2_v21_a_ml_entry import (
    ML1_FEATURE_NAMES,
    block_se_stats,
    fit_l2_logistic,
    run_ml1_entry_screen,
    split_ml1_fold,
)
from quant_research.r22.s2_v21_a_path_diag import (
    Flow5m,
    build_origin_items_from_port_runs,
    compute_checkpoint_features,
    load_dev_flow_5m,
    make_synthetic_flow,
    process_origin_worker,
    run_path_episode_native,
)
from quant_research.r22.s2_v21_a_port import (
    V21_PORT_VARIANTS,
    VARIANT_BY_NAME,
    evaluate_batch_weight_gate,
    evaluate_dd_throttle_gate,
    paired_v21,
    simulate_v21,
)
from quant_research.records import LookaheadError

T = OOS_START_MS
K = 8 * 288
ETH, BTC, SOL = ASSETS
AGG = TIERS["PORT_AGG_75"]
NET = TIERS["PORT_NET_50"]
MOD = TIERS["PORT_MOD_175"]
GROSS = TIERS["PORT_GROSS_50"]


def _raw(a: str, *, n_days: int = 12, base_price: float = 1000.0):
    return make_synthetic_tape(
        a,
        start_ms=T - 8 * MS_DAY,
        n_bars=K + n_days * 288,
        base_price=base_price,
        volume=10000.0,
        funding_times=(T + MS_4H, T + MS_4H + 120_000),
        funding_rates=(0.0005, 0.0001),
    )


def _tape(a: str, raw=None):
    return make_tape_from_dict(a, raw or _raw(a))


def _sig(side: int = 1, clock: int = 0, atr: str = "20", spec=X3_24H_EXT) -> L3Signal:
    return L3Signal(T + clock * MS_4H, K + 48 * clock, side, spec, D(atr))


# ---------------------------------------------------------------------------
# 1. P1-PORT-01: 10% Combined A+B Gross Risk Cap
# ---------------------------------------------------------------------------


def test_p1_port_01_combined_ab_cap_is_10pct():
    assert AGG.combined_ab_gross_cap == D(".10")
    assert NET.combined_ab_gross_cap == D(".10")
    assert MOD.combined_ab_gross_cap == D(".0875")
    assert GROSS.combined_ab_gross_cap == D(".10")

    # Sleeve A holds 7.5%, Sleeve B requests 2.5% -> exact 10.0% combined allowed
    held_75 = Exposure(D(".075"), D(".075"), D(".075"), D("1.5"))
    req_b = {BTC: Request(-1, D(".025"), D(10), sleeve="B")}
    assert allocate_batch(AGG, held_75, req_b)[BTC].risk == D(".025")

    # Combined A+B at 9.5% leaves 0.5% < 0.25 * 2.5% = 0.625% floor -> rejected
    held_95 = Exposure(D(".075"), D(".095"), ZERO, D("2.0"))
    g_agg = allocate_batch(AGG, held_95, req_b)[BTC]
    g_net = allocate_batch(NET, held_95, req_b)[BTC]
    assert g_agg.risk == ZERO and "GROSS_CAP" in g_agg.reasons
    assert g_net.risk == ZERO and "GROSS_CAP" in g_net.reasons


# ---------------------------------------------------------------------------
# 2. Pre-Admission same_side_batch Causality
# ---------------------------------------------------------------------------


def test_same_side_batch_causal_opposite_sides_and_blocked_sibling():
    tapes = {a: _tape(a) for a in ASSETS}

    # Case 1: Opposite-side simultaneous signals at clock 0 -> raw_batch=2, same_side_batch=1
    # Both MUST receive 0.5x risk under Batch-Weight (NOT 1.0x from raw_batch=2).
    sigs_opp = {ETH: [_sig(1, 0)], BTC: [_sig(-1, 0)], SOL: []}
    run_opp = simulate_v21(tapes, sigs_opp, AGG, batch_weight=True)
    for d in run_opp.decisions:
        assert d["raw_batch"] == 2
        assert d["same_side_batch"] == 1
        assert d["batch_mult"] == 0.5
        assert d["target"] == pytest.approx(0.0125)

    # Case 2: Same-side simultaneous signals where ETH is already busy (SAME_SYMBOL blocked),
    # so only BTC fills (post-fill simultaneous==1), while pre-admission same_side_batch==2.
    # Causal Batch-Weight MUST size BTC at 1.0x (NOT 0.5x from post-fill simultaneous==1).
    raw_eth = _raw(ETH)
    raw_eth["close"][K : K + 200] = 1015.0  # keep ETH alive past clock 1 (avoid X3_INVAL_4H)
    raw_eth["m_close"][K : K + 200] = 1015.0
    tapes2 = {ETH: _tape(ETH, raw_eth), BTC: _tape(BTC), SOL: _tape(SOL)}
    sigs_block = {ETH: [_sig(1, 0), _sig(1, 1)], BTC: [_sig(1, 1)], SOL: []}
    run_block = simulate_v21(tapes2, sigs_block, AGG, batch_weight=True)
    dec_by = {(d["ms"], d["asset"]): d for d in run_block.decisions}
    d_eth1 = dec_by[(T + MS_4H, ETH)]
    d_btc1 = dec_by[(T + MS_4H, BTC)]
    assert d_eth1["status"] == "BLOCKED" and d_eth1["reasons"] == ["SAME_SYMBOL"]
    assert d_btc1["status"] != "BLOCKED"
    assert d_btc1["raw_batch"] == 2
    assert d_btc1["same_side_batch"] == 2
    assert d_btc1["simultaneous"] == 1  # post-fill count differs from causal same_side_batch!
    assert d_btc1["batch_mult"] == 1.0
    assert d_btc1["target"] == pytest.approx(0.025)


# ---------------------------------------------------------------------------
# 3. DD-Throttle: 4H-Close HWM, Hysteresis Recovery, Non-Forced-Exit & Parity
# ---------------------------------------------------------------------------


def test_dd_throttle_4h_close_hwm_no_intrabar_lookahead_and_no_forced_exit():
    raw_eth = _raw(ETH)
    # Bar K+1 fills ETH long at 1000 with ATR=20 -> stop = 970 (30 pt stop, ~8.33 coins).
    # Intrabar low probe at K+40 drops to 971 (above stop) -> no trigger; stays at 1000 close.
    raw_eth["low"][K + 40] = raw_eth["m_low"][K + 40] = 971.0
    tapes = {ETH: _tape(ETH, raw_eth), BTC: _tape(BTC), SOL: _tape(SOL)}
    sigs = {ETH: [_sig(1, 0)], BTC: [_sig(1, 1)], SOL: []}
    run = simulate_v21(tapes, sigs, AGG, dd_threshold=D("0.01"))
    # At clock 1 (T + 4H), mark_close is 1000 so DD < 1% despite intrabar low=971 (~-2.4% intrabar DD!)
    d_btc = next(d for d in run.decisions if d["asset"] == BTC)
    assert not d_btc["dd_throttled"]
    assert d_btc["dd_mult"] == 1.0


def test_dd_throttle_trigger_latch_recovery_and_native_parity():
    raw_eth = _raw(ETH, n_days=15)
    raw_btc = _raw(BTC, n_days=15)
    raw_sol = _raw(SOL, n_days=15)

    # Clock 0 (T): ETH long enters at 1000, stop=970 (risk = 250 USDT = 2.5% NAV).
    # Create an extreme gap-stop loss on ETH at bar K+10 (low=800 -> ~-16.6% NAV realized loss!)
    # so at clock 1 (T + 4H), pre_nav < 8,500 (DD >= 15%) -> DD-Throttle activates!
    raw_eth["open"][K + 10] = 800.0
    raw_eth["high"][K + 10] = 800.0
    raw_eth["low"][K + 10] = raw_eth["m_low"][K + 10] = 800.0
    raw_eth["close"][K + 10 :] = 800.0
    raw_eth["m_open"][K + 10 :] = 800.0
    raw_eth["m_high"][K + 10 :] = 800.0
    raw_eth["m_low"][K + 10 :] = 800.0
    raw_eth["m_close"][K + 10 :] = 800.0

    # Clock 1 (T + 4H): BTC long enters while DD >= 15% -> MUST be half-sized (dd_mult=0.5).
    # BTC rallies to 1100 at clock 2 (T + 8H) so NAV recovers partially (still < 10,000 HWM):
    # DD-Throttle MUST stay latched True at clock 2 (SOL entry also 0.5x), and BTC MUST NOT be force-closed!
    raw_btc["open"][K + 55 : K + 150] = 1100.0
    raw_btc["high"][K + 55 : K + 150] = 1102.0
    raw_btc["low"][K + 55 : K + 150] = 1098.0
    raw_btc["close"][K + 55 : K + 150] = 1100.0
    raw_btc["m_open"][K + 55 : K + 150] = 1100.0
    raw_btc["m_high"][K + 55 : K + 150] = 1102.0
    raw_btc["m_low"][K + 55 : K + 150] = 1098.0
    raw_btc["m_close"][K + 55 : K + 150] = 1100.0

    # Then BTC rallies huge to 1600 by clock 3 (T + 12H) so NAV > 10,000 (NEW HWM!):
    # At clock 3, DD-Throttle MUST recover to 1.0x!
    raw_btc["open"][K + 130 :] = 1600.0
    raw_btc["high"][K + 130 :] = 1602.0
    raw_btc["low"][K + 130 :] = 1598.0
    raw_btc["close"][K + 130 :] = 1600.0
    raw_btc["m_open"][K + 130 :] = 1600.0
    raw_btc["m_high"][K + 130 :] = 1602.0
    raw_btc["m_low"][K + 130 :] = 1598.0
    raw_btc["m_close"][K + 130 :] = 1600.0

    tapes = {ETH: _tape(ETH, raw_eth), BTC: _tape(BTC, raw_btc), SOL: _tape(SOL, raw_sol)}
    sigs = {
        ETH: [_sig(1, 0), _sig(1, 3)],
        BTC: [_sig(1, 1, spec=X3_PROT_72H_EXT)],
        SOL: [_sig(1, 2)],
    }
    run = simulate_v21(tapes, sigs, AGG, dd_threshold=D("0.15"))
    decs = {(d["ms"], d["asset"]): d for d in run.decisions}

    d_btc1 = decs[(T + MS_4H, BTC)]
    d_sol2 = decs[(T + 2 * MS_4H, SOL)]
    d_eth3 = decs[(T + 3 * MS_4H, ETH)]

    assert d_btc1["dd_throttled"] and d_btc1["dd_mult"] == 0.5
    # Partial recovery: 8,500 < pre_nav < 10,000 -> still latched!
    assert d_sol2["pre_nav"] > d_btc1["pre_nav"] and d_sol2["pre_nav"] < 10000.0
    assert d_sol2["dd_throttled"] and d_sol2["dd_mult"] == 0.5
    # New HWM reached at clock 3 -> recovered to 1.0x!
    assert d_eth3["pre_nav"] >= 10000.0
    assert not d_eth3["dd_throttled"] and d_eth3["dd_mult"] == 1.0
    # Existing BTC trade was NEVER force-closed (held through cap / normal exit)
    btc_tr = next(tr for tr in run.trades if tr.episode.asset == BTC)
    assert btc_tr.episode.exit_reason == "TIME"

    # Native lifecycle Decimal parity across all trades
    for tr in run.trades:
        direct = tr.ticket.price(tapes[tr.episode.asset], tr.episode.planned_qty, direct=True)
        assert_short72_episode_parity(tr.episode, direct, ctx=f"dd_parity {tr.episode.asset}")


def test_v21_gate_evaluators_boundaries():
    def _mk_l3(ret23, ret24, ret25, ret26, dd, stub_dd, rdd, norm_turn, usdt_turn, b1=0.0, b2=0.2):
        return {
            "ADVERSE_PROXY": {
                "annual": {
                    "2023": {"net_return": ret23, "max_dd": dd},
                    "2024": {"net_return": ret24, "max_dd": dd},
                    "2025": {"net_return": ret25, "max_dd": dd},
                    "2026_stub": {"net_return": ret26, "max_dd": stub_dd},
                },
                "max_dd": dd,
                "return_over_dd": rdd,
                "norm_turnover": norm_turn,
                "turnover_usdt": usdt_turn,
                "by_period_batch": {
                    p: {
                        "1": {"trades": 10, "mean_r": b1},
                        "3": {"trades": 5, "mean_r": -0.1},
                        ">=2": {"trades": 10, "mean_r": b2},
                    }
                    for p in ("2023", "2024", "2025", "2026_stub")
                },
                "by_asset_batch": {
                    a: {
                        "1": {"trades": 10, "mean_r": b1},
                        ">=2": {"trades": 10, "mean_r": b2},
                    }
                    for a in ASSETS
                },
            }
        }

    p = _mk_l3(0.50, 0.50, 0.40, -0.30, 0.40, 0.36, 4.0, 100.0, 1000.0)
    c_pass = _mk_l3(0.55, 0.55, 0.45, -0.31, 0.35, 0.35, 4.65, 78.0, 780.0)
    c_fail = _mk_l3(0.55, 0.40, 0.30, -0.31, 0.35, 0.35, 4.20, 85.0, 850.0)
    assert evaluate_batch_weight_gate(p, c_pass)["verdict"] == "KEEP_BATCH_WEIGHT"
    assert evaluate_batch_weight_gate(p, c_fail)["verdict"] == "KILL_BATCH_WEIGHT"

    d15_ok = _mk_l3(0.45, 0.45, 0.38, -0.18, 0.33, 0.25, 4.80, 90.0, 900.0)
    d20_ok = _mk_l3(0.46, 0.46, 0.39, -0.20, 0.34, 0.26, 4.70, 92.0, 920.0)
    d20_bad = _mk_l3(0.46, 0.46, 0.39, -0.20, 0.36, 0.28, 4.20, 92.0, 920.0)
    assert evaluate_dd_throttle_gate(p, d15_ok, d20_ok)["verdict"] == "KEEP_DD_THROTTLE"
    assert evaluate_dd_throttle_gate(p, d15_ok, d20_bad)["verdict"] == "KILL_DD_THROTTLE"
    assert len(V21_PORT_VARIANTS) == 14


# ---------------------------------------------------------------------------
# 4. HARD_ONLY vs FROZEN Termination & ONE_STEP_CF Cost Conservation
# ---------------------------------------------------------------------------


def test_hard_only_vs_frozen_and_one_step_cf_conservation():
    # ETH long at clock 0: dips slightly to 995 around 4H (triggers X3_INVAL_4H in FROZEN and
    # fills flatten at 995 on bar K+49), then rallies to 1040 by 24H without hitting hard stop (970).
    raw_eth = _raw(ETH)
    for col in ("open", "close", "m_open", "m_close"):
        raw_eth[col][K + 47 : K + 51] = 995.0
    raw_eth["high"][K + 47 : K + 51] = raw_eth["m_high"][K + 47 : K + 51] = 997.0
    raw_eth["low"][K + 47 : K + 51] = raw_eth["m_low"][K + 47 : K + 51] = 993.0
    raw_eth["open"][K + 51 : K + 300] = 1040.0
    raw_eth["high"][K + 51 : K + 300] = 1042.0
    raw_eth["low"][K + 51 : K + 300] = 1038.0
    raw_eth["close"][K + 51 : K + 300] = 1040.0
    raw_eth["m_open"][K + 51 : K + 300] = 1040.0
    raw_eth["m_high"][K + 51 : K + 300] = 1042.0
    raw_eth["m_low"][K + 51 : K + 300] = 1038.0
    raw_eth["m_close"][K + 51 : K + 300] = 1040.0

    tapes = {ETH: _tape(ETH, raw_eth), BTC: _tape(BTC), SOL: _tape(SOL)}
    flows = {a: make_synthetic_flow(tapes[a]) for a in ASSETS}
    sigs = {ETH: [_sig(1, 0)], BTC: [], SOL: []}
    runs, _ = paired_v21(tapes, sigs, VARIANT_BY_NAME["PORT_AGG_75"])
    items = build_origin_items_from_port_runs(runs, {a: "SYNTH" for a in ASSETS})
    assert len(items) == 1

    res = process_origin_worker(items[0], tapes, flows)
    diags = {(d["cost_profile"], d["path_kind"]): d for d in res["path_diagnostics"]}
    cps = {(c["cost_profile"], c["checkpoint_h"]): c for c in res["checkpoints"]}

    # FROZEN exited at X3_INVAL_4H, HARD_ONLY survived to TIME (24H) with higher net_r!
    assert diags[("ADVERSE_PROXY", "FROZEN")]["exit_reason"] == "X3_INVAL_4H"
    assert diags[("ADVERSE_PROXY", "HARD_ONLY")]["exit_reason"] == "TIME"
    assert (
        diags[("ADVERSE_PROXY", "HARD_ONLY")]["net_r"] > diags[("ADVERSE_PROXY", "FROZEN")]["net_r"]
    )

    # At 4H: FROZEN action is EXIT, so eligible_cf=True, eligible_policy=False, and delta_r > 0
    cp4 = cps[("ADVERSE_PROXY", 4)]
    assert cp4["eligible_cf"] is True
    assert cp4["eligible_policy"] is False
    assert cp4["frozen_action"] == "EXIT"
    assert cp4["label_valid"] is True
    assert cp4["delta_r"] > 0.0
    assert cp4["r_exit_now"] == pytest.approx(diags[("ADVERSE_PROXY", "FROZEN")]["net_r"])
    assert cp4["r_continue"] == pytest.approx(diags[("ADVERSE_PROXY", "HARD_ONLY")]["net_r"])

    # At 8H: FROZEN is already EXITED, while HARD_ONLY is still alive -> uncensored ML-2 label!
    cp8 = cps[("ADVERSE_PROXY", 8)]
    assert cp8["eligible_cf"] is True
    assert cp8["eligible_policy"] is False
    assert cp8["frozen_action"] == "EXITED"
    assert cp8["label_valid"] is True


def test_hard_stopped_trade_keeps_null_downstream_labels():
    # ETH long hits hard stop (970) at 2H (bar K + 24) -> BOTH FROZEN and HARD_ONLY stop out!
    raw_eth = _raw(ETH)
    raw_eth["low"][K + 24] = raw_eth["m_low"][K + 24] = 960.0
    raw_eth["close"][K + 24 :] = 965.0
    raw_eth["m_close"][K + 24 :] = 965.0
    tapes = {ETH: _tape(ETH, raw_eth), BTC: _tape(BTC), SOL: _tape(SOL)}
    flows = {a: make_synthetic_flow(tapes[a]) for a in ASSETS}
    runs, _ = paired_v21(
        tapes, {ETH: [_sig(1, 0)], BTC: [], SOL: []}, VARIANT_BY_NAME["PORT_AGG_75"]
    )
    items = build_origin_items_from_port_runs(runs, {a: "SYNTH" for a in ASSETS})
    res = process_origin_worker(items[0], tapes, flows)

    for c in res["checkpoints"]:
        assert c["eligible_cf"] is False
        assert c["invalid_reason"] == "HARD_STOPPED"
        assert c["label_valid"] is False
        assert c["r_exit_now"] is None
        assert c["r_continue"] is None
        assert c["delta_r"] is None
        assert c["label_maturity_ms"] is None


def test_cf_exit_now_keeps_protective_stop_active_during_flatten():
    # ETH long is alive at 4H; CF_EXIT_NOW submits flatten at 4H (activates 4H+1s -> fills 4H+5m open).
    # Bar K+48 (open=4H, close=4H+5m) breaches hard stop (960) BEFORE the 4H+5m open -> PROTECTIVE fires!
    raw_eth = _raw(ETH)
    raw_eth["close"][K + 47] = 1005.0
    raw_eth["m_close"][K + 47] = 1005.0
    raw_eth["low"][K + 48] = raw_eth["m_low"][K + 48] = 960.0
    tape = _tape(ETH, raw_eth)
    path = make_short72_paths(ETH)[1]
    cf = run_path_episode_native(
        tape,
        bar_idx=K,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_24H_EXT,
        path=path,
        cash=D("10000"),
        stop_px=D("970"),
        planned_qty=D("8"),
        mode="CF_EXIT_NOW",
        cf_checkpoint_ms=T + MS_4H,
    )
    assert cf.episode.stopped is True
    # Protective stop filled at bar K+48 low (960 -> -320 USDT gross) on off-grid collision
    # (PROTECTIVE_FIRST at 4H+2m) strictly BEFORE the 4H+5m discretionary flatten open!
    assert cf.episode.gross_usdt == D("-320")
    assert cf.episode.resolution_ms == T + MS_4H + 120_000 < T + MS_4H + MS_5M
    assert (
        cf.episode.gross_usdt
        - cf.episode.fees_usdt
        - cf.episode.impact_usdt
        + cf.episode.funding_usdt
        == cf.episode.net_usdt
    )


def test_btc_x3_prot_hard_only_disables_post_24h_floor_and_trail():
    # BTC long with X3_PROT@72H rallies to 1050 at 24H, then drops to 990 at 30H (breaches VWAP floor
    # in FROZEN -> X3P_FLOOR, while staying above hard stop 970 -> HARD_ONLY holds to 72H TIME!).
    raw_btc = _raw(BTC, n_days=14)
    raw_btc["close"][K : K + 288] = 1050.0
    raw_btc["m_close"][K : K + 288] = 1050.0
    raw_btc["open"][K + 2 : K + 288] = 1050.0
    raw_btc["high"][K + 2 : K + 288] = 1052.0
    raw_btc["low"][K + 2 : K + 288] = 1048.0
    raw_btc["open"][K + 300 :] = 990.0
    raw_btc["high"][K + 300 :] = 992.0
    raw_btc["low"][K + 300 :] = 988.0
    raw_btc["close"][K + 300 :] = 990.0
    raw_btc["m_open"][K + 300 :] = 990.0
    raw_btc["m_high"][K + 300 :] = 992.0
    raw_btc["m_low"][K + 300 :] = 988.0
    raw_btc["m_close"][K + 300 :] = 990.0

    tape = _tape(BTC, raw_btc)
    path = make_short72_paths(BTC)[0]
    fr = run_path_episode_native(
        tape,
        bar_idx=K,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_PROT_72H_EXT,
        path=path,
        cash=D("10000"),
        stop_px=D("970"),
        planned_qty=D("8"),
        mode="FROZEN",
    )
    ho = run_path_episode_native(
        tape,
        bar_idx=K,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_PROT_72H_EXT,
        path=path,
        cash=D("10000"),
        stop_px=D("970"),
        planned_qty=D("8"),
        mode="HARD_ONLY",
    )
    assert fr.episode.exit_reason in ("X3P_FLOOR", "X3P_FLOOR_TRAIL", "X3P_TRAIL")
    assert ho.episode.exit_reason == "TIME"
    assert ho.episode.resolution_ms > fr.episode.resolution_ms


# ---------------------------------------------------------------------------
# 5. Prefix Truncation & Future-Data Mutation Invariance on x1..x8
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("checkpoint_h", [4, 8, 12])
def test_x1_x8_prefix_truncation_and_future_mutation_invariance(checkpoint_h: int):
    rng = np.random.default_rng(42 + checkpoint_h)
    raws = {}
    tapes = {}
    flows = {}
    for a in ASSETS:
        r = _raw(a)
        # Non-trivial tick-aligned price path keeping away from stop (970)
        deltas = rng.normal(0.1, 0.8, size=len(r["close"]))
        prices = np.round(1000.0 + np.clip(np.cumsum(deltas) * 0.1, -15.0, 25.0), 2)
        r["open"] = prices.copy()
        r["close"] = np.round(prices + 0.2, 2)
        r["high"] = np.round(np.maximum(r["open"], r["close"]) + 1.0, 2)
        r["low"] = np.round(np.minimum(r["open"], r["close"]) - 1.0, 2)
        r["m_open"] = r["open"].copy()
        r["m_close"] = np.round(r["close"] + 0.05, 2)
        r["m_high"] = r["high"].copy()
        r["m_low"] = r["low"].copy()
        raws[a] = r
        tapes[a] = _tape(a, r)
        f = make_synthetic_flow(tapes[a])
        pqv = rng.uniform(5e5, 2e6, size=tapes[a].n_bars)
        ptb = pqv * rng.uniform(0.3, 0.7, size=tapes[a].n_bars)
        sqv = rng.uniform(2e5, 1e6, size=tapes[a].n_bars)
        stb = sqv * rng.uniform(0.3, 0.7, size=tapes[a].n_bars)
        flows[a] = Flow5m(
            asset=a,
            first_open_ms=f.first_open_ms,
            perp_quote_volume=pqv,
            perp_taker_buy_quote_volume=ptb,
            spot_quote_volume=sqv,
            spot_taker_buy_quote_volume=stb,
            perp_valid=np.ones(tapes[a].n_bars, dtype=bool),
            spot_valid=np.ones(tapes[a].n_bars, dtype=bool),
        )

    path = make_short72_paths(ETH)[0]
    hard_run = run_path_episode_native(
        tapes[ETH],
        bar_idx=K,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_24H_EXT,
        path=path,
        cash=D("10000"),
        stop_px=D("970"),
        planned_qty=D("8"),
        mode="HARD_ONLY",
        record_bars=True,
    )
    cp_ms = T + checkpoint_h * MS_1H
    k_cp = tapes[ETH].bar_index_for_open(cp_ms)
    sig_close = float(tapes[ETH].close[K - 1])
    prefix_bars = [b for b in hard_run.bars if b.close_ms <= cp_ms]

    ref = compute_checkpoint_features(
        symbol=ETH,
        side=1,
        origin_ms=T,
        checkpoint_h=checkpoint_h,
        signal_close=sig_close,
        ticket_unit=30.0,
        hard_bars_prefix=prefix_bars,
        tapes=tapes,
        flow=flows[ETH],
    )
    assert ref["coverage_ok"] is True
    assert ref["feature_max_available_ms"] == cp_ms
    for k in (
        "x1_age_fraction",
        "x2_signed_move_r",
        "x3_mfe_so_far_r",
        "x4_mae_so_far_r",
        "x5_breakout_acceptance",
        "x6_volume_continuation",
        "x7_spot_perp_response",
        "x8_sync_persistence",
    ):
        assert np.isfinite(ref[k]), f"Non-finite feature {k}"

    # A) Prefix truncation invariance: slice ALL tapes & flows strictly at k_cp (last_close_ms == cp_ms)
    trunc_tapes = {}
    for a in ASSETS:
        tr_raw = {
            key: (
                val[:k_cp].copy()
                if key not in ("ft", "f_funding_rate", "f_interval_hours")
                else val[raws[a]["ft"] <= cp_ms].copy()
            )
            for key, val in raws[a].items()
        }
        trunc_tapes[a] = _tape(a, tr_raw)
        assert trunc_tapes[a].last_close_ms == cp_ms
    f_eth = flows[ETH]
    trunc_flow = Flow5m(
        asset=ETH,
        first_open_ms=f_eth.first_open_ms,
        perp_quote_volume=f_eth.perp_quote_volume[:k_cp].copy(),
        perp_taker_buy_quote_volume=f_eth.perp_taker_buy_quote_volume[:k_cp].copy(),
        spot_quote_volume=f_eth.spot_quote_volume[:k_cp].copy(),
        spot_taker_buy_quote_volume=f_eth.spot_taker_buy_quote_volume[:k_cp].copy(),
        perp_valid=f_eth.perp_valid[:k_cp].copy(),
        spot_valid=f_eth.spot_valid[:k_cp].copy(),
    )
    got_trunc = compute_checkpoint_features(
        symbol=ETH,
        side=1,
        origin_ms=T,
        checkpoint_h=checkpoint_h,
        signal_close=sig_close,
        ticket_unit=30.0,
        hard_bars_prefix=prefix_bars,
        tapes=trunc_tapes,
        flow=trunc_flow,
    )
    assert got_trunc == ref

    # B) Future-data mutation invariance: corrupt ALL bars >= k_cp across all 3 assets & flow
    mut_tapes = {}
    for a in ASSETS:
        mr = {k: v.copy() for k, v in raws[a].items()}
        for col in ("open", "high", "low", "close"):
            mr[col][k_cp:] = 999_999.0
        for col in ("m_open", "m_high", "m_low", "m_close"):
            mr[col][k_cp:] = np.nan
        mr["volume"][k_cp:] = 0.0
        mut_tapes[a] = _tape(a, mr)
    mut_pqv = f_eth.perp_quote_volume.copy()
    mut_sqv = f_eth.spot_quote_volume.copy()
    mut_pqv[k_cp:] = np.nan
    mut_sqv[k_cp:] = np.nan
    mut_pv = f_eth.perp_valid.copy()
    mut_sv = f_eth.spot_valid.copy()
    mut_pv[k_cp:] = False
    mut_sv[k_cp:] = False
    mut_flow = Flow5m(
        asset=ETH,
        first_open_ms=f_eth.first_open_ms,
        perp_quote_volume=mut_pqv,
        perp_taker_buy_quote_volume=f_eth.perp_taker_buy_quote_volume.copy(),
        spot_quote_volume=mut_sqv,
        spot_taker_buy_quote_volume=f_eth.spot_taker_buy_quote_volume.copy(),
        perp_valid=mut_pv,
        spot_valid=mut_sv,
    )
    got_mut = compute_checkpoint_features(
        symbol=ETH,
        side=1,
        origin_ms=T,
        checkpoint_h=checkpoint_h,
        signal_close=sig_close,
        ticket_unit=30.0,
        hard_bars_prefix=prefix_bars,
        tapes=mut_tapes,
        flow=mut_flow,
    )
    assert got_mut == ref

    # C) Spot gap inside current 4H bucket sets coverage_ok=False and uses common intersection only
    gap_sv = f_eth.spot_valid.copy()
    gap_sqv = f_eth.spot_quote_volume.copy()
    gap_sv[k_cp - 1] = False
    gap_sqv[k_cp - 1] = np.nan
    gap_flow = Flow5m(
        asset=ETH,
        first_open_ms=f_eth.first_open_ms,
        perp_quote_volume=f_eth.perp_quote_volume.copy(),
        perp_taker_buy_quote_volume=f_eth.perp_taker_buy_quote_volume.copy(),
        spot_quote_volume=gap_sqv,
        spot_taker_buy_quote_volume=f_eth.spot_taker_buy_quote_volume.copy(),
        perp_valid=f_eth.perp_valid.copy(),
        spot_valid=gap_sv,
    )
    got_gap = compute_checkpoint_features(
        symbol=ETH,
        side=1,
        origin_ms=T,
        checkpoint_h=checkpoint_h,
        signal_close=sig_close,
        ticket_unit=30.0,
        hard_bars_prefix=prefix_bars,
        tapes=tapes,
        flow=gap_flow,
    )
    assert got_gap["coverage_ok"] is False
    assert np.isfinite(got_gap["x7_spot_perp_response"])


# ---------------------------------------------------------------------------
# 6. ML-1 Purge, No-Cross-Fold-Origin Invariance & L2 Logistic Optimality
# ---------------------------------------------------------------------------


def test_ml1_l2_logistic_optimality_and_train_only_standardization():
    rng = np.random.default_rng(7)
    x_tr = rng.normal(loc=5.0, scale=2.0, size=(200, 4))
    y_tr = (x_tr[:, 0] - 5.0 + rng.normal(0, 1.0, size=200) > 0).astype(float)
    fit = fit_l2_logistic(x_tr, y_tr, lam=0.01)
    assert fit.grad_inf_norm < 1e-10
    p_tr = fit.predict_proba(x_tr)
    # Unpenalized intercept guarantees exact average predicted probability == empirical mean y!
    assert float(p_tr.mean()) == pytest.approx(float(y_tr.mean()), abs=1e-9)

    # Test-set mutation cannot affect fit statistics
    x_te = rng.normal(loc=100.0, scale=50.0, size=(20, 4))
    p_te1 = fit.predict_proba(x_te)
    x_te_mut = x_te.copy()
    x_te_mut[0, :] = -1e6
    p_te2 = fit.predict_proba(x_te_mut)
    assert np.allclose(p_te1[1:], p_te2[1:])


def test_ml1_purge_no_cross_fold_origin_and_fast_kill():
    rng = np.random.default_rng(123)
    # Build synthetic dataset spanning 2023_H1 .. 2026_stub with grouped origins
    t_starts = [T + i * MS_DAY for i in range(0, 1200, 2)]
    rows = []
    for idx, t0 in enumerate(t_starts):
        if t0 + PURGE_72H_MS >= DEV_CUTOFF_MS:
            continue
        batch = 2 if idx % 3 == 0 else 1
        for k_s in range(batch):
            sym = ASSETS[k_s]
            # Batch-weight signal only; extra features are pure noise -> ML-1 MUST KILL_ML1
            adv_r = (0.3 if batch >= 2 else -0.05) + float(rng.normal(0, 0.8))
            row = {
                "origin_id": f"{sym}:{t0}:{k_s}",
                "origin_group_id": t0,
                "symbol": sym,
                "side": 1,
                "origin_ms": t0,
                "label_maturity_ms": t0 + 24 * MS_1H,
                "adv_net_r": adv_r,
                "y_win": int(adv_r > 0),
                "same_side_batch": float(batch),
            }
            for fname in ML1_FEATURE_NAMES[1:]:
                row[fname] = float(rng.normal())
            rows.append(row)
    df = pd.DataFrame(rows)

    # Check strict purge on Fold 1 boundary (2023-07-01)
    s1 = T + 181 * MS_DAY
    e1 = T + 365 * MS_DAY
    tr, te, audit = split_ml1_fold(df, s1, e1, min_train_origins=100)
    assert audit["cross_fold_group_overlap"] == 0
    assert audit["train_origins"] >= 100
    assert (df.loc[tr, "origin_ms"] + PURGE_72H_MS <= s1).all()
    assert (df.loc[tr, "label_maturity_ms"] < s1).all()
    assert set(df.loc[tr, "origin_group_id"]).isdisjoint(set(df.loc[te, "origin_group_id"]))

    # Inject a single cross-fold origin_group_id collision -> MUST raise LookaheadError
    bad_df = df.copy()
    first_te_idx = int(np.flatnonzero(te)[0])
    first_tr_grp = int(df.loc[tr, "origin_group_id"].iloc[0])
    bad_df.loc[first_te_idx, "origin_group_id"] = first_tr_grp
    with pytest.raises(LookaheadError):
        split_ml1_fold(bad_df, s1, e1, min_train_origins=100)

    # Pure noise features on top of batch_size -> ML-1 must NOT beat Batch-Weight -> KILL_ML1
    rep = run_ml1_entry_screen(df)
    assert rep["verdict"] == "KILL_ML1"
    bs = block_se_stats(df["origin_ms"].to_numpy(), np.zeros(len(df)), 14)
    assert bs["mean"] == 0.0 and bs["blocks"] > 10


# ---------------------------------------------------------------------------
# 7. Holdout Cutoff Guard (< 2026-05-01T00:00:00Z)
# ---------------------------------------------------------------------------


def test_holdout_cutoff_guards_fail_closed():
    # 1) Flow5m reaching DEV_CUTOFF_MS fails closed
    with pytest.raises(LookaheadError):
        Flow5m(
            asset=ETH,
            first_open_ms=DEV_CUTOFF_MS - 2 * MS_5M,
            perp_quote_volume=np.ones(2),
            perp_taker_buy_quote_volume=np.ones(2),
            spot_quote_volume=np.ones(2),
            spot_taker_buy_quote_volume=np.ones(2),
            perp_valid=np.ones(2, dtype=bool),
            spot_valid=np.ones(2, dtype=bool),
        )

    # 2) load_dev_flow_5m beyond DEV_CUTOFF_MS fails closed
    with pytest.raises(LookaheadError):
        load_dev_flow_5m(ETH, end_ms=DEV_CUTOFF_MS + MS_5M)

    # 3) split_ml1_fold fails closed if fold_end_ms > DEV_CUTOFF_MS or maturity >= DEV_CUTOFF_MS
    df = pd.DataFrame(
        [
            {
                "origin_id": f"o{i}",
                "origin_group_id": T + i * MS_DAY,
                "origin_ms": T + i * MS_DAY,
                "label_maturity_ms": DEV_CUTOFF_MS if i == 105 else T + i * MS_DAY + MS_4H,
            }
            for i in range(110)
        ]
    )
    with pytest.raises(LookaheadError):
        split_ml1_fold(df, T + 100 * MS_DAY, DEV_CUTOFF_MS + MS_DAY, min_train_origins=50)
    with pytest.raises(LookaheadError):
        split_ml1_fold(df, T + 100 * MS_DAY, DEV_CUTOFF_MS, min_train_origins=50)

    # 4) simulate_v21 rejects signal with decision_ms + PURGE_72H_MS >= DEV_CUTOFF_MS
    tape = _tape(ETH)
    bad_sig = replace(_sig(), decision_ms=DEV_CUTOFF_MS - PURGE_72H_MS)
    with pytest.raises(ResearchError):
        simulate_v21({ETH: tape}, {ETH: [bad_sig]}, AGG)
