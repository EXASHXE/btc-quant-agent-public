"""Synthetic offline tests for Research 2.1 Track B continuous policies & controls."""

from __future__ import annotations

from dataclasses import replace
from math import exp, isclose, log, sqrt, tanh

import numpy as np
import pytest
from quant_research._common import DAY, HOUR, MINUTE, ZERO, D, ResearchError
from quant_research.ml_research.empirical.contracts import HOLDOUT_CUTOFF_MS
from quant_research.v2.economics import Mark, Settlement, reduce_events
from quant_research.v2.r21_learner import SCORE_START_MS, FitStatus
from quant_research.v2.r21_track_b import (
    BARS_PER_DAY,
    CAPITAL,
    STEP,
    Bar4h,
    Bar5m,
    PolicyB,
    ScenarioB,
    TrackBMarket,
    compute_daily_risk_inputs,
    exposure_match_diagnostics,
    run_scaled_parent,
    run_track_b,
    trend_gate,
    vol_target_weight,
)

S = SCORE_START_MS  # 2023-01-01 00:00 UTC


def _build_synthetic_market(
    *,
    start_ms: int,
    end_ms: int,
    warmup_days: int = 30,
    base_price: float = 20000.0,
    day_vol_fn=None,
    day_drift_fn=None,
    settlement_rate: str = "0.0001",
    include_settlements: bool = True,
    bar_overrides: dict[int, dict] | None = None,
    drop_bar_opens: set[int] | None = None,
    bars_4h: tuple[Bar4h, ...] | None = None,
    cent_precision: bool = False,
) -> TrackBMarket:
    """Build a synthetic 5m BTCUSDT TrackBMarket with controlled per-day variance & drift."""
    first_open = start_ms - warmup_days * DAY - 4 * HOUR - STEP
    drop_set = drop_bar_opens or set()
    overrides = bar_overrides or {}

    bars: list[Bar5m] = []
    marks: list[Mark] = []
    settlements: list[Settlement] = []
    funding_times: list[int] = []

    price = base_price
    cur = first_open
    step_idx = 0
    while cur < end_ms:
        day_idx = (cur - start_ms) // DAY
        sigma_day = 0.02 if day_vol_fn is None else float(day_vol_fn(day_idx))
        drift_day = 0.0 if day_drift_fn is None else float(day_drift_fn(day_idx))
        # Per-5m step move so sum of 288 squared log returns ~ sigma_day^2.
        step_mag = sigma_day / sqrt(BARS_PER_DAY)
        sign = 1.0 if (step_idx % 2 == 0) else -1.0
        log_ret = drift_day / BARS_PER_DAY + sign * step_mag
        open_f = price
        close_f = price * exp(log_ret)
        price = close_f

        if cent_precision:
            open_dec = D(f"{open_f:.2f}")
            # Guarantee off-$0.10 cent precision on execution opens when requested.
            if open_dec % D("0.10") == ZERO:
                open_dec += D("0.03")
            close_dec = D(f"{close_f:.2f}")
        else:
            open_dec = D(f"{open_f:.2f}")
            close_dec = D(f"{close_f:.2f}")

        if cur not in drop_set:
            bar = Bar5m(open_ms=cur, open=open_dec, close=close_dec)
            if cur in overrides:
                bar = replace(bar, **overrides[cur])
            bars.append(bar)

        # Provide exact closed 5m marks on scoring window [max(start_ms, SCORE_START_MS), end_ms).
        score_start = max(start_ms, SCORE_START_MS)
        if score_start <= cur < end_ms:
            marks.append(Mark(cur, cur, open_dec, "SYN_MARK"))
            if include_settlements and cur % (8 * HOUR) == 0:
                funding_times.append(cur)
                settlements.append(Settlement(cur, D(settlement_rate), "SYN_FUND"))

        cur += STEP
        step_idx += 1

    return TrackBMarket(
        start_ms=start_ms,
        end_ms=end_ms,
        bars=tuple(bars),
        marks=tuple(marks),
        settlements=tuple(settlements),
        funding_times=tuple(funding_times),
        bars_4h=bars_4h,
    )


def test_exact_rv_v1_v7_v28_8065_closes_and_no_gap_bridging():
    # Construct exact alternating prices p0=100.00, p1=101.00 across 28 days -> exact analytical RV.
    p0, p1 = D("100.00"), D("101.00")
    step_lr_sq = log(101.0 / 100.0) ** 2
    expected_rv = BARS_PER_DAY * step_lr_sq

    # Supply exactly 8,065 consecutive closes ending at S: close_ms in [S - 28d, S].
    # That means open_ms in [S - 28d - 5m, S - 5m] inclusive (8,065 bars) plus scoring day bars.
    bars = []
    start_open = S - 28 * DAY - STEP
    end_ms = S + DAY
    cur = start_open
    k = 0
    while cur < end_ms:
        px = p0 if k % 2 == 0 else p1
        bars.append(Bar5m(open_ms=cur, open=px, close=px))
        cur += STEP
        k += 1
    marks = tuple(Mark(t, t, p0, "SYN") for t in range(S, end_ms, STEP))
    market = TrackBMarket(S, end_ms, tuple(bars), marks, (), ())

    inputs = compute_daily_risk_inputs(market)
    assert len(inputs) == 1
    inp = inputs[0]
    assert inp.risk_valid is True
    assert isclose(inp.v1, expected_rv, rel_tol=1e-12)
    assert isclose(inp.v7, expected_rv, rel_tol=1e-12)
    assert isclose(inp.v28, expected_rv, rel_tol=1e-12)
    assert isclose(inp.d_var, expected_rv, rel_tol=1e-12)
    # Without the extra 47 bars before S - 28d, the 4h closing bucket at S - 28d is incomplete.
    assert inp.trend_valid is False

    # Dropping a SINGLE 5m bar anywhere in the 8,065-close window suppresses V28 without bridging.
    for drop_open in (S - 28 * DAY - STEP, S - 14 * DAY, S - STEP):
        dropped = TrackBMarket(
            S, end_ms, tuple(b for b in bars if b.open_ms != drop_open), marks, (), ()
        )
        d_inp = compute_daily_risk_inputs(dropped)[0]
        assert d_inp.risk_valid is False
        assert d_inp.v28 is None

    # Delayed availability (available_ms > decision_ms) suppresses that bar at S.
    late_bars = tuple(replace(b, available_ms=S + 1) if b.open_ms == S - STEP else b for b in bars)
    late_inp = compute_daily_risk_inputs(TrackBMarket(S, end_ms, late_bars, marks, (), ()))[0]
    assert late_inp.risk_valid is False

    # Lookahead bar (available_ms < close_ms) raises ResearchError.
    bad_bars = (replace(bars[0], available_ms=bars[0].open_ms), *bars[1:])
    with pytest.raises(ResearchError):
        compute_daily_risk_inputs(TrackBMarket(S, end_ms, bad_bars, marks, (), ()))

    # Zero-variance flat prices are rejected (variance must be strictly positive).
    flat_bars = tuple(replace(b, open=p0, close=p0) for b in bars)
    flat_inp = compute_daily_risk_inputs(TrackBMarket(S, end_ms, flat_bars, marks, (), ()))[0]
    assert flat_inp.risk_valid is False and flat_inp.v28 is None


