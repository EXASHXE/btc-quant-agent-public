"""Offline causality, parity, fail-closed, and R7 ledger tests for S-PACK-1 plugins."""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pytest
from quant_research.studio.compute.r7_ledger import append_r7_record, validate_r7_record
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS, HOUR_MS
from quant_research.studio.data.market import reference_panel
from quant_research.studio.engine.evaluate import market_key
from quant_research.studio.sdk import reference as ref_mod
from quant_research.studio.sdk import swarm_r1 as sw1
from quant_research.studio.sdk import swarm_r2 as sw2
from quant_research.studio.sdk.plugins.spack1_crisis import (
    SPACK1_CRISIS_CATALOG,
    build_spack1_crisis_policy,
    compute_spack1_crisis_weights,
    normalize_spack1_crisis_params,
)
from quant_research.studio.sdk.plugins.spack1_microstructure import (
    SPACK1_MICRO_CATALOG,
    build_spack1_micro_policy,
    compute_spack1_micro_weights,
    normalize_spack1_micro_params,
    simulate_plugin_directional,
)
from quant_research.studio.sdk.plugins.spack1_trend import (
    SPACK1_TREND_CATALOG,
    build_spack1_trend_policy,
    compute_spack1_trend_weights,
    normalize_spack1_trend_params,
)

from .test_swarm_r1 import T0, _synthetic_swarm_panel
from .test_swarm_r2 import _synthetic_r2_s2_data

ALL_SPACK1_PLUGINS = (
    *SPACK1_MICRO_CATALOG,
    *SPACK1_CRISIS_CATALOG,
    *SPACK1_TREND_CATALOG,
)


def test_spack1_plugins_auto_discovered_in_registry_and_catalog():
    for name in ALL_SPACK1_PLUGINS:
        assert ref_mod.REGISTRY.contains(name)
        assert name in ref_mod.CATALOG
        mk = market_key({"strategy": name, "window": [T0, T0 + 100 * HOUR_MS], "stage": "L3_fast"})
        assert mk[3] is True  # registered
        assert mk[7] is True  # extended
        assert mk[8] is True  # swarm


@pytest.mark.parametrize("name", ALL_SPACK1_PLUGINS)
def test_spack1_fail_closed_params_and_r7_ledger(name, tmp_path):
    s2 = _synthetic_r2_s2_data()
    if name in SPACK1_MICRO_CATALOG:
        norm = normalize_spack1_micro_params
    elif name in SPACK1_CRISIS_CATALOG:
        norm = normalize_spack1_crisis_params
    else:
        norm = normalize_spack1_trend_params

    with pytest.raises(ValueError, match="Unknown"):
        norm(name, {"bogus_key": 1})

    if name in SPACK1_CRISIS_CATALOG:
        with pytest.raises(ValueError, match="lock_trail_vol"):
            norm(name, {"lock_trail_vol": 3.0, "trail_vol_mult": 2.2})

    opts = norm(name, {}, for_ledger=True)
    assert norm(name, json.loads(json.dumps(opts)), for_ledger=True) == opts

    rec = {
        "strategy": name,
        "scope": "FULL",
        "stage": "L3_fast",
        "params": {"exogenous_data": s2} if name in SPACK1_TREND_CATALOG else {},
        "git_head": "a" * 40,
        "dirty_patch_sha256": None,
        "plan_sha256": "b" * 64,
    }
    row = append_r7_record(tmp_path / "sp1_r7.jsonl", rec)
    assert row["params"] == row["normalized_params"]
    assert validate_r7_record(row)["normalized_config_key"] == row["normalized_config_key"]
    if name in SPACK1_TREND_CATALOG:
        assert len(row["exogenous_data_sha256"]) == 64


@pytest.mark.parametrize("name", ALL_SPACK1_PLUGINS)
def test_spack1_prefix_causality_and_poison_immunity(name):
    panel_full = _synthetic_swarm_panel(MAJORS_3, n_hours=1500, seed=411)
    panel_poison = _synthetic_swarm_panel(
        MAJORS_3, n_hours=1500, seed=411, include_poison_future=True
    )
    cut_ms = T0 + 1000 * HOUR_MS
    panel_pref = panel_full.loc[panel_full["decision_ms"] < cut_ms].copy()
    s2 = _synthetic_r2_s2_data()

    if name in SPACK1_MICRO_CATALOG:
        fn, params = compute_spack1_micro_weights, {}
    elif name in SPACK1_CRISIS_CATALOG:
        fn, params = compute_spack1_crisis_weights, {}
    else:
        fn, params = compute_spack1_trend_weights, {"exogenous_data": s2}

    _, w_full, _, _ = fn(name, panel_full, params)
    _, w_poison, _, _ = fn(name, panel_poison, params)
    c_pref, w_pref, _, _ = fn(name, panel_pref, params)

    np.testing.assert_array_equal(w_full, w_poison)
    np.testing.assert_array_equal(w_full[: len(c_pref.decision_ms)], w_pref)


