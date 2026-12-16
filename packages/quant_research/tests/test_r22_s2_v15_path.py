"""Unit and parity tests for PKG-R22-V15-PATH (Q1 exit-free path diagnostics)."""

from __future__ import annotations

from decimal import Decimal

import numpy as np
import pytest
from quant_research._common import D, ResearchError
from quant_research.r22 import lifecycle as life
from quant_research.r22.replay_adapter import ADVERSE_PROXY_COST, BASE_PROXY_COST
from quant_research.r22.s2_h6_data import BAR as MS_5M
from quant_research.r22.s2_h6_data import CLOCK as MS_4H
from quant_research.r22.s2_h6_data import HOUR as MS_1H
from quant_research.r22.s2_h6_data import ROOT as H6_EVIDENCE_DIR
from quant_research.r22.s2_h6_data import january
from quant_research.r22.s2_h6_stats import interval as h6_interval
from quant_research.r22.s2_mech_contracts import (
    DEFAULT_EVIDENCE_DIR as MECH_EVIDENCE_DIR,
)
from quant_research.r22.s2_mech_contracts import (
    MECH_BASE_TERMS,
    MS_DAY,
    MechClockRow,
    utc_year,
)
from quant_research.r22.s2_mech_eval import block_mean_se as mech_block_mean_se
from quant_research.r22.s2_v15_path_contracts import (
    BLOCK_MS_PRIMARY,
    BLOCK_MS_WIDE,
    CLOCKS_PER_DAY,
    PATH_HORIZONS_HOURS,
    STREAM_SPEC_BY_ID,
    V15_STOP_ATR_MULT,
    V15_WIDE_STOP_ATR_MULT,
    PathStreamSpec,
    align_asset_inputs,
    build_oos_stream_signals,
    compute_q40_fold_thresholds,
    load_asset_inputs_readonly,
)
from quant_research.r22.s2_v15_path_engine import (
    cluster_mean_se,
    compute_giveback_ratio,
    evaluate_stream_q1,
    evaluate_two_atr_sensitivity,
    net_trade_r,
    precompute_asset_path_table,
    size_v15_order,
)
from quant_research.r22.s2_v15_path_run import (
    build_exploration_log_entries,
    render_summary_markdown,
    run_asset_path_diagnostics,
)


def _make_synthetic_tape_and_rows(
    *,
    asset: str = "ETHUSDT",
    start_year: int = 2023,
    n_days: int = 50,
    base_price: float = 2000.0,
    atr_val: float = 40.0,
    include_2022_seed: bool = False,
) -> tuple[dict[str, np.ndarray], list[MechClockRow], np.ndarray]:
    """Build deterministic contiguous 5m tape covering full UTC days plus 52h resolution tail."""
    oos_start = january(start_year)
    tape_start = january(2022) - MS_4H if include_2022_seed else oos_start - MS_4H
    oos_clocks = np.arange(oos_start, oos_start + n_days * MS_DAY, MS_4H, dtype=np.int64)
    tape_end = int(oos_clocks[-1]) + 60 * MS_1H  # well beyond 48H + outage
    times = np.arange(tape_start, tape_end, MS_5M, dtype=np.int64)
    n_bars = len(times)

    tape: dict[str, np.ndarray] = {
        "time": times,
        "open": np.full(n_bars, base_price, dtype=np.float64),
        "high": np.full(n_bars, base_price, dtype=np.float64),
        "low": np.full(n_bars, base_price, dtype=np.float64),
        "close": np.full(n_bars, base_price, dtype=np.float64),
        "volume": np.full(n_bars, 10_000.0, dtype=np.float64),
        "m_open": np.full(n_bars, base_price, dtype=np.float64),
        "m_high": np.full(n_bars, base_price, dtype=np.float64),
        "m_low": np.full(n_bars, base_price, dtype=np.float64),
        "m_close": np.full(n_bars, base_price, dtype=np.float64),
        "ft": np.array([], dtype=np.int64),
        "f_funding_rate": np.array([], dtype=np.float64),
        "f_interval_hours": np.array([], dtype=np.float64),
    }

    if include_2022_seed:
        seed_clocks = np.arange(january(2022), oos_start, MS_4H, dtype=np.int64)
        all_clocks = np.concatenate([seed_clocks, oos_clocks])
    else:
        all_clocks = oos_clocks

    rows: list[MechClockRow] = []
    for t_ms in all_clocks:
        t_int = int(t_ms)
        rows.append(
            MechClockRow(
                asset=asset,
                decision_ms=t_int,
                year=utc_year(t_int),
                perp_close=D(str(base_price)),
                atr_4h=D(str(atr_val)),
                feature_available_ms=t_int,
                features={},
                missing_flags={},
            )
        )
    return tape, rows, oos_clocks