def test_bd_bt_m_formulas_and_long_only_trend_gate():
    assert isclose(vol_target_weight(0.0004), 0.5, rel_tol=1e-12)  # sqrt=0.02 -> 0.01/0.02=0.5
    assert isclose(vol_target_weight(0.000025), 1.0, rel_tol=1e-12)  # capped at 1.0
    g_neg = trend_gate(10000.0, 40000.0, 0.0004)
    g_pos = trend_gate(40000.0, 10000.0, 0.0004)
    assert 0.0 <= g_neg < 0.01 and 0.99 < g_pos <= 1.0

    # Market with falling then rising trend and higher recent vol vs older vol.
    def vol_fn(d):
        return 0.04 if d >= -1 else 0.015

    market = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 5 * DAY,
        day_vol_fn=vol_fn,
        day_drift_fn=lambda d: -0.02,
    )
    bd = run_track_b(market, PolicyB.BD)
    bt = run_track_b(market, PolicyB.BT)
    m_ctrl = run_track_b(market, PolicyB.M)

    assert bd.selectable is True and bd.control_only is False and bd.diagnostic_only is False
    assert bt.selectable is True and bt.control_only is False and bt.diagnostic_only is False
    assert m_ctrl.selectable is False and m_ctrl.control_only is True

    # Verify exact analytical targets on day 0.
    inp0 = bd.risk_inputs[0]
    assert inp0.common_valid
    assert isclose(bd.decisions[0].target_weight, vol_target_weight(inp0.d_var), rel_tol=1e-12)
    assert isclose(m_ctrl.decisions[0].target_weight, vol_target_weight(inp0.v28), rel_tol=1e-12)
    expected_g = 0.5 * (1.0 + tanh(log(inp0.close_4h / inp0.close_4h_28d) / sqrt(28.0 * inp0.v28)))
    assert isclose(bt.decisions[0].trend_g, expected_g, rel_tol=1e-12)
    assert isclose(
        bt.decisions[0].target_weight, expected_g * vol_target_weight(inp0.d_var), rel_tol=1e-12
    )
    # BT must remain strictly long-only (>= 0) even during downtrend.
    assert all(0.0 <= d.target_weight <= 1.0 for d in bt.decisions)
    assert all(p.quantity >= ZERO for p in bt.postings)

    # Explicit Bar4h support works identically and rejects stale 4h bars.
    explicit_4h = (
        Bar4h(S - 28 * DAY, S - 28 * DAY, D("25000.00")),
        Bar4h(S, S, D("20000.00")),
    )
    bt_explicit = run_track_b(replace(market, bars_4h=explicit_4h), PolicyB.BT)
    assert isclose(
        bt_explicit.decisions[0].trend_g,
        trend_gate(20000.0, 25000.0, bt_explicit.risk_inputs[0].v28),
        rel_tol=1e-12,
    )
    # Day 1 has no Bar4h at S + DAY -> BT blocks new risk while BD is unaffected.
    assert bt_explicit.decisions[1].no_new_risk is True
    assert bt_explicit.decisions[1].reason == "MISSING_TREND_INPUT"


