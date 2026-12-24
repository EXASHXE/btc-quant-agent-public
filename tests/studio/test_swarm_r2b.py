"""Strict causality, S2 PIT hygiene, decoupled-exit, and contract tests for SWARM-R2B."""

from __future__ import annotations

import datetime as dt
import json
import math

import numpy as np
import pandas as pd
import pytest
from quant_research.studio.compute.r7_ledger import append_r7_record, validate_r7_record
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import (
    HOUR_MS,
    nyse_close_available_ms,
)
from quant_research.studio.engine.evaluate import market_key
from quant_research.studio.sdk import swarm_r2b as sw2b

from .test_swarm_r1 import _synthetic_swarm_panel

T_2025_01_01 = int(dt.datetime(2025, 1, 1, tzinfo=dt.UTC).timestamp() * 1000)


def _synthetic_qqq_spy(
    start_date: dt.date = dt.date(2024, 11, 1),
    n_days: int = 120,
) -> dict[str, pd.DataFrame]:
    q_rows = []
    p_rows = []
    for d_off in range(n_days):
        d = start_date + dt.timedelta(days=d_off)
        try:
            av = nyse_close_available_ms(d, buffer_minutes=30)
        except ValueError:
            continue
        ev = av - 30 * 60_000
        # Oscillating relative leadership > 200 bps so both +1 and -1 signals fire
        q_val = 400.0 * math.exp(0.05 * math.sin(d_off / 5.0))
        p_val = 500.0 * math.exp(0.01 * math.cos(d_off / 7.0))
        q_rows.append({"event_ms": ev, "available_ms": av, "value": q_val})
        p_rows.append({"event_ms": ev, "available_ms": av, "value": p_val})
    return {"qqq": pd.DataFrame(q_rows), "spy": pd.DataFrame(p_rows)}


def _make_panel_around_2025(n_hours: int = 2200, seed: int = 77) -> pd.DataFrame:
    """Synthetic 1h majors panel spanning 2024-11-15 through 2025-02-15 (crosses 2025-01-01)."""
    t0 = T_2025_01_01 - 1100 * HOUR_MS
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=n_hours, seed=seed)
    old_t0 = int(panel["decision_ms"].min())
    panel = panel.copy()
    panel["decision_ms"] = panel["decision_ms"] - old_t0 + t0
    return panel


@pytest.mark.parametrize("name", sw2b.SWARM_R2B_CATALOG)
def test_r2b_strict_param_whitelist_and_canonical(name):
    with pytest.raises(ValueError, match="Unknown"):
        sw2b.normalize_swarm_r2b_params(name, {"bogus_key": 1})
    with pytest.raises(ValueError, match="Unknown"):
        sw2b.compute_swarm_r2b_weights(name, pd.DataFrame(), {"bogus_key": True})
    opts = sw2b.normalize_swarm_r2b_params(name, {}, for_ledger=True)
    assert opts
    assert sw2b.normalize_swarm_r2b_params(name, json.loads(json.dumps(opts)), for_ledger=True) == opts
    assert market_key({"strategy": name, "window": (0, 1), "stage": "L3_fast"})[-1] is True


@pytest.mark.parametrize(
    "name,bad",
    [
        ("SWARM-R2B-A1-01", {"daily_points": 1}),
        ("SWARM-R2B-A1-01", {"tau_pct": 120.0}),
        ("SWARM-R2B-A1-01", {"ablation_sign_only": 1}),
        ("SWARM-R2B-A1-01", {"exogenous_root": "/tmp"}),
        ("SWARM-R2B-A1-02", {"shock_hours": 0}),
        ("SWARM-R2B-A1-02", {"loss_bps": -10.0}),
        ("SWARM-R2B-A1-02", {"ablation_unsync": "yes"}),
        ("SWARM-R2B-A1-03", {"sweep_hours": 0}),
        ("SWARM-R2B-A1-03", {"excursion_bps": float("nan")}),
        ("SWARM-R2B-A1-03", {"ablation_no_flow": 0}),
        ("SWARM-R2B-A1-04", {"sessions": 0}),
        ("SWARM-R2B-A1-04", {"lead_bps": 0.0}),
        ("SWARM-R2B-A1-04", {"ablation_qqq_only": "no"}),
    ],
)
def test_r2b_param_bounds_and_types(name, bad):
    with pytest.raises(ValueError):
        sw2b.normalize_swarm_r2b_params(name, bad)


