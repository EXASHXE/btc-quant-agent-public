"""Offline unit & invariance tests for PKG-R22-B-ALPHA (B0 + B1 + B2 + MBB stats)."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
from quant_research._common import D
from quant_research.r22.s2_v15_exec_contracts import (
    MS_1H,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_START_MS,
)
from quant_research.r22.s2_v15_exec_kernel import L3Signal
from quant_research.r22.s2_v15_exec_tape import Tape5m, make_tape_from_dict
from quant_research.r22.s2_v15_short72_contracts import (
    ASSETS,
    X3_24H_EXT,
    X3_PROT_72H_EXT,
    make_short72_paths,
)
from quant_research.r22.s2_v15_short72_exec import (
    assert_short72_episode_parity,
    run_episode_short72_lifecycle,
)
from quant_research.r22.s2_v20_port_risk import TIERS, Exposure
from quant_research.r22.s2_v21_a_path_diag import (
    assign_tail_deciles,
    build_origin_items_from_port_runs,
    make_synthetic_flow,
    process_origin_worker,
    summarize_path_diagnostics,
)
from quant_research.r22.s2_v21_a_port import VARIANT_BY_NAME, paired_v21
from quant_research.r22.s2_v22_b0_align import (
    hash_mapping_dataframe,
    verify_zero_soft_unlock_edits,
)
from quant_research.r22.s2_v22_b1_signal import (
    FCOLS15,
    ClockPreState,
    _build_matched_risk_targets,
    evaluate_e_rejection_forked_l2,
    evaluate_h_conditional_gate,
    evaluate_sizing_arm_forked_l2,
    fit_d_forward,
    fit_f_forward_and_ablations,
    fit_r_forward,
)
from quant_research.r22.s2_v22_b2_exit import run_b2_episode_lifecycle
from quant_research.r22.s2_v22_b_stats import (
    FOLD_2023_START_MS,
    FOLD_2024_START_MS,
    FOLD_2025_START_MS,
    IMMUTABLE_COUNTERS,
    TrialLedger,
    evaluate_simultaneous_mbb,
)

ETH, BTC, SOL = "ETHUSDT", "BTCUSDT", "SOLUSDT"
T0 = OOS_START_MS
K_WARMUP = 4 * 288  # 4 days of 5m warmup bars


def _make_raw(
    asset: str,
    *,
    n_days: int = 8,
    base_price: float = 1000.0,
    volume: float = 5000.0,
) -> dict[str, np.ndarray]:
    n = K_WARMUP + n_days * 288
    start = T0 - K_WARMUP * MS_5M
    times = start + np.arange(n, dtype=np.int64) * MS_5M
    p = np.full(n, base_price, dtype=np.float64)
    return {
        "time": times,
        "open": p.copy(),
        "high": p.copy(),
        "low": p.copy(),
        "close": p.copy(),
        "volume": np.full(n, volume, dtype=np.float64),
        "m_open": p.copy(),
        "m_high": p.copy(),
        "m_low": p.copy(),
        "m_close": p.copy(),
        "ft": np.arange(start + 8 * MS_1H, start + n * MS_5M, 8 * MS_1H, dtype=np.int64),
        "f_funding_rate": np.zeros((n * MS_5M) // (8 * MS_1H) + 2, dtype=np.float64),
        "f_interval_hours": np.full((n * MS_5M) // (8 * MS_1H) + 2, 8, dtype=np.int64),
    }


def _to_tape(asset: str, raw: dict[str, np.ndarray]) -> Tape5m:
    ft = raw["ft"]
    d = dict(raw)
    d["f_funding_rate"] = raw["f_funding_rate"][: len(ft)]
    d["f_interval_hours"] = raw["f_interval_hours"][: len(ft)]
    return make_tape_from_dict(asset, d)


def _make_sig(
    side: int = 1,
    *,
    clock_offset_4h: int = 0,
    atr: str = "20",
    ch_high: str = "998",
    ch_low: str = "990",
    exit_spec=X3_24H_EXT,
) -> L3Signal:
    bar_idx = K_WARMUP + clock_offset_4h * 48
    return L3Signal(
        decision_ms=T0 + clock_offset_4h * MS_4H,
        bar_idx=bar_idx,
        side=side,
        atr_4h=D(atr),
        exit_spec=exit_spec,  # type: ignore[arg-type]
        ch12_high=D(ch_high),
        ch12_low=D(ch_low),
    )


# ---------------------------------------------------------------------------
# 1. B0 Pure Diagnostic Repair & Zero Soft-Unlock Invariants
# ---------------------------------------------------------------------------


def test_b0_zero_soft_unlock_edits_and_deterministic_mapping_hash() -> None:
    check = verify_zero_soft_unlock_edits()
    assert check["clean"] is True
    assert check["forbidden_soft_unlock_tokens_found"] == []

    df1 = pd.DataFrame(
        [
            {"symbol": BTC, "origin_ms": T0, "side": 1, "val": 1.25},
            {"symbol": ETH, "origin_ms": T0, "side": -1, "val": 0.5},
        ]
    )
    df2 = df1.iloc[::-1].reset_index(drop=True)
    h1 = hash_mapping_dataframe(df1)
    h2 = hash_mapping_dataframe(df2)
    assert h1 == h2
    df3 = df1.copy()
    df3.loc[0, "val"] = 1.26
    assert hash_mapping_dataframe(df3) != h1


def test_b0_pure_mark_giveback_no_net_fallback_and_zero_over_cap_post_exit() -> None:
    # 1) Normal trade hitting 24H TIME cap -> ALL post_exit_{4,8,12,24}h_r must be None (zero over-cap),
    # and pure mark giveback must strictly differ from net_giveback_r by execution costs!
    raw = _make_raw(ETH, n_days=5, base_price=1000.0)
    # Rally to 1030 at +6H then drift to 1015 through 24H cap
    for i in range(K_WARMUP + 2, K_WARMUP + 100):
        px = 1030.0 if i < K_WARMUP + 60 else 1015.0
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            raw[c][i] = px
    for i in range(K_WARMUP + 100, len(raw["open"])):
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            raw[c][i] = 1015.0

    tapes = {
        ETH: _to_tape(ETH, raw),
        BTC: _to_tape(BTC, _make_raw(BTC, n_days=5)),
        SOL: _to_tape(SOL, _make_raw(SOL, n_days=5)),
    }
    flows = {a: make_synthetic_flow(tp) for a, tp in tapes.items()}
    runs, _ = paired_v21(
        tapes,
        {ETH: [_make_sig(1, atr="20")], BTC: [], SOL: []},
        VARIANT_BY_NAME["PORT_AGG_75"],
    )
    items = build_origin_items_from_port_runs(runs, {a: "SYNTH" for a in ASSETS})
    res = process_origin_worker(items[0], tapes, flows)
    diag_adv_f = next(
        r
        for r in res["path_diagnostics"]
        if r["cost_profile"] == "ADVERSE_PROXY" and r["path_kind"] == "FROZEN"
    )
    assert diag_adv_f["exit_reason"] == "TIME"
    for h_post in (4, 8, 12, 24):
        assert diag_adv_f[f"post_exit_{h_post}h_r"] is None
    assert diag_adv_f["price_giveback_r"] is not None
    assert diag_adv_f["giveback_r"] == diag_adv_f["price_giveback_r"]
    assert diag_adv_f["net_giveback_r"] > diag_adv_f["price_giveback_r"]

    # 2) Missing exit mark -> price_giveback_r AND giveback_r MUST be None (STRICTLY NO net fallback!)
    raw_gap = {k: v.copy() for k, v in raw.items()}
    # Early X3_INVAL_4H exit (close below entry at 4H -> fills at open@(K+49), t_exit_grid=K+49)
    for i in range(K_WARMUP + 40, K_WARMUP + 60):
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            raw_gap[c][i] = 995.0
    # Blank out mark_close around exit grid bars K+47..K+51
    for i in range(K_WARMUP + 47, K_WARMUP + 52):
        raw_gap["m_close"][i] = np.nan

    tapes_g = {
        ETH: _to_tape(ETH, raw_gap),
        BTC: _to_tape(BTC, _make_raw(BTC, n_days=5)),
        SOL: _to_tape(SOL, _make_raw(SOL, n_days=5)),
    }
    flows_g = {a: make_synthetic_flow(tp) for a, tp in tapes_g.items()}
    runs_g, _ = paired_v21(
        tapes_g,
        {ETH: [_make_sig(1, atr="20")], BTC: [], SOL: []},
        VARIANT_BY_NAME["PORT_AGG_75"],
    )
    items_g = build_origin_items_from_port_runs(runs_g, {a: "SYNTH" for a in ASSETS})
    res_g = process_origin_worker(items_g[0], tapes_g, flows_g)
    diag_g = next(
        r
        for r in res_g["path_diagnostics"]
        if r["cost_profile"] == "ADVERSE_PROXY" and r["path_kind"] == "FROZEN"
    )
    assert diag_g["exit_reason"] == "X3_INVAL_4H"
    assert diag_g["price_giveback_r"] is None
    assert diag_g["giveback_r"] is None
    assert diag_g["giveback_ratio"] is None
    assert np.isfinite(diag_g["net_giveback_r"])
    # Post-exit over cap (+24h from 4H exit exceeds 24H cap) is strictly None
    assert diag_g["post_exit_24h_r"] is None
    # summarize_path_diagnostics must NOT fall back to net_giveback_r when all price_giveback_r are None
    summ = summarize_path_diagnostics(
        pd.DataFrame([res_g["origin"]]),
        pd.DataFrame(res_g["entry_tickets"]),
        len(res_g["path_5m"]),
        pd.DataFrame(res_g["checkpoints"]),
        assign_tail_deciles(pd.DataFrame(res_g["path_diagnostics"])),
    )
    assert summ["by_cost_path"]["ADVERSE_PROXY"]["FROZEN"]["mean_price_giveback_r"] is None
    assert summ["by_cost_path"]["ADVERSE_PROXY"]["FROZEN"]["mean_giveback_r"] is None
    assert summ["by_cost_path"]["ADVERSE_PROXY"]["FROZEN"]["mean_net_giveback_r"] is not None


# ---------------------------------------------------------------------------
# 2. B1 Causality, Matched-Risk Control, H Gate, and E Rejection Wait
# ---------------------------------------------------------------------------


def test_b1_e_rejection_wait_channel_expiry_stop_expiry_and_delayed_fill() -> None:
    sig = _make_sig(1, atr="20", ch_high="998", ch_low="990")
    key = (ETH, sig.decision_ms, 1)
    target = TIERS["PORT_MOD_175"].per_trade_risk * D("0.5")

    def _run_case(raw: dict[str, np.ndarray], is_rej: bool):
        tapes = {ETH: _to_tape(ETH, raw)}
        pre = {
            sig.decision_ms: ClockPreState(
                clock_ms=sig.decision_ms,
                pre_nav=D("10000"),
                held=Exposure(),
                busy_assets=frozenset(),
                batch_signals={ETH: sig},
                raw_batch=1,
                same_side_by_asset={ETH: 1},
            )
        }
        p_out, _ = evaluate_sizing_arm_forked_l2(tapes, pre, {key: target}, adverse=True)
        e_out, e_st = evaluate_e_rejection_forked_l2(tapes, pre, p_out, {key: is_rej}, adverse=True)
        return p_out[key], e_out[key], e_st

    # Case A: Wait bar closes back inside prior-12 ch12_high (997 <= 998) -> EXPIRED_CHANNEL_REENTRY
    def _make_breakout_raw() -> dict[str, np.ndarray]:
        r = _make_raw(ETH, n_days=4, base_price=1000.0)
        # Prior 12 4H bars [K - 13*48, K - 48) strictly bounded inside [990, 998]
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            r[c][K_WARMUP - 13 * 48 : K_WARMUP - 48] = 995.0
        r["high"][K_WARMUP - 13 * 48 : K_WARMUP - 48] = 998.0
        r["low"][K_WARMUP - 13 * 48 : K_WARMUP - 48] = 990.0
        return r

    raw_a = _make_breakout_raw()
    raw_a["close"][K_WARMUP] = 997.0
    raw_a["m_close"][K_WARMUP] = 997.0
    raw_a["low"][K_WARMUP] = 996.0
    p_a, e_a, st_a = _run_case(raw_a, True)
    assert p_a.filled is True
    assert e_a.filled is False
    assert e_a.status == "EXPIRED_CHANNEL_REENTRY"
    assert e_a.net_r_mod == 0.0
    assert st_a["expired_channel_reentry"] == 1

    # Case B: Wait bar low crosses frozen stop (1000 - 1.5*20 = 970) even if close recovers -> EXPIRED_STOP_CROSSED
    raw_b = _make_breakout_raw()
    raw_b["low"][K_WARMUP] = 969.0
    raw_b["close"][K_WARMUP] = 1002.0
    raw_b["m_close"][K_WARMUP] = 1002.0
    _, e_b, st_b = _run_case(raw_b, True)
    assert e_b.filled is False
    assert e_b.status == "EXPIRED_STOP_CROSSED"
    assert st_b["expired_stop_crossed"] == 1

    # Case C: Wait bar stays beyond channel (1004 > 998) & above stop -> fills at open@(K+2) (t0 + 10m)
    raw_c = _make_breakout_raw()
    for i in range(K_WARMUP, len(raw_c["open"])):
        px = 1004.0 if i == K_WARMUP else 1012.0
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            raw_c[c][i] = px
    p_c, e_c, st_c = _run_case(raw_c, True)
    assert e_c.filled is True
    assert e_c.first_fill_ms == sig.decision_ms + 2 * MS_5M
    assert p_c.first_fill_ms == sig.decision_ms + MS_5M
    assert st_c["entered_delayed"] == 1

    # Case D: Untreated signal (is_rej=False) retains exact P outcome
    p_d, e_d, _ = _run_case(raw_a, False)
    assert e_d == p_d


def test_b1_matched_risk_budget_conservation_and_forward_causality() -> None:
    sig_e = _make_sig(1)
    sig_b = _make_sig(1)
    pre = {
        T0: ClockPreState(
            clock_ms=T0,
            pre_nav=D("10000"),
            held=Exposure(),
            busy_assets=frozenset(),
            batch_signals={ETH: sig_e, BTC: sig_b},
            raw_batch=2,
            same_side_by_asset={ETH: 2, BTC: 2},
        )
    }
    arm_t = {
        (ETH, T0, 1): D("0.0175") * D("1.25"),
        (BTC, T0, 1): D("0.0175"),
    }
    ctrl_t = _build_matched_risk_targets(pre, arm_t)
    assert ctrl_t[(ETH, T0, 1)] == ctrl_t[(BTC, T0, 1)]
    assert sum(ctrl_t.values()) == sum(arm_t.values())

    # Synthetic multi-year dataset testing strict forward causality & missing-predictor P fallback
    rng = np.random.default_rng(99)
    rows = []
    for yr, base_ms in (
        (2023, FOLD_2023_START_MS),
        (2024, FOLD_2024_START_MS),
        (2025, FOLD_2025_START_MS),
        (2026, int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 1000),
    ):
        n_yr = 40 if yr == 2026 else 80
        for j in range(n_yr):
            oms = base_ms + (j * 2 + 1) * MS_DAY
            sym = ASSETS[j % 3]
            batch = 2 if j % 2 == 0 else 1
            in_p = j < 25
            x = rng.normal(0.0, 1.0, size=len(FCOLS15))
            x[0] = float(batch)
            y4 = int(x[2] - x[1] + 0.5 * batch + rng.normal(0, 0.5) > 0.5)
            verdict = "PASS" if (x[2] + batch > 1.5) else ("FAIL" if x[2] < -0.5 else "HOLD")
            rec = {
                "symbol": sym,
                "origin_ms": oms,
                "side": 1,
                "same_side_batch": batch,
                "in_pilot_200": in_p,
                "sol_valid": in_p and (j % 10 != 0),
                "v_hyd": verdict if in_p else "",
                "c_hyd": 0.75 if in_p else float("nan"),
                "v_nhi": verdict if in_p else "",
                "c_nhi": 0.80 if in_p else float("nan"),
                "v_sol": verdict if in_p else "",
                "c_sol": 0.70 if in_p else float("nan"),
                "y_4h_pos": y4,
                "ret_4h_atr": 0.6 if y4 else -0.6,
                "y_4h_maturity_ms": oms + MS_4H,
            }
            for c_name, val in zip(FCOLS15, x, strict=True):
                rec[c_name] = float(val)
            rows.append(rec)
    df = pd.DataFrame(rows)
    # Inject a NaN feature in 2024 -> must fall back to P (hi_q89=False) and increment missing count
    idx_2024 = int(df[df["origin_ms"] >= FOLD_2024_START_MS].index[0])
    df.loc[idx_2024, "t0_body_ratio"] = np.nan

    d1 = fit_d_forward(df)
    r1 = fit_r_forward(df)
    f1 = fit_f_forward_and_ablations(df)
    # 2023 warm-up must remain unsupported (P fallback)
    m2023 = df["origin_ms"].to_numpy() < FOLD_2024_START_MS
    assert not d1["hi_q89"][m2023].any()
    assert not r1["hi_q89"][m2023].any()
    assert not f1["hi_q89"][m2023].any()
    assert d1["missing_fallback_count"] == 1
    assert d1["hi_q89"][idx_2024] == False

    # Mutating 2025+ data must leave 2024 predictions & thresholds bit-for-bit identical!
    df_mut = df.copy()
    m2025 = df_mut["origin_ms"] >= FOLD_2025_START_MS
    df_mut.loc[m2025, "t0_body_ratio"] = -999.0
    df_mut.loc[m2025, "y_4h_pos"] = 0
    df_mut.loc[m2025, "v_hyd"] = "FAIL"
    d2 = fit_d_forward(df_mut)
    f2 = fit_f_forward_and_ablations(df_mut)
    m2024 = (df["origin_ms"].to_numpy() >= FOLD_2024_START_MS) & (
        df["origin_ms"].to_numpy() < FOLD_2025_START_MS
    )
    assert np.allclose(d1["scores"][m2024], d2["scores"][m2024], equal_nan=True)
    assert np.allclose(f1["scores"][m2024], f2["scores"][m2024], equal_nan=True)
    assert d1["folds"]["2024"]["thr_q89"] == d2["folds"]["2024"]["thr_q89"]

    # H gate activates ONLY when D and F have unique FPs and intersection improves precision
    d_hi = np.zeros(len(df), dtype=bool)
    f_hi = np.zeros(len(df), dtype=bool)
    idx_24_s2 = np.flatnonzero(m2024 & (df["same_side_batch"].to_numpy() >= 2))
    df_h = df.copy()
    df_h.loc[idx_24_s2[0], "y_4h_pos"] = 1
    df_h.loc[idx_24_s2[1], "y_4h_pos"] = 0  # unique FP of D
    df_h.loc[idx_24_s2[2], "y_4h_pos"] = 0  # unique FP of F
    d_hi[idx_24_s2[0]] = True
    d_hi[idx_24_s2[1]] = True
    f_hi[idx_24_s2[0]] = True
    f_hi[idx_24_s2[2]] = True
    h_res = evaluate_h_conditional_gate(df_h, d_hi, f_hi)
    assert h_res["fold_gates"]["2024"]["activated"] is False
    assert h_res["fold_gates"]["2025"]["activated"] is True
    assert h_res["any_fold_activated"] is True


# ---------------------------------------------------------------------------
# 3. B2 Native Parity, Xfast 2-vs-1 Recovery Reset, and Xwait Deferral Rules
# ---------------------------------------------------------------------------


def test_b2_standard_exact_native_parity_with_w2_x3_and_x3_prot() -> None:
    for asset, spec in ((ETH, X3_24H_EXT), (BTC, X3_PROT_72H_EXT)):
        raw = _make_raw(asset, n_days=6, base_price=1000.0)
        # Rally past 24H then pull back to trigger X3P_TRAIL on BTC or TIME on ETH
        for i in range(K_WARMUP + 2, K_WARMUP + 360):
            px = 1060.0 if i < K_WARMUP + 310 else 1020.0
            for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
                raw[c][i] = px
        tape = _to_tape(asset, raw)
        path = make_short72_paths(asset)[1]
        stop_px = D("970")
        qty = D("5")
        ref = run_episode_short72_lifecycle(
            tape,
            bar_idx=K_WARMUP,
            side=1,
            atr_4h=D("20"),
            exit_spec=spec,
            path=path,
            cash=D("10000"),
            ch12_high=D("998"),
            ch12_low=D("990"),
            ticket_override=(stop_px, qty),
            strict_mark_gap_unsupported=False,
        )
        got = run_b2_episode_lifecycle(
            tape,
            bar_idx=K_WARMUP,
            side=1,
            atr_4h=D("20"),
            exit_spec=spec,
            path=path,
            cash0=D("10000"),
            stop_px=stop_px,
            planned_qty=qty,
            ticket_unit=D("30"),
            ch12_high=D("998"),
            ch12_low=D("990"),
            exit_mode="STANDARD",
        )
        assert_short72_episode_parity(got.episode, ref, ctx=f"B2_STD_{asset}")
        assert got.episode.cash_qty_checkpoints == ref.cash_qty_checkpoints


def test_b2_xfast_two_consecutive_inside_and_recovery_reset() -> None:
    # 1) Single-bar dip inside ch12_high (997 <= 998) then immediate recovery to 1040:
    #    XFAST_1 triggers false exit; XFAST_2 resets on recovery and matches STANDARD!
    raw_rec = _make_raw(ETH, n_days=4, base_price=1000.0)
    # Bar K+1 fills at 1000; bar K+5 dips to 997 (inside ch12_high=998); bar K+6 recovers to 1040
    for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
        raw_rec[c][K_WARMUP + 5] = 997.0
    for i in range(K_WARMUP + 6, len(raw_rec["open"])):
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            raw_rec[c][i] = 1040.0
    tape_rec = _to_tape(ETH, raw_rec)
    path = make_short72_paths(ETH)[1]

    def _run(tp: Tape5m, mode):
        return run_b2_episode_lifecycle(
            tp,
            bar_idx=K_WARMUP,
            side=1,
            atr_4h=D("20"),
            exit_spec=X3_24H_EXT,
            path=path,
            cash0=D("10000"),
            stop_px=D("970"),
            planned_qty=D("5"),
            ticket_unit=D("30"),
            ch12_high=D("998"),
            ch12_low=D("990"),
            exit_mode=mode,
        )

    std = _run(tape_rec, "STANDARD")
    xf1 = _run(tape_rec, "XFAST_1")
    xf2 = _run(tape_rec, "XFAST_2")
    assert xf1.episode.exit_reason == "XFAST_1"
    assert xf1.xfast_triggered is True
    assert xf2.xfast_triggered is False
    assert xf2.episode.exit_reason == std.episode.exit_reason == "TIME"
    assert xf2.episode.net_usdt == std.episode.net_usdt

    # 2) Two consecutive closes inside ch12_high (K+5 and K+6 at 997) -> XFAST_2 triggers at K+6
    raw_2 = {k: v.copy() for k, v in raw_rec.items()}
    for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
        raw_2[c][K_WARMUP + 6] = 997.0
    xf2_hit = _run(_to_tape(ETH, raw_2), "XFAST_2")
    assert xf2_hit.xfast_triggered is True
    assert xf2_hit.episode.exit_reason == "XFAST_2"
    assert xf2_hit.xfast_trigger_ms == int(raw_2["time"][K_WARMUP + 6]) + MS_5M


def test_b2_xwait_defers_once_and_never_defers_hard_stop_prot_or_time() -> None:
    path_eth = make_short72_paths(ETH)[1]
    path_btc = make_short72_paths(BTC)[1]

    # Case A: At 4H close (bar K+47), close=999 <= signal_close=1000 (X3 invalidates) while > ch12_high=998.
    # Next 5m bar (K+48) recovers to 1005 -> XWAIT cancels soft exit and rides winner to 24H TIME!
    raw_rec = _make_raw(ETH, n_days=4, base_price=1000.0)
    for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
        raw_rec[c][K_WARMUP + 47] = 999.0
    for i in range(K_WARMUP + 48, len(raw_rec["open"])):
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            raw_rec[c][i] = 1025.0
    tp_rec = _to_tape(ETH, raw_rec)
    std_a = run_b2_episode_lifecycle(
        tp_rec,
        bar_idx=K_WARMUP,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_24H_EXT,
        path=path_eth,
        cash0=D("10000"),
        stop_px=D("970"),
        planned_qty=D("5"),
        ticket_unit=D("30"),
        ch12_high=D("998"),
        ch12_low=D("990"),
        exit_mode="STANDARD",
    )
    xw_a = run_b2_episode_lifecycle(
        tp_rec,
        bar_idx=K_WARMUP,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_24H_EXT,
        path=path_eth,
        cash0=D("10000"),
        stop_px=D("970"),
        planned_qty=D("5"),
        ticket_unit=D("30"),
        ch12_high=D("998"),
        ch12_low=D("990"),
        exit_mode="XWAIT",
    )
    assert std_a.episode.exit_reason == "X3_INVAL_4H"
    assert xw_a.xwait_deferred_count == 1
    assert xw_a.xwait_cancelled_count == 1
    assert xw_a.episode.exit_reason == "TIME"

    # Case B: Next 5m bar stays at 999 -> XWAIT confirms exit (XWAIT_CONFIRMED_4H)
    raw_conf = {k: v.copy() for k, v in raw_rec.items()}
    for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
        raw_conf[c][K_WARMUP + 48] = 999.0
    xw_b = run_b2_episode_lifecycle(
        _to_tape(ETH, raw_conf),
        bar_idx=K_WARMUP,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_24H_EXT,
        path=path_eth,
        cash0=D("10000"),
        stop_px=D("970"),
        planned_qty=D("5"),
        ticket_unit=D("30"),
        ch12_high=D("998"),
        ch12_low=D("990"),
        exit_mode="XWAIT",
    )
    assert xw_b.xwait_confirmed_count == 1
    assert xw_b.episode.exit_reason == "XWAIT_CONFIRMED_4H"

    # Case C: During wait bar K+48, intrabar low hits hard stop (970) -> PROTECTIVE triggers immediately!
    raw_stop = {k: v.copy() for k, v in raw_rec.items()}
    raw_stop["low"][K_WARMUP + 48] = 965.0
    raw_stop["m_low"][K_WARMUP + 48] = 965.0
    xw_c = run_b2_episode_lifecycle(
        _to_tape(ETH, raw_stop),
        bar_idx=K_WARMUP,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_24H_EXT,
        path=path_eth,
        cash0=D("10000"),
        stop_px=D("970"),
        planned_qty=D("5"),
        ticket_unit=D("30"),
        ch12_high=D("998"),
        ch12_low=D("990"),
        exit_mode="XWAIT",
    )
    assert xw_c.episode.stopped is True
    assert xw_c.episode.exit_reason == "PROTECTIVE"

    # Case D: Post-24H PROT floor (X3P_FLOOR) is NEVER deferred even when still beyond ch12_high=998
    raw_prot = _make_raw(BTC, n_days=5, base_price=1000.0)
    for i in range(K_WARMUP + 2, K_WARMUP + 288):
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            raw_prot[c][i] = 1020.0
    # At 24H+5m (bar K+288), drop to 999.5 <= entry_vwap(1000) while still > ch12_high(998)
    for i in range(K_WARMUP + 288, len(raw_prot["open"])):
        for c in ("open", "high", "low", "close", "m_open", "m_high", "m_low", "m_close"):
            raw_prot[c][i] = 999.5
    xw_d = run_b2_episode_lifecycle(
        _to_tape(BTC, raw_prot),
        bar_idx=K_WARMUP,
        side=1,
        atr_4h=D("20"),
        exit_spec=X3_PROT_72H_EXT,
        path=path_btc,
        cash0=D("10000"),
        stop_px=D("970"),
        planned_qty=D("5"),
        ticket_unit=D("30"),
        ch12_high=D("998"),
        ch12_low=D("990"),
        exit_mode="XWAIT",
    )
    assert xw_d.xwait_deferred_count == 0
    assert xw_d.episode.exit_reason == "X3P_FLOOR"


# ---------------------------------------------------------------------------
# 4. Simultaneous Moving-Block Bootstrap & Immutable Trial Accounting
# ---------------------------------------------------------------------------


def test_mbb_simultaneous_bounds_and_trial_ledger_dedup() -> None:
    rng = np.random.default_rng(2026)
    n = 120
    oms = np.array([FOLD_2024_START_MS + i * 2 * MS_DAY for i in range(n)], dtype=np.int64)
    d_a = rng.normal(0.05, 0.2, size=n)
    d_b = rng.normal(0.0, 0.2, size=n)
    d_c = rng.normal(-0.02, 0.2, size=n)

    res1 = evaluate_simultaneous_mbb(
        {"A": d_a, "B": d_b, "C": d_c},
        oms,
        cal_start_ms=FOLD_2024_START_MS,
        cal_end_excl_ms=FOLD_2024_START_MS + 250 * MS_DAY,
        n_resamples=400,
        seed=20261218,
    )
    res2 = evaluate_simultaneous_mbb(
        {"A": d_a, "B": d_b, "C": d_c},
        oms,
        cal_start_ms=FOLD_2024_START_MS,
        cal_end_excl_ms=FOLD_2024_START_MS + 250 * MS_DAY,
        n_resamples=400,
        seed=20261218,
    )
    assert res1 == res2
    for blk in ("14d", "28d"):
        c_a = res1[blk]["contrasts"]["A"]
        # Simultaneous 95% bound over 3 contrasts must be wider than pairwise 95% CI
        assert res1[blk]["q95_max_abs_t"] >= 1.9
        assert c_a["sim_ci95_lo"] <= c_a["ci95_lo"] + 1e-6
        assert c_a["sim_ci95_hi"] >= c_a["ci95_hi"] - 1e-6

    # Trial ledger immutable counters & family deduplication
    led = TrialLedger()
    r1 = led.log(
        event="t1", stage="B1", family_id="D", variant_id="D_fwd", charge_if_new_family=True
    )
    r2 = led.log(
        event="t2", stage="B1", family_id="D", variant_id="D_frz", charge_if_new_family=True
    )
    r3 = led.log(
        event="t3", stage="B1", family_id=None, variant_id="CTRL", charge_if_new_family=False
    )
    r4 = led.log(
        event="t4", stage="B2", family_id="Xfast", variant_id="Xfast", charge_if_new_family=True
    )
    assert r1["m_v21_increment"] == 1
    assert r2["m_v21_increment"] == 0
    assert r3["m_v21_increment"] == 0
    assert r4["m_v21_increment"] == 1
    assert led.m_v21_package_delta == 2
    assert led.m_v21_cumulative == IMMUTABLE_COUNTERS["M_v21_prior"] + 2
    assert r4["immutable_counters"]["M_global"] == 34
    assert r4["immutable_counters"]["M_2.0"] == 1
    assert r4["immutable_counters"]["r21_wp4_seq"] == "2-313"