def test_spack1_zero_diff_legacy_ablation_parity():
    """Verify plugin switches reproduce legacy R1/R2 baselines bit-for-bit."""
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=1400, seed=512)
    s2 = _synthetic_r2_s2_data()

    # N202 with use_liq_floor=False == legacy SWARM-R2-N2-02
    _, w_leg_202, _, _ = sw2.compute_swarm_r2_weights(
        "SWARM-R2-N2-02", panel, {"symbols_subset": ["ETHUSDT", "SOLUSDT"]}
    )
    _, w_plg_202, _, _ = compute_spack1_micro_weights(
        "SPACK1-B3-N202-LIQ", panel, {"use_liq_floor": False}
    )
    np.testing.assert_array_equal(w_leg_202, w_plg_202)

    # N201 with require_trending_regime=False, use_liq_floor=False, hold=48, 3-maj == legacy SWARM-R2-N2-01
    _, w_leg_201, _, _ = sw2.compute_swarm_r2_weights("SWARM-R2-N2-01", panel, {})
    _, w_plg_201, _, _ = compute_spack1_micro_weights(
        "SPACK1-B3-N201-REG",
        panel,
        {
            "require_trending_regime": False,
            "use_liq_floor": False,
            "hold_hours": 48,
            "symbols_subset": list(MAJORS_3),
        },
    )
    np.testing.assert_array_equal(w_leg_201, w_plg_201)

    # R2N101 with exit_mode="let_run" == legacy SWARM-R2-N1-01
    _, w_leg_101, _, _ = sw2.compute_swarm_r2_weights("SWARM-R2-N1-01", panel, {})
    _, w_plg_101, _, _ = compute_spack1_crisis_weights(
        "SPACK1-B2-R2N101-MFE", panel, {"exit_mode": "let_run"}
    )
    np.testing.assert_array_equal(w_leg_101, w_plg_101)

    # Track C host SYSA1_N301 with all switches off == legacy SWARM_R1_SYS_A1_N3_01
    _, w_leg_b1, _, _ = sw1.compute_swarm_r1_weights(
        "SWARM_R1_SYS_A1_N3_01", panel, {"exogenous_data": s2}
    )
    _, w_plg_b1, _, _ = compute_spack1_trend_weights(
        "SPACK1-B1-TREND-ABL", panel, {"exogenous_data": s2}
    )
    np.testing.assert_array_equal(w_leg_b1, w_plg_b1)


def test_spack1_fail_closed_absent_symbol_and_universe_mismatch():
    panel_eth = _synthetic_swarm_panel(("ETHUSDT",), n_hours=400, seed=613)
    with pytest.raises(ValueError, match="absent from panel"):
        compute_spack1_micro_weights("SPACK1-B3-N202-LIQ", panel_eth, {})
    with pytest.raises(ValueError, match="absent from panel"):
        compute_spack1_crisis_weights("SPACK1-B2-R2N101-MFE", panel_eth, {})
    with pytest.raises(ValueError, match="absent from panel"):
        compute_spack1_trend_weights("SPACK1-B1-DUAL-CORE", panel_eth, {})

    panel_full = _synthetic_swarm_panel(MAJORS_3, n_hours=1200, seed=614)
    # Admitting only BTCUSDT when plugin declares ETH/SOL (even if all signals are zero) must fail
    with pytest.raises(ValueError, match="outside execution universe"):
        build_spack1_micro_policy(
            "SPACK1-B3-N201-REG",
            panel_full,
            {"rv_rel_min": 1e9},
            symbols=("BTCUSDT",),
        )
    with pytest.raises(ValueError, match="outside execution universe"):
        build_spack1_micro_policy(
            "SPACK1-B3-N202-LIQ",
            panel_full,
            {"qflow_shock_min": 1e9},
            symbols=("BTCUSDT",),
        )
    with pytest.raises(ValueError, match="outside execution universe"):
        build_spack1_crisis_policy(
            "SPACK1-B2-R2N101-MFE",
            panel_full,
            {"rsj_min": 1e9, "dn_rat_min": 1e9},
            symbols=("BTCUSDT",),
        )
    with pytest.raises(ValueError, match="outside execution universe"):
        build_spack1_trend_policy(
            "SPACK1-B1-DUAL-CORE",
            panel_full,
            {},
            symbols=("BTCUSDT", "ETHUSDT"),
        )


def test_spack1_upfront_universe_check_runs_before_compute(monkeypatch):
    import quant_research.studio.sdk.plugins.spack1_crisis as crisis_mod
    import quant_research.studio.sdk.plugins.spack1_microstructure as micro_mod
    import quant_research.studio.sdk.plugins.spack1_trend as trend_mod

    panel_short = _synthetic_swarm_panel(MAJORS_3, n_hours=50, seed=615)

    def _boom(*_args, **_kwargs):
        raise AssertionError("compute should not be called when declared legs miss universe")

    monkeypatch.setattr(micro_mod, "compute_spack1_micro_weights", _boom)
    monkeypatch.setattr(crisis_mod, "compute_spack1_crisis_weights", _boom)
    monkeypatch.setattr(trend_mod, "compute_spack1_trend_weights", _boom)

    with pytest.raises(ValueError, match="outside execution universe"):
        build_spack1_micro_policy("SPACK1-B3-N202-LIQ", panel_short, {}, symbols=("BTCUSDT",))
    with pytest.raises(ValueError, match="outside execution universe"):
        build_spack1_crisis_policy("SPACK1-B2-R2N101-MFE", panel_short, {}, symbols=("BTCUSDT",))
    with pytest.raises(ValueError, match="outside execution universe"):
        build_spack1_trend_policy("SPACK1-B1-TREND-ABL", panel_short, {}, symbols=("BTCUSDT",))