def _direct_lifecycle_replay_r(
    *,
    asset: str,
    tape: dict[str, np.ndarray],
    decision_idx: int,
    side: int,
    qty: Decimal,
    stop_px: Decimal,
    horizon_hours: int,
    cost_spec,
    stop_enabled: bool,
) -> float:
    """Independent ground-truth lifecycle.replay oracle on a synthetic 5m slice."""
    terms = MECH_BASE_TERMS[asset]
    execution = cost_spec.to_lifecycle_execution()
    e = decision_idx + 1
    x = e + horizon_hours * 12
    origin = int(tape["time"][decision_idx])
    t_in = int(tape["time"][e])
    t_out = int(tape["time"][x])

    j_lo = int(np.searchsorted(tape["ft"], t_in, side="right"))
    j_hi = int(np.searchsorted(tape["ft"], t_out, side="right"))
    due = {int(tape["ft"][j]): j for j in range(j_lo, j_hi)}
    t0 = int(tape["time"][0])

    def rec(t: int, key: str, obs: life.Observation, *, terminal: bool = False) -> life.Record:
        return life.Record(
            instrument=asset,
            source=f"{key}-{t}",
            time_ms=t,
            available_ms=t,
            value=obs,
            provenance="test-oracle",
            terminal=terminal,
            allow_decision=(key == "decision"),
            quality="SYNTHETIC",
        )

    def stream():
        yield rec(origin, "decision", life.Observation(D(str(float(tape["m_close"][decision_idx - 1])))))
        yield rec(
            t_in,
            "entry",
            life.Observation(
                D(str(float(tape["m_open"][e]))),
                trade=D(str(float(tape["open"][e]))),
                capacity=qty,
            ),
        )
        for k in range(e, x):
            start = int(tape["time"][k])
            for ft_ms, j in due.items():
                if start < ft_ms < start + MS_5M:
                    fk = (ft_ms - t0) // MS_5M
                    yield rec(
                        ft_ms,
                        "funding",
                        life.Observation(
                            D(str(float(tape["m_close"][fk - 1]))),
                            rate=D(str(float(tape["f_funding_rate"][j]))),
                            capacity=qty if stop_enabled else Decimal("0"),
                            sequence="UNKNOWN" if stop_enabled else None,
                            allow_discretionary=False,
                            protective_low=D(str(float(tape["low"][k]))) if stop_enabled else None,
                            protective_high=D(str(float(tape["high"][k]))) if stop_enabled else None,
                        ),
                    )
            if stop_enabled:
                for field in ("low", "high"):
                    yield rec(
                        start + MS_5M,
                        field,
                        life.Observation(
                            D(str(float(tape["m_" + field][k]))),
                            capacity=qty,
                            protective_low=D(str(float(tape["low"][k]))) if field == "low" else None,
                            protective_high=D(str(float(tape["high"][k]))) if field == "high" else None,
                            allow_discretionary=False,
                        ),
                    )
            if start + MS_5M in due:
                j = due[start + MS_5M]
                fk = (start + MS_5M - t0) // MS_5M
                yield rec(
                    start + MS_5M,
                    "funding-on-grid",
                    life.Observation(
                        D(str(float(tape["m_close"][fk - 1]))),
                        rate=D(str(float(tape["f_funding_rate"][j]))),
                        allow_discretionary=False,
                    ),
                )
        yield rec(
            t_out,
            "exit",
            life.Observation(
                D(str(float(tape["m_open"][x]))),
                trade=D(str(float(tape["open"][x]))),
                capacity=qty,
            ),
            terminal=True,
        )

    eff_stop = stop_px if stop_enabled else (D("0.01") if side == 1 else D("999999.00"))
    order = life.Intent("entry", side * qty, eff_stop)
    steps = life.replay(
        stream(),
        lambda row, state: (order,) if row.allow_decision else (),
        cash=D("10000"),
        terms=terms,
        execution=execution,
        funding_times=due,
        scenario="PROTECTIVE_FIRST",
    )
    final_cash = steps[-1].state.cash
    return float((final_cash - D("10000")) / D("100"))