def test_bl_purge_training_only_smearing_zero_leakage_and_qlike():
    # Build 2022 training prefix (35 days before 2023-01-01) + 2023 Q1 scoring (15 days).
    train_start = S - 35 * DAY
    end_ms = S + 15 * DAY

    def vol_fn(d):
        # Varying vol regimes so log_v1, log_v7, log_v28 are non-constant and informative.
        return 0.012 + 0.015 * ((d % 11) / 10.0)

    market = _build_synthetic_market(
        start_ms=train_start,
        end_ms=end_ms,
        warmup_days=30,
        day_vol_fn=vol_fn,
    )
    bl = run_track_b(market, PolicyB.BL)
    assert bl.status == "OK"
    assert bl.selectable is True
    assert len(bl.folds) == 1
    fold0 = bl.folds[0]
    bm0 = bl.bl_models[0]
    assert fold0.status == FitStatus.OK
    assert bm0.model is not None and bm0.smearing is not None and bm0.smearing > 0.0

    # Verify purge: day S - DAY (2022-12-31) has horizon = S + 5m > S -> MUST be purged!
    pre_labels = [lbl for lbl in bl.labels if lbl.decision_ms < S]
    assert any(lbl.decision_ms == S - DAY and lbl.horizon_ms == S + STEP for lbl in pre_labels)
    assert fold0.n_raw == len(pre_labels)
    assert fold0.n_mature == len(pre_labels) - 1  # exactly 2022-12-31 purged!

    # Hand-check Duan smearing strictly on mature training rows only.
    mature_labels = [lbl for lbl in pre_labels if lbl.horizon_ms < S and lbl.available_ms < S]
    x_tr = np.array([lbl.features for lbl in mature_labels], dtype=np.float64)
    y_tr = np.array([lbl.log_ratio_target for lbl in mature_labels], dtype=np.float64)
    preds_tr = bm0.model.predict(x_tr, ("log_v1", "log_v7", "log_v28"))
    expected_smearing = float(np.mean(np.exp(y_tr - preds_tr)))
    assert isclose(bm0.smearing, expected_smearing, rel_tol=1e-12)

    # Verify L = D * exp(pred) * smearing on day 0.
    d0 = bl.decisions[0]
    inp0 = bl.risk_inputs[0]
    pred0 = float(
        bm0.model.predict(
            [[log(inp0.v1), log(inp0.v7), log(inp0.v28)]], ("log_v1", "log_v7", "log_v28")
        )[0]
    )
    expected_l = inp0.d_var * exp(pred0) * bm0.smearing
    assert isclose(d0.l_var, expected_l, rel_tol=1e-12)
    assert isclose(d0.target_weight, vol_target_weight(expected_l), rel_tol=1e-12)

    # Zero validation leakage: mutate post-cutoff opens (including purged S - DAY's next-day open S+5m)
    # and verify fold0 model, smearing and hashes are bit-for-bit identical!
    mutated_bars = []
    for b in market.bars:
        if b.open_ms >= S + STEP:
            # Wildly distort post-cutoff opens by 3x on alternate bars.
            factor = D("2.50") if ((b.open_ms // STEP) % 2 == 0) else D("0.70")
            mutated_bars.append(replace(b, open=(b.open * factor).quantize(D("0.01"))))
        else:
            mutated_bars.append(b)
    mutated_marks = tuple(
        replace(m, price=next(b.open for b in mutated_bars if b.open_ms == m.time_ms))
        if m.time_ms >= S + STEP
        else m
        for m in market.marks
    )
    bl_mut = run_track_b(replace(market, bars=tuple(mutated_bars), marks=mutated_marks), PolicyB.BL)
    assert bl_mut.bl_models[0].model.model_hash == bm0.model.model_hash
    assert bl_mut.bl_models[0].smearing == bm0.smearing
    assert bl_mut.bl_models[0].bl_model_hash == bm0.bl_model_hash

    # Delayed label_available_ms == S purges an otherwise mature training day without altering prices.
    delayed_open = train_start + STEP
    on_time = run_track_b(
        replace(
            market,
            bars=tuple(
                replace(b, label_available_ms=S - 1) if b.open_ms == delayed_open else b
                for b in market.bars
            ),
        ),
        PolicyB.BL,
    )
    late = run_track_b(
        replace(
            market,
            bars=tuple(
                replace(b, label_available_ms=S) if b.open_ms == delayed_open else b
                for b in market.bars
            ),
        ),
        PolicyB.BL,
    )
    assert on_time.folds[0].n_mature == fold0.n_mature
    assert late.folds[0].n_mature == fold0.n_mature - 1
    assert late.bl_models[0].bl_model_hash != on_time.bl_models[0].bl_model_hash

    # Verify QLIKE diagnostics populated on scoring days with valid forward y (14 of 15 days).
    assert bl.qlike is not None
    assert bl.qlike.n_scored == 14
    assert bl.qlike.mean_qlike_l is not None and bl.qlike.mean_qlike_d is not None
    assert isclose(
        bl.qlike.mean_qlike_improvement,
        bl.qlike.mean_qlike_d - bl.qlike.mean_qlike_l,
        rel_tol=1e-12,
    )
    assert bl.qlike.calibration_ratio_l is not None and bl.qlike.calibration_ratio_l > 0.0


def test_controls_scaled_parent_causality_bt_bl_and_noband_ablation():
    # 45 scoring days so scaled parent exercises both warm-up (< 28) and causal post-warmup (>= 28).
    train_start = S - 30 * DAY
    end_ms = S + 45 * DAY

    def vol_fn(d):
        return 0.015 + 0.01 * ((d % 7) / 6.0)

    market = _build_synthetic_market(
        start_ms=train_start,
        end_ms=end_ms,
        warmup_days=30,
        day_vol_fn=vol_fn,
        day_drift_fn=lambda d: 0.002 if d % 4 < 2 else -0.001,
    )
    cash_run = run_track_b(market, PolicyB.CASH)
    bh_run = run_track_b(market, PolicyB.BH)
    bd_run = run_track_b(market, PolicyB.BD)
    bt_run = run_track_b(market, PolicyB.BT)
    bl_run = run_track_b(market, PolicyB.BL)

    # CASH stays 100% flat at initial capital.
    assert cash_run.control_only is True and cash_run.selectable is False
    assert cash_run.fills == ()
    assert cash_run.attribution.final_nav == CAPITAL
    assert cash_run.attribution.mean_abs_exposure == 0.0

    # BH enters once at first actionable open, holds without arbitrary drift churn, flattens at end.
    # Tiny funding debits may trigger cap checks that log DUST until notional >= $50 or CAP_REDUCED.
    assert bh_run.control_only is True and bh_run.selectable is False
    assert bh_run.decisions[0].reason == "FILLED_OPEN"
    assert all(d.reason in ("HOLD_BH", "CAP_REDUCED", "DUST") for d in bh_run.decisions[1:])
    assert all(
        (d.band_override is True and d.marked_weight > D(1))
        for d in bh_run.decisions[1:]
        if d.reason in ("CAP_REDUCED", "DUST")
    )
    assert bh_run.fills[-1].time_ms == end_ms - 2 * STEP

    # Causal 28-decision exposure-scaled parent: scale BT against parent BD.
    scaled_bd = run_scaled_parent(market, candidate=bt_run, parent=bd_run)
    assert scaled_bd.control_only is True and scaled_bd.selectable is False
    # Warm-up (first 28 decisions): scale_factor == 1.0.
    for i in range(28):
        assert scaled_bd.decisions[i].scale_factor == 1.0
        assert isclose(
            scaled_bd.decisions[i].target_weight, bd_run.decisions[i].target_weight, rel_tol=1e-12
        )
    # Post-warm-up (decision 28 onward): exact ratio of preceding 28 decisions (< t).
    for i in range(28, 45):
        cand_sum = sum(bt_run.decisions[j].target_weight for j in range(i - 28, i))
        par_sum = sum(bd_run.decisions[j].target_weight for j in range(i - 28, i))
        expected_scale = min(1.0, cand_sum / par_sum)
        assert isclose(scaled_bd.decisions[i].scale_factor, expected_scale, rel_tol=1e-12)
        assert isclose(
            scaled_bd.decisions[i].target_weight,
            expected_scale * bd_run.decisions[i].target_weight,
            rel_tol=1e-12,
        )

    # Zero lookahead check: mutate candidate targets at index >= 30 -> indices <= 30 unchanged!
    mutated_cand_decisions = tuple(
        replace(d, target_weight=0.05) if idx >= 30 else d for idx, d in enumerate(bt_run.decisions)
    )
    mutated_cand = replace(bt_run, decisions=mutated_cand_decisions)
    scaled_mut = run_scaled_parent(market, candidate=mutated_cand, parent=bd_run)
    for i in range(31):  # index 30 uses 2..29 (< 30), so index 30 itself MUST be unchanged!
        assert scaled_mut.decisions[i].scale_factor == scaled_bd.decisions[i].scale_factor
        assert scaled_mut.decisions[i].target_weight == scaled_bd.decisions[i].target_weight
    # Index 31 sees mutated index 30 -> scale changes!
    assert scaled_mut.decisions[31].scale_factor != scaled_bd.decisions[31].scale_factor

    # Zero parent sum handled safely without NaN.
    scaled_zero_par = run_scaled_parent(market, candidate=bt_run, parent=cash_run)
    assert all(d.target_weight == 0.0 for d in scaled_zero_par.decisions)

    # Residual exposure & realized beta mismatch reported.
    assert scaled_bd.exposure_match is not None
    assert scaled_bd.exposure_match.n_common_days == 45
    assert scaled_bd.exposure_match.residual_exposure_mismatch is not None
    assert scaled_bd.exposure_match.realized_beta_mismatch is not None
    explicit_match = exposure_match_diagnostics(bt_run, scaled_bd, market=market)
    assert explicit_match == scaled_bd.exposure_match

    # BT_BL interaction diagnostic reuses frozen S1 BL models.
    bt_bl = run_track_b(market, PolicyB.BT_BL, base=bl_run)
    assert bt_bl.diagnostic_only is True and bt_bl.selectable is False
    assert bt_bl.bl_models == bl_run.bl_models
    for d_btbl, d_bl, d_bt in zip(bt_bl.decisions, bl_run.decisions, bt_run.decisions, strict=True):
        assert isclose(
            d_btbl.target_weight, d_bt.trend_g * vol_target_weight(d_bl.l_var), rel_tol=1e-12
        )

    # No-band friction ablation increases turnover & fees relative to 10bp risk band.
    for pol in (PolicyB.BD, PolicyB.BL, PolicyB.BT):
        base_arg = bl_run if pol == PolicyB.BL else None
        banded = run_track_b(market, pol, band_enabled=True, base=base_arg)
        noband = run_track_b(market, pol, band_enabled=False, base=base_arg)
        assert noband.diagnostic_only is True and noband.selectable is False
        assert noband.attribution.total_fee_cost >= banded.attribution.total_fee_cost
        assert noband.attribution.mean_daily_turnover >= banded.attribution.mean_daily_turnover


def test_risk_band_hold_rebalance_overrides_dust_reserve_margin_and_no_new_risk():
    # 1. Band hold vs rebalance outside 10bp daily risk tolerance + round-toward-zero sizing.
    # Day -1..0: vol=0.02 -> target=0.50 -> enters at day 0.
    # Day 0: vol=0.0205 -> at day 1 midnight tiny shift -> HOLD_IN_BAND.
    # Day 1: vol=0.0800 -> at day 2 midnight large V1/D jump -> outside band -> FILLED_REDUCE.
    def vol_band(d):
        if d < 0:
            return 0.0200
        if d == 0:
            return 0.0205
        return 0.0800

    m_band = _build_synthetic_market(
        start_ms=S, end_ms=S + 4 * DAY, day_vol_fn=vol_band, include_settlements=False
    )
    r_band = run_track_b(m_band, PolicyB.BD, band_enabled=True)
    assert r_band.decisions[0].reason == "FILLED_OPEN"
    assert r_band.decisions[1].reason == "HOLD_IN_BAND"
    assert r_band.decisions[1].band_triggered is False
    assert r_band.decisions[2].reason == "FILLED_REDUCE"
    assert r_band.decisions[2].band_triggered is True
    # Verify round-toward-zero to 0.001 lot_step on day 0.
    d0 = r_band.decisions[0]
    expected_q0 = (
        (D(str(d0.target_weight)) * d0.nav_decision / d0.mark_decision) / D("0.001")
    ).to_integral_value(rounding="ROUND_DOWN") * D("0.001")
    assert d0.delta_qty == expected_q0

    # 2. Gross cap reduction (> 1x NAV) overrides band even on BH or when inputs are missing!
    # Apply a large positive funding debit so cash drops negative and marked_weight > 1.0 on day 1.
    m_cap = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 3 * DAY,
        day_vol_fn=lambda d: 0.005,  # low vol -> w(D) = 1.0
        settlement_rate="0.02",  # 2% per 8h funding debit pushes cash negative -> marked_weight > 1
    )
    r_cap = run_track_b(m_cap, PolicyB.BH)
    assert r_cap.decisions[0].reason == "FILLED_OPEN"
    assert r_cap.decisions[1].marked_weight > D(1)
    assert r_cap.decisions[1].band_override is True
    assert r_cap.decisions[1].reason == "CAP_REDUCED"
    assert r_cap.decisions[1].delta_qty < ZERO

    # Cap reduction still executes even when day 1's risk inputs are missing (NO NEW RISK)!
    drop_day1_bar = S + 12 * HOUR
    m_cap_missing = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 3 * DAY,
        day_vol_fn=lambda d: 0.005,
        settlement_rate="0.02",
        drop_bar_opens={drop_day1_bar},
    )
    r_cap_bd = run_track_b(m_cap_missing, PolicyB.BD)
    assert r_cap_bd.decisions[0].reason == "FILLED_OPEN"
    assert r_cap_bd.decisions[1].marked_weight > D(1)
    assert r_cap_bd.decisions[1].no_new_risk is True
    assert r_cap_bd.decisions[1].reason == "CAP_REDUCED"

    # 3. Full exit (target == 0) overrides the band even when tiny risk_drift <= 0.001.
    # Use SCALED_PARENT with parent=CASH on day 1 (or tiny position) -> force full exit override.
    m_exit = _build_synthetic_market(
        start_ms=S, end_ms=S + 3 * DAY, day_vol_fn=lambda d: 0.25, include_settlements=False
    )
    bd_small = run_track_b(m_exit, PolicyB.BD)
    # Build synthetic explicit Bar4h making trend_g tiny then 0? Even simpler: BT with huge drop.
    # Construct a scenario where q > 0 on day 0 and target == 0 on day 1 via SCALED_PARENT.
    fake_parent_dec = (
        replace(bd_small.decisions[0], target_weight=0.04),
        replace(bd_small.decisions[1], target_weight=0.0),
        replace(bd_small.decisions[2], target_weight=0.0),
    )
    fake_parent = replace(bd_small, decisions=fake_parent_dec)
    r_exit = run_scaled_parent(m_exit, candidate=fake_parent, parent=fake_parent)
    assert r_exit.decisions[0].reason == "FILLED_OPEN"
    assert r_exit.decisions[1].band_override is True
    assert r_exit.decisions[1].reason == "EXITED"
    assert r_exit.decisions[1].delta_qty == -r_exit.decisions[0].delta_qty

    # 4. DUST cancellation when order notional < $50.
    m_dust = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 2 * DAY,
        day_vol_fn=lambda d: 3.0,  # w(D) ~ 0.0033 -> ~$33 < $50 min_notional
        include_settlements=False,
    )
    r_dust = run_track_b(m_dust, PolicyB.BD)
    assert r_dust.decisions[0].reason == "DUST"
    assert r_dust.fills == ()

    # 5. Reserve cancellation at open when open price jumps up past reserve.
    m_res = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 2 * DAY,
        day_vol_fn=lambda d: 0.005,  # target = 1.0
        include_settlements=False,
        bar_overrides={S + STEP: {"open": D("21500.00")}},
    )
    r_res = run_track_b(m_res, PolicyB.BD)
    assert r_res.decisions[0].reason == "RESERVE_CANCELED"

    # 6. margin_safe=False cancels increases while preserving valid reductions!
    m_margin = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 3 * DAY,
        day_vol_fn=lambda d: (
            0.02 if d < 0 else 0.08
        ),  # day 0 completes at S+DAY with 0.08 vol -> reduce at day 1
        include_settlements=False,
        bar_overrides={S + DAY + STEP: {"margin_safe": False}},
    )
    r_margin_reduce = run_track_b(m_margin, PolicyB.BD)
    assert r_margin_reduce.decisions[0].reason == "FILLED_OPEN"
    assert r_margin_reduce.decisions[1].reason == "FILLED_REDUCE"  # reduction preserved!

    m_margin_inc = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 2 * DAY,
        day_vol_fn=lambda d: 0.02,
        include_settlements=False,
        bar_overrides={S + STEP: {"margin_safe": False}},
    )
    r_margin_inc = run_track_b(m_margin_inc, PolicyB.BD)
    assert r_margin_inc.decisions[0].reason == "MARGIN_CANCELED"
    assert r_margin_inc.decisions[0].fill is None
    assert r_margin_inc.decisions[1].reason == "FILLED_OPEN"

    # 7. FitStatus != OK on BL blocks new risk with NO policy switch and NO refit liquidation!
    # Start right at S (no 2022 training data) -> Q1 BL has UNSUPPORTED_INSUFFICIENT_SPANS.
    m_nofit = _build_synthetic_market(start_ms=S, end_ms=S + 3 * DAY, include_settlements=False)
    bl_nofit = run_track_b(m_nofit, PolicyB.BL)
    assert bl_nofit.folds[0].status == FitStatus.UNSUPPORTED_INSUFFICIENT_SPANS
    assert all(d.no_new_risk is True for d in bl_nofit.decisions)
    assert all(
        d.reason == FitStatus.UNSUPPORTED_INSUFFICIENT_SPANS.value for d in bl_nofit.decisions
    )
    assert bl_nofit.fills == ()  # did NOT fall back to BD or M!