def test_spack1_liquidity_floor_blocks_entry_not_reversal_exit():
    panel = _synthetic_swarm_panel(("ETHUSDT",), n_hours=220, seed=616)
    c = sw1.build_swarm_causal_panel(panel).base
    t_len, n_sym = c.close.shape
    vol = np.full((t_len, n_sym), 0.02, dtype="float64")
    long_raw = np.zeros((t_len, n_sym), dtype=bool)
    short_raw = np.zeros((t_len, n_sym), dtype=bool)
    liq_ok = np.ones((t_len, n_sym), dtype=bool)

    # Bar 170: long entry allowed (liq_ok=True)
    long_raw[170, 0] = True
    # Bar 175: opposite raw short fires while liq_ok=False -> MUST flatten, MUST NOT open short
    short_raw[175, 0] = True
    liq_ok[175, 0] = False
    # Bar 180: new long raw fires while liq_ok=False -> MUST NOT open new entry
    long_raw[180, 0] = True
    liq_ok[180, 0] = False

    w = simulate_plugin_directional(
        c,
        vol,
        long_raw & liq_ok,
        short_raw & liq_ok,
        ("ETHUSDT",),
        hold_hours=48,
        target_port_vol=0.012,
        max_leg_lev=0.45,
        min_leg_lev=0.25,
        long_rev=long_raw,
        short_rev=short_raw,
        flatten_first=True,
        allow_same_bar_reentry=False,
        start_idx=168,
    )
    assert w[170, 0] > 0.0
    assert w[174, 0] > 0.0
    assert w[175, 0] == 0.0
    assert w[176, 0] == 0.0
    assert w[180, 0] == 0.0


@pytest.mark.parametrize("name", SPACK1_MICRO_CATALOG)
def test_spack1_micro_passes_ungated_reversal_signals(name, monkeypatch):
    import quant_research.studio.sdk.plugins.spack1_microstructure as micro_mod

    captured: dict[str, object] = {}
    orig = micro_mod.simulate_plugin_directional

    def _spy(c, vol, long_trig, short_trig, symbols, **kwargs):
        captured["long_trig"] = long_trig
        captured["short_trig"] = short_trig
        captured["long_rev"] = kwargs.get("long_rev")
        captured["short_rev"] = kwargs.get("short_rev")
        return orig(c, vol, long_trig, short_trig, symbols, **kwargs)

    monkeypatch.setattr(micro_mod, "simulate_plugin_directional", _spy)
    panel = _synthetic_swarm_panel(MAJORS_3, n_hours=400, seed=617)
    # Impossible liquidity floor blocks ALL entries, while raw reversal masks must remain populated
    _, w, _, _ = compute_spack1_micro_weights(
        name,
        panel,
        {
            "use_liq_floor": True,
            "liq_168_min": 1e18,
            "liq_24_min": 1e18,
            "liq_1h_min": 1e18,
            **({"amihud_rel_max": 100.0, "qflow_shock_min": 0.0} if "N202" in name else {"rv_rel_min": 0.0, "rv_burst_max": 100.0, "p_imb_min": 0.0, "require_trending_regime": False}),
        },
    )
    assert np.all(w == 0.0)
    assert not np.any(captured["long_trig"])
    assert not np.any(captured["short_trig"])
    assert captured["long_rev"] is not None and captured["short_rev"] is not None
    assert np.any(captured["long_rev"]) or np.any(captured["short_rev"])


@pytest.mark.skipif(
    not (os.getenv("REF") and os.getenv("QUANT_EXOGENOUS_ROOT")),
    reason="requires frozen DEV panel and sealed S2",
)
def test_spack1_real_panel_prefix_truncation_2025_01_01():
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
    for name, fn in (
        ("SPACK1-B3-N202-LIQ", compute_spack1_micro_weights),
        ("SPACK1-B3-N201-REG", compute_spack1_micro_weights),
        ("SPACK1-B2-R2N101-MFE", compute_spack1_crisis_weights),
        ("SPACK1-B1-TREND-ABL", compute_spack1_trend_weights),
        ("SPACK1-B1-DUAL-CORE", compute_spack1_trend_weights),
    ):
        _, w_full, _, _ = fn(name, panel_full, {})
        c_pref, w_pref, _, _ = fn(name, panel_pref, {})
        np.testing.assert_array_equal(
            w_full[: len(c_pref.decision_ms)], w_pref, err_msg=f"Prefix mismatch for {name}"
        )
