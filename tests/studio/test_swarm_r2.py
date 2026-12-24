"""Strict causality, S2 PIT hygiene, decoupled-exit, and contract tests for SWARM-R2."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from quant_research.step4.universe import DEV_24_SYMBOLS
from quant_research.studio.compute.r7_ledger import append_r7_record, validate_r7_record
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import (
    ACTIVE_DEV_END_MS,
    DAY_MS,
    HOUR_MS,
    nyse_close_available_ms,
)
from quant_research.studio.data.market import reference_panel
from quant_research.studio.engine.evaluate import evaluate, market_key
from quant_research.studio.sdk import swarm_r1 as sw1
from quant_research.studio.sdk import swarm_r2 as sw2

from .test_swarm_r1 import T0, _synthetic_s2_data, _synthetic_swarm_panel


def _synthetic_r2_s2_data(
    start_date: dt.date = dt.date(2023, 11, 1), n_days: int = 160
) -> dict[str, pd.DataFrame]:
    """Extend R1 synthetic S2 data with strictly causal daily vix and us10y series."""
    data = _synthetic_s2_data(start_date=start_date, n_days=n_days)
    vix_rows = []
    tnx_rows = []
    for d_off in range(n_days):
        d = start_date + dt.timedelta(days=d_off)
        try:
            av = nyse_close_available_ms(d, buffer_minutes=30)
        except ValueError:
            continue
        ev = av - 30 * 60_000
        # Oscillating VIX and US10Y so both easing and tightening quadrants fire
        phase = np.sin(d_off / 7.0)
        vix_rows.append({"event_ms": ev, "available_ms": av, "value": 18.0 + 4.0 * phase})
        tnx_rows.append({"event_ms": ev, "available_ms": av, "value": 4.2 + 0.35 * phase})
    data["vix"] = pd.DataFrame(vix_rows)
    data["us10y"] = pd.DataFrame(tnx_rows)
    return data


def _default_r2_params(name: str, s2_data: dict[str, pd.DataFrame]) -> dict:
    if name == "SWARM_R2_PORT_CUSTOM":
        return {
            "components": [
                {"strategy": "SWARM-R2-N2-01", "weight": 0.50, "params": {}},
                {"strategy": "SWARM-R2-N3-01", "weight": 0.50, "params": {}},
            ],
            "a1_04_mode": "LIVE",
            "exogenous_data": s2_data,
        }
    return {"exogenous_data": s2_data}


@pytest.mark.parametrize("name", sw2.SWARM_R2_CATALOG)
def test_r2_catalog_fail_closed_and_canonical(name):
    with pytest.raises(ValueError, match="Unknown"):
        sw2.compute_swarm_r2_weights(name, pd.DataFrame(), {"bogus_key": True})
    raw = (
        {"components": [{"strategy": "SWARM-R2-N1-01", "weight": 1.0, "params": {}}]}
        if name == "SWARM_R2_PORT_CUSTOM"
        else {}
    )
    opts = sw2.normalize_swarm_r2_params(name, raw, for_ledger=True)
    assert opts
    assert sw2.normalize_swarm_r2_params(name, json.loads(json.dumps(opts)), for_ledger=True) == opts


@pytest.mark.parametrize(
    "name,bad_params",
    [
        ("SWARM-R2-N1-01", {"hold_hours": 0}),
        ("SWARM-R2-N1-01", {"rsj_min": -0.1}),
        ("SWARM-R2-N1-02", {"div_min": float("nan")}),
        ("SWARM-R2-N2-01", {"burst_mode": "invalid"}),
        ("SWARM-R2-N2-02", {"filter_mode": "invalid"}),
        ("SWARM-R2-N3-01", {"s2_settlement_delay_hours": -1.0}),
        ("SWARM-R2-N3-01", {"ablation_mode": "bad"}),
        ("SWARM-R2-N3-02", {"use_etf": "false"}),
        ("SWARM-R2-A1-01", {"W": 1}),
        ("SWARM-R2-A1-01", {"ablation_mode": "unknown"}),
        ("R2_S_B1_A1R_N302", {"mfe_arm_vol": True}),
        ("SWARM_R2_PORT_CUSTOM", {"components": []}),
        (
            "SWARM_R2_PORT_CUSTOM",
            {"components": [{"strategy": "SWARM-R2-N1-01", "weight": -0.2, "params": {}}]},
        ),
        (
            "SWARM_R2_PORT_CUSTOM",
            {
                "components": [{"strategy": "SWARM-R2-N1-01", "weight": 1.0, "params": {}}],
                "a1_04_mode": "BAD",
            },
        ),
    ],
)
def test_r2_wrong_parameter_types_and_bounds(name, bad_params):
    with pytest.raises(ValueError):
        sw2.normalize_swarm_r2_params(name, bad_params)


@pytest.mark.parametrize("name", sw2.SWARM_R2_CATALOG)
def test_r2_r7_ledger_compatibility(name, tmp_path):
    path = tmp_path / "r2_r7.jsonl"
    raw_params = (
        {"components": [{"strategy": "SWARM-R2-N2-01", "weight": 1.0, "params": {}}]}
        if name == "SWARM_R2_PORT_CUSTOM"
        else {}
    )
    rec = {
        "strategy": name,
        "scope": "FULL",
        "stage": "L3_fast",
        "params": raw_params,
        "git_head": "a" * 40,
        "dirty_patch_sha256": None,
        "plan_sha256": "b" * 64,
    }
    row = append_r7_record(path, rec)
    assert row["params"] == row["normalized_params"]
    assert row["normalized_config_key"] == validate_r7_record(row)["normalized_config_key"]
    with pytest.raises(ValueError):
        append_r7_record(path, dict(rec, params={"unknown_param": 1}))


@pytest.mark.parametrize("name", sw2.SWARM_R2_CATALOG)
def test_r2_prefix_truncation_causality_and_poison_immunity(name):
    panel_full = _synthetic_swarm_panel(MAJORS_3, n_hours=1900, seed=202)
    panel_poison = _synthetic_swarm_panel(
        MAJORS_3, n_hours=1900, seed=202, include_poison_future=True
    )
    cut_ms = T0 + 1350 * HOUR_MS
    panel_pref = panel_full.loc[panel_full["decision_ms"] < cut_ms].copy()
    s2_data = _synthetic_r2_s2_data()
    params = _default_r2_params(name, s2_data)

    _, w_full, _, _ = sw2.compute_swarm_r2_weights(name, panel_full, params)
    _, w_poison, _, _ = sw2.compute_swarm_r2_weights(name, panel_poison, params)
    c_pref, w_pref, _, _ = sw2.compute_swarm_r2_weights(name, panel_pref, params)

    np.testing.assert_array_equal(w_full, w_poison)
    n_pref = len(c_pref.decision_ms)
    np.testing.assert_array_equal(w_full[:n_pref], w_pref)


def test_r2_simulator_parity_and_surgical_host_identity():
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1900, seed=303)
    sp = sw1.build_swarm_causal_panel(panel)
    c = sp.base
    f = sw1.compute_abc_features(c)
    la, sa = sw1._a1r_triggers(c, f)
    w_r1 = sw1.simulate_directional_with_hooks(
        c, f["vol_7d"], la, sa, MAJORS_3, hold_hours=168, atr_trail_mult=3.5
    )
    w_r2 = sw2.simulate_r2_directional(
        c, f["vol_7d"], la, sa, MAJORS_3, hold_hours=168, atr_trail_mult=3.5
    )
    np.testing.assert_array_equal(w_r1, w_r2)

    # R2_S_B3_N201_PERP == SWARM-R1-N2-01(use_spot_flow=False, hold_hours=60, sv_shock_min=0.28)
    _, w_perp_r1, _, _ = sw1.compute_swarm_r1_weights(
        "SWARM-R1-N2-01",
        panel,
        {"use_spot_flow": False, "hold_hours": 60, "sv_shock_min": 0.28},
    )
    _, w_perp_r2, _, _ = sw2.compute_swarm_r2_weights("R2_S_B3_N201_PERP", panel, {})
    np.testing.assert_array_equal(w_perp_r1, w_perp_r2)

    # R2_S_B4_A101_VETO(use_prem_veto=False) == SWARM-R1-A1-01
    _, w_a1_base, _, _ = sw2.compute_swarm_r2_weights("SWARM-R1-A1-01", panel, {})
    _, w_a1_off, _, _ = sw2.compute_swarm_r2_weights(
        "R2_S_B4_A101_VETO", panel, {"use_prem_veto": False}
    )
    np.testing.assert_array_equal(w_a1_base, w_a1_off)


def test_asv_tfe_honors_astra_rebuttal_strict_spot_confirmation():
    """Long ASV-TFE exit requires VALID negative spot; missing spot must NOT trigger long exit."""
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=400, seed=404)
    # Force strong bearish semivariance & perp selling AND negative spot selling
    panel["up_rv_5m"] = 0.00001
    panel["dn_rv_5m"] = 0.00020
    panel["rv_5m"] = 0.00021
    panel["taker_buy_volume"] = 1_000_000.0
    panel["taker_sell_volume"] = 9_000_000.0
    panel["spot_taker_buy_volume"] = 1_000_000.0
    panel["spot_taker_sell_volume"] = 9_000_000.0

    sp_ok = sw1.build_swarm_causal_panel(panel)
    l_ok, s_ok = sw2.compute_n2_04_asv_tfe_masks(sp_ok)
    assert np.any(l_ok[20:])
    assert not np.any(s_ok[20:])

    # Missing spot_ready MUST disable long ASV-TFE exit (fail-closed, never relax long exit!)
    panel_no_spot = panel.copy()
    panel_no_spot["spot_ready"] = False
    sp_no = sw1.build_swarm_causal_panel(panel_no_spot)
    l_no, _ = sw2.compute_n2_04_asv_tfe_masks(sp_no)
    assert not np.any(l_no)


def test_decoupled_exit_under_missing_spot_and_s2():
    """Open positions must still exit cleanly when spot_ready or S2 feeds drop out."""
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1200, seed=505)
    # 1) Spot-ready dropout on SWARM-R2-N1-02: establish 24h spot distribution first, then break low
    eth_idx = panel.index[panel["symbol"] == "ETHUSDT"].to_numpy()
    btc_idx = panel.index[panel["symbol"] == "BTCUSDT"].to_numpy()
    panel.loc[eth_idx[220:320], "spot_taker_buy_volume"] = 1_000_000.0
    panel.loc[eth_idx[220:320], "spot_taker_sell_volume"] = 19_000_000.0
    panel.loc[eth_idx[220:320], "taker_buy_volume"] = 9_000_000.0
    panel.loc[eth_idx[220:320], "taker_sell_volume"] = 11_000_000.0
    panel.loc[eth_idx[220:320], "prem_mean"] = 0.0001
    panel.loc[btc_idx[220:320], "close"] *= 0.50
    # Break below prior 72h low at bar 260
    base_low = float(panel.loc[eth_idx[185:260], "low"].min())
    panel.loc[eth_idx[260], "close"] = base_low * 0.92
    panel.loc[eth_idx[260], "low"] = base_low * 0.91

    # Drop spot_ready completely after bar 265 — open short must STILL exit by hold_hours
    panel.loc[eth_idx[265:], "spot_ready"] = False
    c, w, _, _ = sw2.compute_swarm_r2_weights("SWARM-R2-N1-02", panel, {"hold_hours": 48})
    eth_col = c.sym_to_idx["ETHUSDT"]
    assert np.any(w[255:270, eth_col] < 0.0)
    assert np.all(w[330:, eth_col] == 0.0)

    # 2) S2 feed dropout on SWARM-R2-N3-01: truncate vix/us10y shortly after first entry
    s2 = _synthetic_r2_s2_data()
    c2, w_full, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-N3-01", panel, {"hold_hours": 48, "exogenous_data": s2}
    )
    active_bars = np.flatnonzero(np.any(w_full != 0.0, axis=1))
    assert len(active_bars) > 0
    first_entry = int(active_bars[0])
    cut_ms = int(c2.decision_ms[first_entry]) + 4 * HOUR_MS
    s2_trunc = {
        k: v.loc[v["available_ms"] <= cut_ms].copy().reset_index(drop=True)
        for k, v in s2.items()
    }
    _, w_trunc, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-N3-01", panel, {"hold_hours": 48, "exogenous_data": s2_trunc}
    )
    assert np.any(w_trunc[first_entry : first_entry + 5] != 0.0)
    assert np.all(w_trunc[first_entry + 60 :] == 0.0)


def test_s2_pit_boundary_and_etf_fail_closed():
    """S2 release-1ms boundary must not leak, and N3-02 with use_etf=True matches False pre-5th row."""
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1200, seed=606)
    s2 = _synthetic_r2_s2_data()

    # Check N3-02 pre-5th ETF observation identity
    etf_df = s2["btc_etf_net_flow_musd"].copy()
    fifth_etf_ms = int(etf_df["available_ms"].iloc[4])
    c_on, w_on, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-N3-02", panel, {"use_etf": True, "exogenous_data": s2}
    )
    _, w_off, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-N3-02", panel, {"use_etf": False, "exogenous_data": s2}
    )
    pre_mask = c_on.decision_ms < fifth_etf_ms
    np.testing.assert_array_equal(w_on[pre_mask], w_off[pre_mask])

    # Check N3-01 release-1ms PIT boundary: mutating a future vix row has 0 effect before its eff_avail
    s2_mut = {k: v.copy() for k, v in s2.items()}
    vix_df = s2_mut["vix"]
    cut_row = len(vix_df) // 2
    eff_cut_ms = int(vix_df["available_ms"].iloc[cut_row]) + 2 * HOUR_MS
    vix_df.loc[cut_row:, "value"] = 85.0  # extreme VIX spike strictly at/after cut_row
    c_base, w_base, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-N3-01", panel, {"exogenous_data": s2}
    )
    _, w_mut, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-N3-01", panel, {"exogenous_data": s2_mut}
    )
    strictly_before = c_base.decision_ms < eff_cut_ms
    np.testing.assert_array_equal(w_base[strictly_before], w_mut[strictly_before])

    # +24h settlement delay must cleanly drop observations whose delayed release >= ACTIVE_DEV_END_MS
    edge_avail = np.array([ACTIVE_DEV_END_MS - 30 * HOUR_MS, ACTIVE_DEV_END_MS - 6 * HOUR_MS])
    edge_vals = np.array([1.0, 2.0])
    al, _, ok = sw2._align_delayed_s2(
        np.array([ACTIVE_DEV_END_MS - 1 * HOUR_MS]),
        sw2._apply_settlement_delay(edge_avail, 24.0),
        edge_vals,
        max_staleness_hours=120.0,
    )
    assert bool(ok[0]) and al[0] == 1.0


def test_r2_execution_universe_mismatch_rejected(tmp_path):
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1000, seed=707)
    # R2-N2-01 emits weights on BTC/ETH/SOL; admitting only BTCUSDT must raise ValueError
    with pytest.raises(ValueError, match="outside execution universe"):
        sw2.build_swarm_r2_policy("SWARM-R2-N2-01", panel, {}, symbols=("BTCUSDT",))

    # Portfolio containing ABC_B1_168H on 3-major execution universe must raise via evaluate()
    panel_24 = _synthetic_swarm_panel(DEV_24_SYMBOLS, n_hours=1900, seed=708)
    spec = {
        "strategy": "SWARM_R2_PORT_CUSTOM",
        "stage": "L3_fast",
        "symbols": MAJORS_3,
        "window": [T0, T0 + 1900 * HOUR_MS],
        "params": {"components": [{"strategy": "ABC_B1_168H", "weight": 1.0, "params": {}}]},
    }
    with pytest.raises(ValueError, match="outside execution universe"):
        evaluate(spec, (panel_24, None), tmp_path)


def test_a1_04_scaler_invariants_and_causality():
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1600, seed=808)
    sp = sw1.build_swarm_causal_panel(panel)
    c = sp.base
    # Two co-moving active sleeves
    w1 = np.full((len(c.decision_ms), 3), 0.30, dtype="float64")
    w2 = np.full((len(c.decision_ms), 3), 0.30, dtype="float64")
    w1[500:520] = 0.0
    w2[500:520] = 0.0

    w_none, _ = sw2.apply_a1_04_scaler(c, [w1, w2], mode="NONE")
    np.testing.assert_array_equal(w_none, w1 + w2)

    w_live, meta_live = sw2.apply_a1_04_scaler(c, [w1, w2], W=30, B=1.5, mode="LIVE")
    assert 0.0 < meta_live["min_g"] < 1.0  # Identical books -> R=2.0 -> g=sqrt(1.5/2.0) < 1
    assert np.all(w_live[500:520] == 0.0)  # Exits 100% preserved
    assert np.all(np.abs(w_live) <= np.abs(w_none) + 1e-12)

    # Prefix causality for both LIVE and MEAN_180D_CONTROL
    cut = 1100
    c_pref = sw1.build_swarm_causal_panel(
        panel.loc[panel["decision_ms"] < c.decision_ms[cut]].copy()
    ).base
    for mode in ("LIVE", "MEAN_180D_CONTROL"):
        w_full_m, _ = sw2.apply_a1_04_scaler(c, [w1, w2], W=30, B=1.5, mode=mode)
        w_pref_m, _ = sw2.apply_a1_04_scaler(c_pref, [w1[:cut], w2[:cut]], W=30, B=1.5, mode=mode)
        np.testing.assert_array_equal(w_full_m[:cut], w_pref_m)


def test_r2_a1_01_weekly_single_leg_and_ablations():
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1200, seed=909)
    # Inject a clean deep selloff + partial repair on SOLUSDT before a Monday 00 UTC
    sol_idx = panel.index[panel["symbol"] == "SOLUSDT"].to_numpy()
    # Find a Monday 00 UTC bar after index 200
    sol_ms = panel.loc[sol_idx, "decision_ms"].to_numpy()
    mon_pos = next(
        i
        for i, ms in enumerate(sol_ms)
        if i >= 200
        and int(ms) % DAY_MS == 0
        and dt.datetime.fromtimestamp(int(ms) / 1000.0, tz=dt.UTC).weekday() == 0
    )
    base_px = float(panel.loc[sol_idx[mon_pos - 121], "close"])
    # Drop -12% mid-week, then partially recover to -5% at b = mon_pos - 1
    panel.loc[sol_idx[mon_pos - 60 : mon_pos - 20], "close"] = base_px * 0.88
    panel.loc[sol_idx[mon_pos - 20 : mon_pos], "close"] = base_px * 0.95

    _, w_base, _, _ = sw2.compute_swarm_r2_weights("SWARM-R2-A1-01", panel, {})
    _, w_c1, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-A1-01", panel, {"ablation_mode": "c1_no_peer"}
    )
    _, w_c2, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-A1-01", panel, {"ablation_mode": "c2_flip_dir"}
    )
    # Never more than one leg active at a time, and |w| <= 0.50
    assert np.all(np.sum(np.abs(w_base) > 0.0, axis=1) <= 1)
    assert float(np.max(np.abs(w_base))) <= 0.50 + 1e-12
    assert np.any(w_base != 0.0)
    # C2 flips direction on identical active bars
    np.testing.assert_array_equal(w_c2, -w_base)
    # C1 fires on identical decision dates (same active bar mask)
    np.testing.assert_array_equal(np.any(w_c1 != 0.0, axis=1), np.any(w_base != 0.0, axis=1))


def test_r2_market_key_routing():
    for name in sw2.SWARM_R2_CATALOG:
        spec = {"strategy": name, "stage": "L3_fast", "window": [T0, T0 + 100 * HOUR_MS]}
        k = market_key(spec)
        assert k[3] is True   # in CATALOG
        assert k[7] is True   # extended
        assert k[8] is True   # swarm
        if name in sw2.SWARM_R2_NEEDS_24_CONTEXT:
            assert k[4] is True


@pytest.mark.skipif(
    not (os.getenv("REF") and os.getenv("QUANT_EXOGENOUS_ROOT")),
    reason="requires frozen DEV panel and sealed S2",
)
def test_r2_real_panel_prefix_truncation_2025_01_01():
    """Verify exact 0-diff prefix causality at 2025-01-01 UTC on the sealed frozen 1h panel."""
    cut_ms = 1735689600000  # 2025-01-01T00:00:00Z
    panel_full = reference_panel(
        Path(os.environ["REF"]),
        MAJORS_3,
        (1640995200000, ACTIVE_DEV_END_MS),
        False,
        extended=True,
        swarm=True,
    )
    panel_pref = panel_full.loc[panel_full["decision_ms"] < cut_ms].copy()
    for name in (
        *sw2.SWARM_R2_RESERVE_SLEEVES,
        *sw2.SWARM_R2_NEW_SLEEVES,
        *sw2.SWARM_R2_SURGICAL,
    ):
        _, w_full, _, _ = sw2.compute_swarm_r2_weights(name, panel_full, {})
        c_pref, w_pref, _, _ = sw2.compute_swarm_r2_weights(name, panel_pref, {})
        n_pref = len(c_pref.decision_ms)
        np.testing.assert_array_equal(
            w_full[:n_pref], w_pref, err_msg=f"Prefix causality mismatch for {name}"
        )