def test_scenarios_frozen_bl_cent_precision_april30_stub_and_wp1_conservation():
    # Cover 2026-04-28 .. 2026-05-01 (April 30 final midnight stub right up to HOLDOUT_CUTOFF_MS).
    # Include a small pre-scoring training period before 2026-04-01? Even simpler: test scenarios
    # on a 2023 Q1 market with BL trained in 2022, AND test April 30 stub directly up to HOLDOUT_CUTOFF_MS!
    train_start = S - 25 * DAY
    end_ms = S + 6 * DAY

    def vol_fn(d):
        return 0.015 + 0.012 * ((d % 5) / 4.0)

    market = _build_synthetic_market(
        start_ms=train_start,
        end_ms=end_ms,
        warmup_days=30,
        day_vol_fn=vol_fn,
        settlement_rate="-0.0005",  # negative rate = credit to longs (discarded in S5/COMBINED)
        cent_precision=True,
    )
    bl_s1 = run_track_b(market, PolicyB.BL, scenario=ScenarioB.S1)
    assert bl_s1.status == "OK" and bl_s1.fills
    # NB-01: Verify cent-precision BTC fill reference prices (off $0.10 tick) are preserved verbatim!
    assert any(f.reference % D("0.10") != ZERO for f in bl_s1.fills)

    # Stress runs MUST require matching S1 BL base and NEVER refit.
    with pytest.raises(ResearchError):
        run_track_b(market, PolicyB.BL, scenario=ScenarioB.S2)

    bl_s2 = run_track_b(market, PolicyB.BL, scenario=ScenarioB.S2, base=bl_s1)
    bl_s5 = run_track_b(market, PolicyB.BL, scenario=ScenarioB.S5, base=bl_s1)
    bl_slow = run_track_b(market, PolicyB.BL, scenario=ScenarioB.SLOW, base=bl_s1)
    bl_comb = run_track_b(market, PolicyB.BL, scenario=ScenarioB.COMBINED, base=bl_s1)

    for stress in (bl_s2, bl_s5, bl_slow, bl_comb):
        assert stress.status == "OK"
        assert stress.diagnostic_only is True and stress.selectable is False
        assert stress.bl_models == bl_s1.bl_models  # exact frozen S1 models reused!

    # S2 has higher fees & slip than S1.
    assert bl_s2.attribution.total_fee_cost > bl_s1.attribution.total_fee_cost
    assert bl_s2.attribution.total_slip_cost > bl_s1.attribution.total_slip_cost
    # S5 discards funding credits (negative rate for long -> positive funding in S1, zero in S5).
    assert bl_s1.attribution.total_funding_pnl > ZERO
    assert bl_s5.attribution.total_funding_pnl == ZERO
    # SLOW executes at +15m instead of +5m.
    assert bl_s1.decisions[0].scheduled_exec_ms == S + 5 * MINUTE
    assert bl_slow.decisions[0].scheduled_exec_ms == S + 15 * MINUTE
    assert bl_comb.decisions[0].scheduled_exec_ms == S + 15 * MINUTE

    # Exact WP1 conservation identity on every scenario.
    for run in (bl_s1, bl_s2, bl_s5, bl_slow, bl_comb):
        attr = run.attribution
        assert attr.net_pnl == (
            attr.gross_price_pnl
            - attr.total_fee_cost
            - attr.total_slip_cost
            + attr.total_funding_pnl
        )
        # Re-reduce independently through WP1 reduce_events and verify bit-for-bit NAV equality.
        s_marks = [m for m in market.marks if S <= m.time_ms < end_ms]
        s_settles = [s for s in market.settlements if S <= s.time_ms < end_ms]
        s_ft = [t for t in market.funding_times if S <= t < end_ms]
        if run.scenario.adverse_only_funding:
            # S5/COMBINED zeroed all credits since all synthetic rates are negative for long.
            s_settles = [replace(s, rate=ZERO) for s in s_settles]
        rank = {"PROTECTIVE": 1, "EXIT": 3, "OPEN": 4}
        ordered = sorted(
            (*s_marks, *s_settles, *run.fills),
            key=lambda e: (
                e.time_ms,
                0 if isinstance(e, Mark) else 2 if isinstance(e, Settlement) else rank[e.phase],
            ),
        )
        direct = reduce_events(
            ordered,
            initial_cash=CAPITAL,
            start_ms=S,
            end_ms=end_ms,
            funding_times=s_ft,
            tick=D("0.01"),
            lot_step=D("0.001"),
        )
        assert direct[-1].nav == run.postings[-1].nav == attr.final_nav
        assert direct[-1].quantity == ZERO

    # April 30, 2026 final midnight stub right up to HOLDOUT_CUTOFF_MS (2026-05-01 00:00 UTC).
    apr_start = HOLDOUT_CUTOFF_MS - 3 * DAY  # 2026-04-28 00:00 UTC
    m_stub = _build_synthetic_market(
        start_ms=apr_start,
        end_ms=HOLDOUT_CUTOFF_MS,
        warmup_days=30,
        day_vol_fn=lambda d: 0.02,
    )
    bd_stub = run_track_b(m_stub, PolicyB.BD)
    assert bd_stub.status == "OK"
    assert bd_stub.daily.calendar_dates[-1] == HOLDOUT_CUTOFF_MS - DAY  # 2026-04-30 UTC
    assert all(bd_stub.daily.valid_date)
    # April 30 has no May open following -> realized_y is None, yet decision executes & flattens at 23:50.
    assert bd_stub.decisions[-1].decision_ms == HOLDOUT_CUTOFF_MS - DAY
    assert bd_stub.decisions[-1].realized_y is None
    assert bd_stub.fills[-1].time_ms == HOLDOUT_CUTOFF_MS - 2 * STEP
    assert bd_stub.postings[-1].quantity == ZERO