@pytest.mark.parametrize("name", sw2b.SWARM_R2B_CATALOG)
def test_r2b_prefix_truncation_causality_at_2025_01_01(name):
    panel_full = _make_panel_around_2025(n_hours=2200, seed=101)
    panel_trunc = panel_full.loc[panel_full["decision_ms"] <= T_2025_01_01].copy()
    s2_full = _synthetic_qqq_spy(start_date=dt.date(2024, 10, 15), n_days=160)
    s2_trunc = {
        k: df.loc[df["available_ms"] <= T_2025_01_01].reset_index(drop=True)
        for k, df in s2_full.items()
    }

    p_full = {"exogenous_data": s2_full} if name == "SWARM-R2B-A1-04" else {}
    p_trunc = {"exogenous_data": s2_trunc} if name == "SWARM-R2B-A1-04" else {}

    c_full, w_full, _, _ = sw2b.compute_swarm_r2b_weights(name, panel_full, p_full)
    c_tr, w_tr, _, _ = sw2b.compute_swarm_r2b_weights(name, panel_trunc, p_trunc)

    n_prefix = len(c_tr.decision_ms)
    assert int(c_tr.decision_ms[-1]) == T_2025_01_01
    assert np.array_equal(c_full.decision_ms[:n_prefix], c_tr.decision_ms)
    np.testing.assert_array_equal(w_full[:n_prefix], w_tr)


def test_r2b_decoupled_exit_under_missing_bar_valid_and_s2():
    # A1-01: open position must still exit on expiry even when bar_valid=False (exit_tradable=True)
    panel = _make_panel_around_2025(n_hours=720, seed=33)
    # Create clean monotonic uptrend on BTC so A1-01 enters at 00:00 UTC
    btc_mask = panel["symbol"] == "BTCUSDT"
    n_btc = int(btc_mask.sum())
    panel.loc[btc_mask, "close"] = np.linspace(50000.0, 60000.0, n_btc)
    panel.loc[btc_mask, "open"] = panel.loc[btc_mask, "close"] * 0.999
    panel.loc[btc_mask, "high"] = panel.loc[btc_mask, "close"] * 1.002
    panel.loc[btc_mask, "low"] = panel.loc[btc_mask, "close"] * 0.998

    c0, w0, _, _ = sw2b.compute_swarm_r2b_weights(
        "SWARM-R2B-A1-01", panel, {"daily_points": 5, "tau_pct": 60.0, "hold_hours": 24}
    )
    btc_j = c0.sym_to_idx["BTCUSDT"]
    entries = np.flatnonzero((w0[1:, btc_j] != 0.0) & (w0[:-1, btc_j] == 0.0)) + 1
    assert len(entries) >= 1
    ent_i = int(entries[0])
    exp_i = ent_i + 24
    assert w0[exp_i, btc_j] == 0.0

    # Corrupt bar_valid=False at exact expiry bar while keeping venue_tradable=True & hard_ceiling_vetoed=False
    panel_bad_bv = panel.copy()
    exp_ms = int(c0.decision_ms[exp_i])
    panel_bad_bv.loc[
        (panel_bad_bv["symbol"] == "BTCUSDT") & (panel_bad_bv["decision_ms"] == exp_ms),
        "bar_valid",
    ] = False
    c1, w1, _, _ = sw2b.compute_swarm_r2b_weights(
        "SWARM-R2B-A1-01", panel_bad_bv, {"daily_points": 5, "tau_pct": 60.0, "hold_hours": 24}
    )
    assert w1[exp_i, c1.sym_to_idx["BTCUSDT"]] == 0.0

    # A1-04: open position must still exit on expiry even when S2 data stops arriving
    s2 = _synthetic_qqq_spy(start_date=dt.date(2024, 11, 1), n_days=40)
    c_s2, w_s2, _, _ = sw2b.compute_swarm_r2b_weights(
        "SWARM-R2B-A1-04",
        panel,
        {"sessions": 3, "lead_bps": 50.0, "hold_hours": 24, "exogenous_data": s2},
    )
    s2_entries = np.flatnonzero((w_s2[1:, btc_j] != 0.0) & (w_s2[:-1, btc_j] == 0.0)) + 1
    assert len(s2_entries) >= 1
    s2_ent_i = int(s2_entries[0])
    s2_ent_ms = int(c_s2.decision_ms[s2_ent_i])
    # Truncate S2 right after entry so S2 is completely missing at expiry
    s2_cut = {k: df.loc[df["available_ms"] <= s2_ent_ms].reset_index(drop=True) for k, df in s2.items()}
    _, w_s2_cut, _, _ = sw2b.compute_swarm_r2b_weights(
        "SWARM-R2B-A1-04",
        panel,
        {"sessions": 3, "lead_bps": 50.0, "hold_hours": 24, "exogenous_data": s2_cut},
    )
    assert w_s2_cut[s2_ent_i, btc_j] != 0.0
    assert w_s2_cut[s2_ent_i + 24, btc_j] == 0.0