def test_unstopped_dfa_times_stop_and_giveback_synthetic():
    """Verify exact D/F/A/t_MFE/t_MAE/t_stop/giveback continuation beyond stop for long & short."""
    tape, rows, oos_clocks = _make_synthetic_tape_and_rows(
        asset="ETHUSDT", n_days=4, base_price=2000.0, atr_val=40.0
    )
    # Decision clock 0 -> tape index i = 48, entry bar e = 49 (t_in = oos_clocks[0] + 5m)
    i = int(np.searchsorted(tape["time"], oos_clocks[0]))
    e = i + 1
    # 1.5x ATR = 60 -> Long stop = 1940, Short stop = 2060.
    # For LONG:
    #   Bar e + 2 (0.25h): dips to low=1930 (crosses long stop 1940 with 10 USDT overshoot!)
    #   Bar e + 5 (0.50h): surges to high=2120 (MFE = +120 USDT/coin)
    #   Exit 1H (bar e + 12): open=2060 (D = +60 USDT/coin, continuing strictly past stop!)
    #   Exit 12H (bar e + 144): open=2090 (D = +90 USDT/coin)
    tape["low"][e + 2] = 1930.0
    tape["m_low"][e + 2] = 1930.0
    tape["high"][e + 5] = 2120.0
    tape["m_high"][e + 5] = 2120.0
    tape["open"][e + 12] = 2060.0
    tape["open"][e + 144] = 2090.0

    inputs = align_asset_inputs(
        "ETHUSDT",
        tape=tape,
        mech_rows_all=rows,
        mech_meta={"contract_version": "test"},
        h6_times=oos_clocks,
    )
    table = precompute_asset_path_table(inputs, stop_atr_mult=V15_STOP_ATR_MULT)

    # Verify sizing for LONG (side_idx = 0)
    sizing_l = size_v15_order(
        asset="ETHUSDT",
        decision_ms=int(oos_clocks[0]),
        side=1,
        perp_close=D("2000"),
        mark_close=D("2000"),
        atr_4h=D("40"),
        prior_bar_volume=10_000.0,
        entry_bar_volume=10_000.0,
    )
    assert sizing_l.feasible and sizing_l.status == "FILLED"
    assert sizing_l.stop_px == D("1940.00")
    sc_l = sizing_l.scale_r
    assert table.scale_r[0, 0] == pytest.approx(sc_l, rel=1e-12)

    h1 = PATH_HORIZONS_HOURS.index(1)
    h12 = PATH_HORIZONS_HOURS.index(12)
    # Long 1H unstopped path continues past stop at bar e+2!
    assert table.drift_d[0, 0, h1] == pytest.approx(sc_l * 60.0, rel=1e-12)
    assert table.mfe_f[0, 0, h1] == pytest.approx(sc_l * 120.0, rel=1e-12)
    assert table.mae_a[0, 0, h1] == pytest.approx(sc_l * 70.0, rel=1e-12)
    assert table.t_mfe_h[0, 0, h1] == pytest.approx(6 / 12.0, rel=1e-12)
    assert table.t_mae_h[0, 0, h1] == pytest.approx(3 / 12.0, rel=1e-12)
    assert bool(table.stopped[0, 0, h1]) is True
    assert table.t_stop_h[0, 0, h1] == pytest.approx(3 / 12.0, rel=1e-12)

    # Giveback = sum(F - D) / sum(F) = (120 - 60) / 120 = 0.50
    gb = compute_giveback_ratio(
        np.array([table.mfe_f[0, 0, h1]]),
        np.array([table.drift_d[0, 0, h1]]),
    )
    assert gb == pytest.approx(0.50, rel=1e-12)

    # Zero-denominator giveback handling -> None
    assert compute_giveback_ratio(np.array([0.0, 0.0]), np.array([-0.5, 0.0])) is None
    assert compute_giveback_ratio(np.array([]), np.array([])) is None

    # Short (side_idx = 1) on same bars:
    #   Short stop = 2060 -> crossed at bar e + 5 (high=2120, overshoot 60!)
    #   Short MFE = 2000 - 1930 = 70 at bar e + 2 (0.25h)
    #   Short MAE = 2120 - 2000 = 120 at bar e + 5 (0.50h)
    #   Short 1H drift = -(2060 - 2000) = -60
    sc_s = table.scale_r[0, 1]
    assert table.drift_d[0, 1, h1] == pytest.approx(-sc_s * 60.0, rel=1e-12)
    assert table.mfe_f[0, 1, h1] == pytest.approx(sc_s * 70.0, rel=1e-12)
    assert table.mae_a[0, 1, h1] == pytest.approx(sc_s * 120.0, rel=1e-12)
    assert table.t_mfe_h[0, 1, h1] == pytest.approx(3 / 12.0, rel=1e-12)
    assert table.t_mae_h[0, 1, h1] == pytest.approx(6 / 12.0, rel=1e-12)
    assert bool(table.stopped[0, 1, h1]) is True
    assert table.t_stop_h[0, 1, h1] == pytest.approx(6 / 12.0, rel=1e-12)

    # Stopped baseline S(12) for long marked at adverse bar extreme 1930 (vs N(12) at 2090)
    expected_s12_long = net_trade_r(1, sc_l, 2000.0, 1930.0, 0.0, ADVERSE_PROXY_COST)
    expected_n12_long = net_trade_r(1, sc_l, 2000.0, 2090.0, 0.0, ADVERSE_PROXY_COST)
    assert table.stopped_adv[0, 0, 0] == pytest.approx(expected_s12_long, rel=1e-12)
    assert table.net_adv[0, 0, h12] == pytest.approx(expected_n12_long, rel=1e-12)
    # Stop damage = N(12) - S(12) > 0 because long recovered from 1930 to 2090!
    assert (table.net_adv[0, 0, h12] - table.stopped_adv[0, 0, 0]) > 2.0


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("cost_spec", [BASE_PROXY_COST, ADVERSE_PROXY_COST])
@pytest.mark.parametrize("stop_mode", ["unstopped", "stop_before_offgrid_funding", "stop_after_ongrid_funding"])
def test_funding_sign_friction_and_lifecycle_replay_parity(side, cost_spec, stop_mode):
    """Verify exact N(12) and S(12) parity against independent lifecycle.replay oracle."""
    tape, rows, oos_clocks = _make_synthetic_tape_and_rows(
        asset="ETHUSDT", n_days=4, base_price=2000.0, atr_val=40.0
    )
    i = int(np.searchsorted(tape["time"], oos_clocks[0]))
    e = i + 1
    # Place TWO funding events inside (entry, 12H]:
    # 1) On-grid at bar e + 24 open (exact +2H), positive rate +0.0010 (long pays, short receives)
    # 2) Off-grid at bar e + 48 open + 17ms (+4H + 17ms), negative rate -0.0005 (long receives, short pays)
    t_f1 = int(tape["time"][e + 24])
    t_f2 = int(tape["time"][e + 48]) + 17
    tape["ft"] = np.array([t_f1, t_f2], dtype=np.int64)
    tape["f_funding_rate"] = np.array([0.0010, -0.0005], dtype=np.float64)
    tape["f_interval_hours"] = np.array([8.0, 8.0], dtype=np.float64)

    # Distinct mark prices at settlement bars and terminal exit price
    tape["m_close"][e + 23] = 2020.0
    tape["m_close"][e + 47] = 1980.0
    tape["open"][e + 144] = 2050.0  # 12H exit open

    if stop_mode == "stop_before_offgrid_funding":
        # Trigger stop on bar e + 48 (same bar as off-grid funding t_f2 -> PROTECTIVE_FIRST skips t_f2!)
        if side == 1:
            tape["low"][e + 48] = 1925.0
            tape["m_low"][e + 48] = 1925.0
        else:
            tape["high"][e + 48] = 2075.0
            tape["m_high"][e + 48] = 2075.0
    elif stop_mode == "stop_after_ongrid_funding":
        # Trigger stop on bar e + 24 (on-grid funding t_f1 is at bar e+24 open = end of bar e+23 -> INCLUDED!)
        if side == 1:
            tape["low"][e + 24] = 1935.0
            tape["m_low"][e + 24] = 1935.0
        else:
            tape["high"][e + 24] = 2065.0
            tape["m_high"][e + 24] = 2065.0

    inputs = align_asset_inputs(
        "ETHUSDT",
        tape=tape,
        mech_rows_all=rows,
        mech_meta={"contract_version": "test"},
        h6_times=oos_clocks,
    )
    table = precompute_asset_path_table(inputs, stop_atr_mult=V15_STOP_ATR_MULT)
    s_idx = 0 if side == 1 else 1
    h12 = PATH_HORIZONS_HOURS.index(12)

    sizing = size_v15_order(
        asset="ETHUSDT",
        decision_ms=int(oos_clocks[0]),
        side=side,
        perp_close=D("2000"),
        mark_close=D("2000"),
        atr_4h=D("40"),
        prior_bar_volume=10_000.0,
        entry_bar_volume=10_000.0,
    )
    assert sizing.stop_px is not None

    # Check exact funding sign on unstopped 12H path:
    # f1 = -(side * scale) * 2020 * 0.0010; f2 = -(side * scale) * 1980 * (-0.0005)
    expected_fund_12 = -side * sizing.scale_r * (2020.0 * 0.0010 + 1980.0 * (-0.0005))
    assert table.funding_r[0, s_idx, h12] == pytest.approx(expected_fund_12, abs=1e-12)
    # Net funding is negative for long (2.02 - 0.99 = +1.03 paid), positive for short!
    assert (table.funding_r[0, s_idx, h12] < 0.0) if side == 1 else (table.funding_r[0, s_idx, h12] > 0.0)

    # Oracle parity for unstopped N(12)
    oracle_unstopped = _direct_lifecycle_replay_r(
        asset="ETHUSDT",
        tape=tape,
        decision_idx=i,
        side=side,
        qty=sizing.filled_qty,
        stop_px=sizing.stop_px,
        horizon_hours=12,
        cost_spec=cost_spec,
        stop_enabled=False,
    )
    val_unstopped = (
        table.net_adv[0, s_idx, h12]
        if cost_spec is ADVERSE_PROXY_COST
        else table.net_base[0, s_idx, h12]
    )
    assert val_unstopped == pytest.approx(oracle_unstopped, abs=1e-11)

    # Oracle parity for stopped baseline proxy S(12)
    oracle_stopped = _direct_lifecycle_replay_r(
        asset="ETHUSDT",
        tape=tape,
        decision_idx=i,
        side=side,
        qty=sizing.filled_qty,
        stop_px=sizing.stop_px,
        horizon_hours=12,
        cost_spec=cost_spec,
        stop_enabled=True,
    )
    val_stopped = (
        table.stopped_adv[0, s_idx, 0]
        if cost_spec is ADVERSE_PROXY_COST
        else table.stopped_base[0, s_idx, 0]
    )
    assert val_stopped == pytest.approx(oracle_stopped, abs=1e-11)

    if stop_mode == "unstopped":
        assert val_stopped == pytest.approx(val_unstopped, abs=1e-12)