def test_bl_expanding_quarters_high_loss_qlike_offgrid_funding_and_determinism():
    # Span across 2023-Q1 into 2023-Q2 (2023-04-01 = S + 90*DAY) to verify expanding refit,
    # purge at Q2 boundary, no refit liquidation, high-loss-day QLIKE diagnostics, and determinism.
    q2_start = S + 90 * DAY  # 2023-04-01 00:00 UTC
    train_start = S - 15 * DAY
    end_ms = q2_start + 5 * DAY

    def vol_fn(d):
        return 0.015 + 0.012 * ((d % 9) / 8.0)

    def drift_fn(d):
        # Sharp crash on scoring day 5 (d=20 since start_ms=S-15d) so daily_return < -0.01.
        return -0.06 if d == 20 else 0.001

    market = _build_synthetic_market(
        start_ms=train_start,
        end_ms=end_ms,
        warmup_days=30,
        day_vol_fn=vol_fn,
        day_drift_fn=drift_fn,
        include_settlements=False,
    )
    # Inject an off-grid settlement at S + DAY + 31ms (between day-1 midnight and +5m open).
    offgrid_t = S + DAY + 31
    offgrid_s = Settlement(offgrid_t, D("0.0004"), "OFFGRID_31MS")
    market = replace(market, settlements=(offgrid_s,), funding_times=(offgrid_t,))

    bl1 = run_track_b(market, PolicyB.BL)
    bl2 = run_track_b(market, PolicyB.BL)

    assert bl1 == bl2  # bit-for-bit deterministic
    assert bl1.status == "OK"
    assert len(bl1.folds) == 2
    assert bl1.folds[0].fit_ms == S and bl1.folds[1].fit_ms == q2_start
    assert bl1.folds[0].status == FitStatus.OK and bl1.folds[1].status == FitStatus.OK
    # Expanding history: Q2 has strictly more mature labels than Q1, and purges 2023-03-31 (q2_start - DAY).
    pre_q2 = [lbl for lbl in bl1.labels if lbl.decision_ms < q2_start]
    assert bl1.folds[1].n_raw == len(pre_q2)
    assert (
        bl1.folds[1].n_mature == len(pre_q2) - 1
    )  # 2023-03-31 purged because horizon = q2_start + 5m
    assert bl1.folds[1].n_mature > bl1.folds[0].n_mature

    # Verify high-vol and high-loss-day QLIKE diagnostics were populated.
    assert bl1.qlike is not None
    assert bl1.qlike.high_vol_days > 0
    assert bl1.qlike.high_loss_days > 0
    assert bl1.qlike.high_loss_qlike_l is not None and bl1.qlike.high_loss_qlike_d is not None
    assert bl1.qlike.high_loss_mean_w_l is not None

    # Verify off-grid settlement was charged accurately and WP1 conservation holds.
    assert bl1.attribution.total_funding_pnl < ZERO
    assert bl1.attribution.net_pnl == (
        bl1.attribution.gross_price_pnl
        - bl1.attribution.total_fee_cost
        - bl1.attribution.total_slip_cost
        + bl1.attribution.total_funding_pnl
    )
    # Q1 -> Q2 refit boundary never liquidates an open position, even if Q2 start inputs are missing!
    q2_decision = next(d for d in bl1.decisions if d.decision_ms == q2_start)
    assert q2_decision.marked_weight > ZERO
    m_missing_q2 = replace(
        market, bars=tuple(b for b in market.bars if b.open_ms != q2_start - STEP)
    )
    bl_missing_q2 = run_track_b(m_missing_q2, PolicyB.BL)
    q2_missing_dec = next(d for d in bl_missing_q2.decisions if d.decision_ms == q2_start)
    assert q2_missing_dec.no_new_risk is True
    assert q2_missing_dec.reason == "MISSING_RISK_INPUT"
    assert q2_missing_dec.fill is None  # no refit liquidation or policy switch!
    assert q2_missing_dec.marked_weight > ZERO
    assert bl_missing_q2.status == "OK"