def test_r2b_a1_04_s2_release_minus_1ms_and_1000h_gap_fail_closed():
    # Build synthetic QQQ/SPY where QQQ surges +500bps over SPY on session index 6
    dates = [
        dt.date(2024, 11, 4),
        dt.date(2024, 11, 5),
        dt.date(2024, 11, 6),
        dt.date(2024, 11, 7),
        dt.date(2024, 11, 8),
        dt.date(2024, 11, 11),
        dt.date(2024, 11, 12),
    ]
    q_vals = [100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 106.0]
    p_vals = [100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0]
    q_rows, p_rows = [], []
    for d, qv, pv in zip(dates, q_vals, p_vals, strict=True):
        av = nyse_close_available_ms(d, buffer_minutes=30)
        ev = av - 30 * 60_000
        q_rows.append({"event_ms": ev, "available_ms": av, "value": qv})
        p_rows.append({"event_ms": ev, "available_ms": av, "value": pv})
    s2 = {"qqq": pd.DataFrame(q_rows), "spy": pd.DataFrame(p_rows)}

    # Release of 2024-11-12 is 21:30 UTC; check release - 1ms vs exact release hour (22:00 UTC)
    rel_ms = q_rows[-1]["available_ms"]
    dec_before = np.array([rel_ms - 1], dtype=np.int64)
    sig_before = sw2b._compute_paired_qqq_spy_signal(
        dec_before,
        sessions=5,
        lead_bps=125.0,
        ablation_qqq_only=False,
        exogenous_root=None,
        exogenous_data=s2,
    )
    assert int(sig_before[0]) == 0

    first_hour_after = ((rel_ms + HOUR_MS - 1) // HOUR_MS) * HOUR_MS
    dec_at = np.array([first_hour_after, first_hour_after + HOUR_MS], dtype=np.int64)
    sig_at = sw2b._compute_paired_qqq_spy_signal(
        dec_at,
        sessions=5,
        lead_bps=125.0,
        ablation_qqq_only=False,
        exogenous_root=None,
        exogenous_data=s2,
    )
    # Consumed once only at first_hour_after (t - 1h < A_i <= t), zero at next hour
    assert int(sig_at[0]) == 1
    assert int(sig_at[1]) == 0

    # Inject a 1000h gap before the last session -> must fail closed (signal == 0)
    q_gap = pd.DataFrame(q_rows).copy()
    p_gap = pd.DataFrame(p_rows).copy()
    shift_ms = 1000 * HOUR_MS
    q_gap.loc[q_gap.index[-1], "event_ms"] += shift_ms
    q_gap.loc[q_gap.index[-1], "available_ms"] += shift_ms
    p_gap.loc[p_gap.index[-1], "event_ms"] += shift_ms
    p_gap.loc[p_gap.index[-1], "available_ms"] += shift_ms
    rel_gap = int(q_gap["available_ms"].iloc[-1])
    first_after_gap = ((rel_gap + HOUR_MS - 1) // HOUR_MS) * HOUR_MS
    sig_gap = sw2b._compute_paired_qqq_spy_signal(
        np.array([first_after_gap], dtype=np.int64),
        sessions=5,
        lead_bps=125.0,
        ablation_qqq_only=False,
        exogenous_root=None,
        exogenous_data={"qqq": q_gap, "spy": p_gap},
    )
    assert int(sig_gap[0]) == 0


def test_r2b_execution_universe_mismatch_raises():
    panel = _make_panel_around_2025(n_hours=600, seed=19)
    # Force a clean synchronized ETH/SOL shock so A1-02 produces non-zero weights on ETH/SOL
    for sym in ("ETHUSDT", "SOLUSDT"):
        m = panel["symbol"] == sym
        vals = np.full(int(m.sum()), 100.0)
        vals[300:] = 90.0  # 1000 bps drop > 600 bps
        panel.loc[m, "close"] = vals
        panel.loc[m, "open"] = vals
        panel.loc[m, "high"] = vals
        panel.loc[m, "low"] = vals
    with pytest.raises(ValueError, match="outside execution universe"):
        sw2b.build_swarm_r2b_policy("SWARM-R2B-A1-02", panel, {}, symbols=("BTCUSDT",))
    # Passing ETHUSDT, SOLUSDT succeeds
    pol = sw2b.build_swarm_r2b_policy("SWARM-R2B-A1-02", panel, {}, symbols=("ETHUSDT", "SOLUSDT"))
    assert pol.decide.retry_clock_ms == HOUR_MS


@pytest.mark.parametrize("name", sw2b.SWARM_R2B_CATALOG)
def test_r2b_r7_ledger_append_and_reject_unknown(name, tmp_path):
    path = tmp_path / "r2b_r7.jsonl"
    rec = {
        "strategy": name,
        "scope": "FULL",
        "stage": "L3_fast",
        "params": {},
        "git_head": "a" * 40,
        "dirty_patch_sha256": None,
        "plan_sha256": "b" * 64,
    }
    row = append_r7_record(path, rec)
    assert row["params"] == row["normalized_params"]
    assert row["normalized_config_key"] == validate_r7_record(row)["normalized_config_key"]
    with pytest.raises(ValueError):
        append_r7_record(path, dict(rec, params={"unknown_param": 1}))