def test_zero_volume_stop_skip_and_outage_exit_deferral():
    """Zero-volume bars must not trigger stops and must defer exit to next tradable bar."""
    tape, rows, oos_clocks = _make_synthetic_tape_and_rows(
        asset="ETHUSDT", n_days=4, base_price=2000.0, atr_val=40.0
    )
    i = int(np.searchsorted(tape["time"], oos_clocks[0]))
    e = i + 1
    # Zero-volume dip below long stop should NOT trigger stop
    tape["low"][e + 4] = 1900.0
    tape["volume"][e + 4] = 0.0
    # Halt at nominal 1H exit bar e+12..e+13, resuming at e+14 with open=2040
    tape["volume"][e + 12 : e + 14] = 0.0
    tape["open"][e + 12 : e + 14] = 2000.0
    tape["open"][e + 14] = 2040.0

    inputs = align_asset_inputs(
        "ETHUSDT",
        tape=tape,
        mech_rows_all=rows,
        mech_meta={"contract_version": "test"},
        h6_times=oos_clocks,
    )
    table = precompute_asset_path_table(inputs)
    h1 = PATH_HORIZONS_HOURS.index(1)
    assert bool(table.stopped[0, 0, h1]) is False
    assert table.drift_d[0, 0, h1] == pytest.approx(table.scale_r[0, 0] * 40.0, rel=1e-12)

    # Zero-volume entry bar -> genuine nonfill with 0 R
    tape["volume"][e] = 0.0
    table_nf = precompute_asset_path_table(inputs)
    assert bool(table_nf.nonfill[0, 0]) is True
    assert bool(table_nf.filled[0, 0]) is False
    assert table_nf.drift_d[0, 0, h1] == 0.0
    assert table_nf.net_adv[0, 0, h1] == 0.0