def test_missing_mark_while_holding_produces_hold_with_open_risk_flag():
    end_ms = S + 4 * DAY
    market = _build_synthetic_market(
        start_ms=S, end_ms=end_ms, day_vol_fn=lambda d: 0.02, include_settlements=False
    )
    # Drop midnight mark on day 2 while BD holds an open position.
    broken_marks = tuple(m for m in market.marks if m.time_ms != S + 2 * DAY)
    res = run_track_b(replace(market, marks=broken_marks), PolicyB.BD)
    assert res.status == "HOLD"
    assert len(res.holds) == 1
    assert not all(res.daily.valid_date)
    # Unresolved held days MUST retain open_risk_on_day=True so WP3-C detects the open-risk gap!
    assert any(
        (not ok) and active for ok, active in zip(res.daily.valid_date, res.daily.open_risk_on_day)
    )


def test_r2_p1_02_scaled_parent_strict_causal_support_warmup_and_cap_override():
    # 1. Warm-up (< 28) with missing candidate target (BL with no 2022 training -> UNSUPPORTED)
    # MUST return NO NEW RISK and zero warm-up exposure (never scale=1.0 positive exposure).
    m_short = _build_synthetic_market(
        start_ms=S, end_ms=S + 10 * DAY, day_vol_fn=lambda d: 0.02, include_settlements=False
    )
    bl_unfit = run_track_b(m_short, PolicyB.BL)
    bd_short = run_track_b(m_short, PolicyB.BD)
    assert all(d.target_weight is None for d in bl_unfit.decisions)
    scaled_unfit = run_scaled_parent(m_short, candidate=bl_unfit, parent=bd_short)
    assert all(d.target_weight is None and d.no_new_risk is True for d in scaled_unfit.decisions)
    assert all(d.reason == "MISSING_SCALED_PARENT_INPUT" for d in scaled_unfit.decisions)
    assert scaled_unfit.fills == ()
    assert scaled_unfit.attribution.mean_abs_exposure == 0.0
    # Verify comparator provenance fields populated on TrackBRunResult (P1-03).
    assert scaled_unfit.candidate_policy == PolicyB.BL
    assert scaled_unfit.candidate_config_hash == bl_unfit.config_hash
    assert scaled_unfit.parent_policy == PolicyB.BD
    assert scaled_unfit.parent_config_hash == bd_short.config_hash

    # Also test BT missing 4h trend during warm-up -> zero warm-up exposure for scaled BD.
    bt_no_4h = run_track_b(replace(m_short, bars_4h=()), PolicyB.BT)
    assert all(d.target_weight is None for d in bt_no_4h.decisions)
    scaled_bt_missing = run_scaled_parent(m_short, candidate=bt_no_4h, parent=bd_short)
    assert scaled_bt_missing.fills == ()
    assert all(d.no_new_risk is True for d in scaled_bt_missing.decisions)

    # 2. Post-warm-up (>= 28): 1/28 and 27/28 valid preceding pairs BOTH fail closed -> NO NEW RISK!
    m_long = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 32 * DAY,
        day_vol_fn=lambda d: 0.02,
        include_settlements=False,
    )
    bd_long = run_track_b(m_long, PolicyB.BD)
    bt_long = run_track_b(m_long, PolicyB.BT)

    # Case 2a: 1/28 valid preceding pairs (only day 27 valid before day 28; days 0..26 None).
    cand_1_of_28 = replace(
        bt_long,
        decisions=tuple(
            replace(d, target_weight=None) if idx < 27 else d
            for idx, d in enumerate(bt_long.decisions)
        ),
    )
    s_1_of_28 = run_scaled_parent(m_long, candidate=cand_1_of_28, parent=bd_long)
    assert s_1_of_28.decisions[28].target_weight is None
    assert s_1_of_28.decisions[28].no_new_risk is True
    assert s_1_of_28.decisions[28].reason == "MISSING_SCALED_PARENT_INPUT"

    # Case 2b: 27/28 valid preceding pairs (only day 5 missing in [0..27]).
    cand_27_of_28 = replace(
        bt_long,
        decisions=tuple(
            replace(d, target_weight=None) if idx == 5 else d
            for idx, d in enumerate(bt_long.decisions)
        ),
    )
    s_27_of_28 = run_scaled_parent(m_long, candidate=cand_27_of_28, parent=bd_long)
    # Day 5 (warm-up) has c_t=None -> NO NEW RISK.
    assert s_27_of_28.decisions[5].target_weight is None
    assert s_27_of_28.decisions[5].no_new_risk is True
    # Day 28 has 27/28 valid preceding pairs (missing day 5) -> NO NEW RISK!
    assert s_27_of_28.decisions[28].target_weight is None
    assert s_27_of_28.decisions[28].no_new_risk is True
    assert s_27_of_28.decisions[28].reason == "MISSING_SCALED_PARENT_INPUT"

    # Case 2c: Zero parent sum over all 28 preceding days with positive p_t > 0 fails closed!
    par_zero_then_pos = replace(
        bd_long,
        decisions=tuple(
            replace(d, target_weight=0.0) if idx < 28 else replace(d, target_weight=0.5)
            for idx, d in enumerate(bd_long.decisions)
        ),
    )
    s_zero_den = run_scaled_parent(m_long, candidate=bt_long, parent=par_zero_then_pos)
    assert s_zero_den.decisions[28].target_weight is None
    assert s_zero_den.decisions[28].no_new_risk is True
    assert s_zero_den.decisions[28].reason == "MISSING_SCALED_PARENT_INPUT"

    # Case 2d: Cap reduction (> 1x NAV) IS preserved on an incomplete-history NO NEW RISK day!
    m_cap = _build_synthetic_market(
        start_ms=S,
        end_ms=S + 30 * DAY,
        day_vol_fn=lambda d: 0.005,  # target = 1.0
        settlement_rate="0.004",  # steady funding debit pushes marked_weight > 1x
    )
    bd_cap = run_track_b(m_cap, PolicyB.BD)
    cand_cap_27 = replace(
        bd_cap,
        decisions=tuple(
            replace(d, target_weight=None) if idx == 10 else d
            for idx, d in enumerate(bd_cap.decisions)
        ),
    )
    s_cap = run_scaled_parent(m_cap, candidate=cand_cap_27, parent=bd_cap)
    # On days 28-29, preceding window contains day 10 (None) -> no_new_risk=True, yet cap breach reduces!
    assert any(
        d.no_new_risk is True and d.marked_weight > D(1) and d.reason == "CAP_REDUCED"
        for d in s_cap.decisions[28:]
    )