def test_cluster_se_7d_14d_formula_and_parity():
    """Verify exact 7d/14d UTC-week cluster SE formula and parity with Round-1 H6 & MECH helpers."""
    rng = np.random.default_rng(42)
    n = 300
    times = january(2023) + np.arange(n, dtype=np.int64) * MS_4H
    vals = rng.normal(loc=0.15, scale=1.2, size=n)

    res7 = cluster_mean_se(times, vals, block_ms=BLOCK_MS_PRIMARY)
    res14 = cluster_mean_se(times, vals, block_ms=BLOCK_MS_WIDE)

    # Direct parity with s2_mech_eval.block_mean_se
    mech7 = mech_block_mean_se(list(zip(times.tolist(), vals.tolist(), strict=True)), block_ms=BLOCK_MS_PRIMARY)
    mech14 = mech_block_mean_se(list(zip(times.tolist(), vals.tolist(), strict=True)), block_ms=BLOCK_MS_WIDE)
    assert res7["mean"] == pytest.approx(mech7["mean"], abs=1e-14)
    assert res7["se"] == pytest.approx(mech7["block_se"], abs=1e-14)
    assert res7["blocks"] == mech7["blocks"]
    assert res7["L"] == pytest.approx(res7["mean"] - res7["se"], abs=1e-14)
    assert res7["U"] == pytest.approx(res7["mean"] + res7["se"], abs=1e-14)
    assert res14["se"] == pytest.approx(mech14["block_se"], abs=1e-14)
    assert res14["blocks"] == mech14["blocks"]

    # Direct parity with s2_h6_stats.interval (ci95 half-width / 1.96 == se)
    h6_res = h6_interval(times, vals)
    h6_se = (h6_res["ci95"][1] - h6_res["mean"]) / 1.96
    assert res7["se"] == pytest.approx(h6_se, abs=1e-13)

    # Single block (G == 1) -> se, L, U, t_stat must be None
    one_wk = cluster_mean_se(times[:6], vals[:6], block_ms=BLOCK_MS_PRIMARY)
    assert one_wk["blocks"] == 1
    assert one_wk["se"] is None and one_wk["L"] is None and one_wk["U"] is None


def test_19_shift_wrap_destination_resizing_attribution_identity_and_mark_gap():
    """Verify 19-shift circular fold wrap, destination ATR resizing, exact attribution identity, and mark-gap exclusion."""
    # Two folds: 50 days in 2023 (300 clocks) and 50 days in 2024 (300 clocks) -> 600 clocks
    # Both folds have 50 > 40 full UTC days so all 19 shifts (4..40 days) stay strictly inside each fold!
    start_2023 = january(2024) - 50 * MS_DAY
    end_2024 = january(2024) + 50 * MS_DAY
    clocks = np.arange(start_2023, end_2024, MS_4H, dtype=np.int64)
    tape_start = start_2023 - MS_4H
    tape_end = int(clocks[-1]) + 60 * MS_1H
    times = np.arange(tape_start, tape_end, MS_5M, dtype=np.int64)
    n_bars = len(times)
    tape = {
        "time": times,
        "open": np.full(n_bars, 50.0, dtype=np.float64),
        "high": np.full(n_bars, 50.0, dtype=np.float64),
        "low": np.full(n_bars, 50.0, dtype=np.float64),
        "close": np.full(n_bars, 50.0, dtype=np.float64),
        "volume": np.full(n_bars, 50_000.0, dtype=np.float64),
        "m_open": np.full(n_bars, 50.0, dtype=np.float64),
        "m_high": np.full(n_bars, 50.0, dtype=np.float64),
        "m_low": np.full(n_bars, 50.0, dtype=np.float64),
        "m_close": np.full(n_bars, 50.0, dtype=np.float64),
        "ft": np.array([], dtype=np.int64),
        "f_funding_rate": np.array([], dtype=np.float64),
        "f_interval_hours": np.array([], dtype=np.float64),
    }

    # Give DIFFERENT ATR in 2023 (atr=1.0) vs 2024 (atr=2.0 -> half qty!) AND varying price moves
    rows: list[MechClockRow] = []
    for k_clk, t_ms in enumerate(clocks):
        t_int = int(t_ms)
        yr = utc_year(t_int)
        # Destination clocks in 2023 get ATR=1.0 on even days and ATR=2.0 on odd days -> distinct destination sizing!
        day_num = k_clk // CLOCKS_PER_DAY
        atr = D("1.0") if (yr == 2023 and day_num % 2 == 0) else D("2.0")
        rows.append(
            MechClockRow(
                asset="SOLUSDT",
                decision_ms=t_int,
                year=yr,
                perp_close=D("50.0"),
                atr_4h=atr,
                feature_available_ms=t_int,
                features={},
                missing_flags={},
            )
        )
        # Inject deterministic 12H move at every clock (isolated to its own 12H exit open by placing tiny offsets?
        # Simpler: set distinct open on bar e + 12*12 for active clocks only vs destination clocks).

    # Create a clean active signal in 2023 at local indices 0, 6, 12, 18, 24, 30 (00:00 UTC) and in 2024 at 300, 306, ...
    sig = np.zeros(len(clocks), dtype=np.int8)
    active_2023 = [0, 6, 12, 18, 24, 30, 36, 42, 48, 54]
    active_2024 = [300, 306, 312, 318, 324, 330, 336, 342, 348, 354]
    for idx in active_2023 + active_2024:
        sig[idx] = 1

    # Give every active clock a clear +3.0 USDT favorable spike at 12H and pullback at 24H, plus dip below stop
    # on half of them so both early_decay and stop_damage are non-zero!
    for idx_pos, clk_i in enumerate(active_2023 + active_2024):
        bi = int(np.searchsorted(times, clocks[clk_i]))
        e = bi + 1
        tape["high"][e + 60] = 54.0
        tape["open"][e + 12 * 12] = 53.0
        tape["open"][e + 24 * 12] = 51.5
        if idx_pos % 2 == 0:
            tape["low"][e + 10] = 46.5  # triggers stop on both atr=1 (48.5) and atr=2 (47.0)

    # Inject ONE mark-gap bar overlapping clock 300 (first clock of 2024) to test complete paired support exclusion!
    bi_gap = int(np.searchsorted(times, clocks[300]))
    tape["m_close"][bi_gap + 5] = np.nan

    inputs = align_asset_inputs(
        "SOLUSDT",
        tape=tape,
        mech_rows_all=rows,
        mech_meta={"contract_version": "test"},
        h6_times=clocks,
    )
    table = precompute_asset_path_table(inputs)
    # Verify clock 300 is flagged invalid (mark gap), while 2023 clocks are unaffected by 2024's mark gap!
    assert bool(table.valid[300]) is False
    assert bool(table.mark_gap_overlap[300]) is True

    spec = PathStreamSpec("TEST_STREAM", "M1", "PRIMARY", "Synthetic test stream")
    res = evaluate_stream_q1(table, sig, spec)

    # Check exact funding-phase preservation across all 19 shifts (all signals at 00:00 UTC)
    fp = res["funding_phase_balance"]
    assert fp["settlement_clock_00_08_16_share"] == pytest.approx(1.0)
    assert fp["shifted_settlement_clock_share"] == pytest.approx(1.0)
    assert fp["max_utc_hour_mismatch_vs_shifts"] == 0

    # Check origin mark-gap exclusion counted cleanly
    assert res["support"]["excluded_origin_mark_gap"] >= 1
    assert res["support"]["complete_paired_support"] < res["support"]["intended_active"]

    # Check exact identity early_decay + stop_damage == N(k) - S(H) across all H in {12, 24} and k <= H
    for base_h in (12, 24):
        b_obj = res["stopped_baselines"][f"{base_h}H"]
        for k in PATH_HORIZONS_HOURS:
            if k > base_h:
                continue
            row_k = b_obj["by_k"][f"{k}H"]
            assert row_k["identity_max_abs_err"] < 1e-12
            ed_m = row_k["early_decay"]["mean"]
            sd_m = row_k["stop_damage"]["mean"]
            tot_m = row_k["N_minus_S"]["mean"]
            assert (ed_m + sd_m) == pytest.approx(tot_m, abs=1e-12)

    # Verify destination sizing actually differs when ATR changes (2023 even day scale ≈ 2x odd day scale)
    assert table.scale_r[0, 0] > 1.5 * table.scale_r[6, 0]

    # Verify fold isolation: mutating 2024 prices far from the boundary does NOT alter 2023's 19-shift null!
    # Check directly on a 2023-only signal
    sig_2023_only = np.zeros(len(clocks), dtype=np.int8)
    for idx in active_2023:
        sig_2023_only[idx] = 1
    res_a = evaluate_stream_q1(table, sig_2023_only, spec)

    tape_mut = {k: v.copy() for k, v in tape.items()}
    bi_2024_mid = int(np.searchsorted(times, clocks[350]))
    tape_mut["open"][bi_2024_mid:] = 90.0
    tape_mut["high"][bi_2024_mid:] = 90.0
    tape_mut["low"][bi_2024_mid:] = 90.0
    tape_mut["close"][bi_2024_mid:] = 90.0
    rows_mut = list(rows)
    for k_clk in range(351, len(clocks)):
        rows_mut[k_clk] = MechClockRow(
            asset="SOLUSDT",
            decision_ms=rows[k_clk].decision_ms,
            year=rows[k_clk].year,
            perp_close=D("90.0"),
            atr_4h=rows[k_clk].atr_4h,
            feature_available_ms=rows[k_clk].feature_available_ms,
            features={},
            missing_flags={},
        )
    inputs_mut = align_asset_inputs(
        "SOLUSDT",
        tape=tape_mut,
        mech_rows_all=rows_mut,
        mech_meta={"contract_version": "test"},
        h6_times=clocks,
    )
    table_mut = precompute_asset_path_table(inputs_mut)
    res_b = evaluate_stream_q1(table_mut, sig_2023_only, spec)
    assert res_a["horizons"]["12H"]["Delta_D"]["mean"] == pytest.approx(
        res_b["horizons"]["12H"]["Delta_D"]["mean"], abs=1e-14
    )