def test_r2_c02_validate_bl_base_rejects_mismatched_config_hash():
    train_start = S - 20 * DAY
    end_ms = S + 5 * DAY
    market = _build_synthetic_market(
        start_ms=train_start,
        end_ms=end_ms,
        warmup_days=30,
        day_vol_fn=lambda d: 0.015 + 0.01 * ((d % 5) / 4.0),
        include_settlements=False,
    )
    bl_s1 = run_track_b(market, PolicyB.BL, scenario=ScenarioB.S1)
    # Matching market succeeds and records base_config_hash.
    bl_s2 = run_track_b(market, PolicyB.BL, scenario=ScenarioB.S2, base=bl_s1)
    assert bl_s2.base_config_hash == bl_s1.config_hash

    # Different initial_cash on same scoring dates -> config_hash mismatch -> ResearchError.
    with pytest.raises(ResearchError, match="Matching S1 BL run required"):
        run_track_b(
            replace(market, initial_cash=D("20000")),
            PolicyB.BL,
            scenario=ScenarioB.S2,
            base=bl_s1,
        )

    # Different start_ms (training prefix) on same scoring dates -> config_hash mismatch -> ResearchError.
    with pytest.raises(ResearchError, match="Matching S1 BL run required"):
        run_track_b(
            replace(market, start_ms=train_start + DAY),
            PolicyB.BL,
            scenario=ScenarioB.S2,
            base=bl_s1,
        )

    # Different price_grid_tick -> config_hash mismatch -> ResearchError.
    with pytest.raises(ResearchError, match="Matching S1 BL run required"):
        run_track_b(
            replace(market, price_grid_tick=D("0.10")),
            PolicyB.BL,
            scenario=ScenarioB.S2,
            base=bl_s1,
        )