def test_training_only_q40_threshold_no_future_leakage():
    """Mutating future OOS fold features must leave earlier folds' Q40 thresholds and signals bit-for-bit identical."""
    # Construct minimal rows spanning 2022 (train seed), 2023, 2024
    def _row(ts_ms: int, bo: float, score: float) -> MechClockRow:
        return MechClockRow(
            asset="ETHUSDT",
            decision_ms=ts_ms,
            year=utc_year(ts_ms),
            perp_close=D("2000"),
            atr_4h=D("40"),
            feature_available_ms=ts_ms,
            features={"m1_breakout_dir_12": bo, "m1_prior_comp_score": score},
            missing_flags={},
        )

    rows_base: list[MechClockRow] = []
    # 2022 training breakouts: scores 0.10, 0.20, ..., 1.00 -> Q60 = 0.64
    for k in range(10):
        rows_base.append(_row(january(2022) + k * MS_4H, 1.0, (k + 1) * 0.10))
    # 2023 OOS breakouts: scores 0.50, 0.70, 0.90
    for k, sc in enumerate((0.50, 0.70, 0.90)):
        rows_base.append(_row(january(2023) + k * MS_4H, 1.0, sc))
    # 2024 OOS breakouts: scores 0.20, 0.80
    for k, sc in enumerate((0.20, 0.80)):
        rows_base.append(_row(january(2024) + k * MS_4H, -1.0, sc))

    th_base, _ = compute_q40_fold_thresholds(rows_base)
    assert th_base[2023] == pytest.approx(0.64, abs=1e-12)

    # Mutate 2023 and 2024 scores dramatically -> 2023 threshold MUST remain exact 0.64!
    rows_mut = list(rows_base)
    rows_mut[10] = _row(january(2023), 1.0, 999.0)
    rows_mut[13] = _row(january(2024), -1.0, 9999.0)
    th_mut, _ = compute_q40_fold_thresholds(rows_mut)
    assert th_mut[2023] == pytest.approx(th_base[2023], abs=1e-15)
    # Meanwhile 2024 threshold uses 2022 + 2023, so mutating 2024 alone must NOT change 2024 threshold!
    rows_mut_2024_only = list(rows_base)
    rows_mut_2024_only[13] = _row(january(2024), -1.0, 9999.0)
    th_mut24, _ = compute_q40_fold_thresholds(rows_mut_2024_only)
    assert th_mut24[2024] == pytest.approx(th_base[2024], abs=1e-15)


def test_equal_risk_two_atr_sensitivity_and_disposition_rules():
    """Verify equal-risk 2.0x ATR sizing (~0.75x qty), trigger gating, and disposition states."""
    tape, rows, oos_clocks = _make_synthetic_tape_and_rows(
        asset="BTCUSDT", start_year=2023, n_days=50, base_price=30000.0, atr_val=600.0
    )
    # Place 15 active long trades across 50 days (>7 weeks) that dip -1.6 ATR (-960 -> 29040, stopping 1.5 ATR=29100
    # but NOT 2.0 ATR=28800!), then recover strongly to +2.0 ATR (+1200 -> 31200) at 12H and +2.5 ATR at 24H!
    sig = np.zeros(len(oos_clocks), dtype=np.int8)
    for d in range(0, 45, 3):
        clk = d * CLOCKS_PER_DAY
        sig[clk] = 1
        bi = int(np.searchsorted(tape["time"], oos_clocks[clk]))
        e = bi + 1
        tape["low"][e + 12] = 29040.0
        tape["m_low"][e + 12] = 29040.0
        tape["high"][e + 12 * 12 - 1] = 31300.0
        tape["open"][e + 12 * 12] = 31200.0
        tape["high"][e + 24 * 12 - 1] = 31600.0
        tape["open"][e + 24 * 12] = 31500.0

    inputs = align_asset_inputs(
        "BTCUSDT",
        tape=tape,
        mech_rows_all=rows,
        mech_meta={"contract_version": "test"},
        h6_times=oos_clocks,
    )
    table_15 = precompute_asset_path_table(inputs, stop_atr_mult=V15_STOP_ATR_MULT)
    table_20 = precompute_asset_path_table(inputs, stop_atr_mult=V15_WIDE_STOP_ATR_MULT)

    spec = STREAM_SPEC_BY_ID["M1_COMP_BO_GV"]
    q1 = evaluate_stream_q1(table_15, sig, spec)
    assert q1["exit_sensitive_lead"] is True
    assert q1["v15_disposition"] == "ACTIVE_EXPLORE"
    assert 12 in q1["two_atr_trigger_strict_horizons"]
    assert 24 in q1["two_atr_trigger_strict_horizons"]

    sens = evaluate_two_atr_sensitivity(
        table_15,
        table_20,
        sig,
        spec,
        triggered_horizons=q1["two_atr_trigger_strict_horizons"],
        trigger_mode="STRICT_EXIT_LEAD_STOP_DAMAGE_ONLY",
        active_indices=q1["_paired_orig_indices"],
    )
    assert sens["by_horizon"]["12H"]["S_1p5atr_adverse"]["mean"] == pytest.approx(
        q1["stopped_baselines"]["12H"]["S_adverse"]["mean"], abs=1e-14
    )
    # 2.0x ATR has wider stop -> ~0.75x position size for equal $100 risk budget!
    assert 0.70 < sens["mean_qty_ratio_2atr_over_1p5atr"] < 0.78
    # 1.5x ATR stopped 100%, 2.0x ATR stopped 0% -> huge positive S_2p0 - S_1p5 gain!
    assert sens["by_horizon"]["12H"]["stop_rate_1p5atr"] == pytest.approx(1.0)
    assert sens["by_horizon"]["12H"]["stop_rate_2p0atr"] == pytest.approx(0.0)
    assert sens["by_horizon"]["12H"]["S_2p0_minus_1p5_adverse"]["mean"] > 1.5

    # Verify DEFERRED_OR_RETIRED when every horizon has U[Delta D] <= 0, U[Delta (F-A)] <= 0, U[N] <= 0
    # Build a monotone-rising tape at every active short clock so short loses D, F-A, and N at every k in 1..48H.
    tape_bad, rows_bad, clocks_bad = _make_synthetic_tape_and_rows(
        asset="BTCUSDT", start_year=2023, n_days=50, base_price=30000.0, atr_val=600.0
    )
    sig_bad = np.zeros(len(clocks_bad), dtype=np.int8)
    for d in range(0, 45, 3):
        clk = d * CLOCKS_PER_DAY
        sig_bad[clk] = -1
        bi = int(np.searchsorted(tape_bad["time"], clocks_bad[clk]))
        e = bi + 1
        tape_bad["high"][e : e + 48 * 12] = 31000.0
        for h in PATH_HORIZONS_HOURS:
            tape_bad["open"][e + h * 12] = 30600.0
    inputs_bad = align_asset_inputs(
        "BTCUSDT",
        tape=tape_bad,
        mech_rows_all=rows_bad,
        mech_meta={"contract_version": "test"},
        h6_times=clocks_bad,
    )
    table_bad = precompute_asset_path_table(inputs_bad, stop_atr_mult=V15_STOP_ATR_MULT)
    q1_bad = evaluate_stream_q1(table_bad, sig_bad, STREAM_SPEC_BY_ID["M2_FADE_REJ"])
    assert q1_bad["all_U_nonpositive_across_grid"] is True
    assert q1_bad["v15_disposition"] == "DEFERRED_OR_RETIRED"

    # Verify M2 stays FEATURE_OR_INTERACTION_ONLY when some U > 0 without clearing exit-sensitive lead
    # (on table_15, -sig had favorable early dip at 1-8H so U[F-A] > 0, yet fails exit-sensitive lead)
    q1_m2_uncertain = evaluate_stream_q1(table_15, (-sig).astype(np.int8), STREAM_SPEC_BY_ID["M2_FADE_REJ"])
    assert q1_m2_uncertain["exit_sensitive_lead"] is False
    assert q1_m2_uncertain["all_U_nonpositive_across_grid"] is False
    assert q1_m2_uncertain["v15_disposition"] == "FEATURE_OR_INTERACTION_ONLY"

    # Also test end-to-end report rendering & exploration log generation on synthetic asset run
    asset_rep = run_asset_path_diagnostics(inputs)
    fake_report = {
        "meta": {
            "contract_version": "test",
            "generated_utc": "2026-12-16T00:00:00Z",
            "stop_atr_mult": "1.5",
            "max_leverage": "3.0",
            "runtime_seconds": 0.1,
            "peak_rss_mib": 100.0,
        },
        "assets": {a: asset_rep for a in ("ETHUSDT", "BTCUSDT", "SOLUSDT")},
    }
    md = render_summary_markdown(fake_report)
    assert "PKG-R22-V15-PATH" in md and "ETH_RECOVERY_V1" in md
    log_entries = build_exploration_log_entries(fake_report, generated_utc="2026-12-16T00:00:00Z")
    assert any(e["arm"] == "H3_ETH_RECOVERY_V1" and e["disposition"] == "DEFERRED_OR_RETIRED" for e in log_entries)


def test_close_join_mismatch_rejected():
    """Corrupting a MECH row's perp_close relative to the 5m tape must fail closed."""
    tape, rows, oos_clocks = _make_synthetic_tape_and_rows(asset="ETHUSDT", n_days=4)
    bad_rows = list(rows)
    bad_rows[0] = MechClockRow(
        asset="ETHUSDT",
        decision_ms=rows[0].decision_ms,
        year=rows[0].year,
        perp_close=D("2005.00"),  # disagrees with tape close 2000.00
        atr_4h=rows[0].atr_4h,
        feature_available_ms=rows[0].feature_available_ms,
        features={},
        missing_flags={},
    )
    with pytest.raises(ResearchError, match="Close join mismatch"):
        align_asset_inputs(
            "ETHUSDT",
            tape=tape,
            mech_rows_all=bad_rows,
            mech_meta={"contract_version": "test"},
            h6_times=oos_clocks,
        )


def test_live_round1_cache_join_parity():
    """Verify exact timestamp, close, and SOL mark-gap parity against Round-1 H6 & MECH caches if present."""
    if not (H6_EVIDENCE_DIR / "BTCUSDT_0h.npz").is_file() or not (
        MECH_EVIDENCE_DIR / "cache" / "features_BTCUSDT_4h.json.gz"
    ).is_file():
        pytest.skip("Round-1 DEV evidence caches unavailable in sandbox")

    for asset in ("ETHUSDT", "BTCUSDT", "SOLUSDT"):
        inputs = load_asset_inputs_readonly(asset)
        assert inputs.join_audit["oos_clocks"] == 7284
        assert inputs.join_audit["max_close_abs_diff"] == 0.0
        assert inputs.join_audit["fold_clocks"] == {
            "2023": 2190,
            "2024": 2196,
            "2025": 2190,
            "2026": 708,
        }
        if asset == "BTCUSDT":
            assert set(inputs.frozen_h5_signs) == {"BTC_H5_SIGN_12H", "BTC_H5_SIGN_24H"}
            for arr in inputs.frozen_h5_signs.values():
                assert arr.shape == (7284,)
                assert set(np.unique(arr).tolist()) <= {-1, 1}
        sigs, meta = build_oos_stream_signals(inputs)
        assert len(meta["q40_calibration"]) == 4
        assert all(c["train_breakout_n"] > 0 for c in meta["q40_calibration"])
        # Confirm M2_FADE_REJ and M2_CONT_REJ fire on identical clocks with opposite signs
        assert np.array_equal(sigs["M2_FADE_REJ"], -sigs["M2_CONT_REJ"])
