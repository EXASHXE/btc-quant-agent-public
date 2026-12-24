"""Step 0 audit defect closure tests for Astra QA P2.1, P2.2, and P2.3."""

from __future__ import annotations

import numpy as np
import pytest
from quant_research.studio.compute.r7_ledger import (
    append_r7_record,
    exogenous_data_sha256,
    validate_r7_record,
)
from quant_research.studio.data.exogenous import HOUR_MS
from quant_research.studio.sdk import exits
from quant_research.studio.sdk import swarm_r1 as sw1
from quant_research.studio.sdk import swarm_r2 as sw2

from .test_swarm_r1 import _synthetic_swarm_panel
from .test_swarm_r2 import _synthetic_r2_s2_data

# =============================================================================
# P2.1 — Fail-closed on inactive invvol knobs in fixed-weight portfolio mode
# =============================================================================


@pytest.mark.parametrize(
    "bad_knob",
    [
        {"gross_scale": 1.4},
        {"deadband_abs": 0.01},
        {"deadband_rel": 0.25},
        {"weighting": "fixed", "gross_scale": 0.8},
        {"weighting": "fixed", "deadband_abs": 0.0},
        {"weighting": "fixed", "deadband_rel": 0.0},
    ],
)
def test_p2_1_fixed_portfolio_rejects_inactive_invvol_knobs(bad_knob):
    params = {
        "components": [{"strategy": "SWARM-R2-N2-01", "weight": 0.5, "params": {}}],
        **bad_knob,
    }
    with pytest.raises(ValueError, match="inactive invvol"):
        sw2.normalize_swarm_r2_params("SWARM_R2_PORT_CUSTOM", params)


def test_p2_1_fixed_defaults_and_invvol_nondefaults_allowed():
    # Default canonical fixed params (0-diff compatibility with R2 ledger rows)
    fixed_ok = sw2.normalize_swarm_r2_params(
        "SWARM_R2_PORT_CUSTOM",
        {
            "components": [{"strategy": "SWARM-R2-N2-01", "weight": 1.0, "params": {}}],
            "weighting": "fixed",
            "gross_scale": 1.0,
            "deadband_abs": 0.005,
            "deadband_rel": 0.10,
        },
        for_ledger=True,
    )
    assert fixed_ok["weighting"] == "fixed"

    # Non-default gross_scale/deadbands ARE accepted in invvol mode
    invvol_ok = sw2.normalize_swarm_r2_params(
        "SWARM_R2_PORT_CUSTOM",
        {
            "components": [{"strategy": "SWARM-R2-N2-01", "weight": 1.0, "params": {}}],
            "weighting": "invvol",
            "gross_scale": 1.4,
            "deadband_abs": 0.01,
            "deadband_rel": 0.20,
        },
        for_ledger=True,
    )
    assert invvol_ok["gross_scale"] == 1.4

    # invvol with non-NONE a1_04_mode fails closed during normalization
    with pytest.raises(ValueError, match="a1_04_mode requires weighting='fixed'"):
        sw2.normalize_swarm_r2_params(
            "SWARM_R2_PORT_CUSTOM",
            {
                "components": [{"strategy": "SWARM-R2-N2-01", "weight": 1.0, "params": {}}],
                "weighting": "invvol",
                "a1_04_mode": "LIVE",
            },
        )


# =============================================================================
# P2.2 — Fail-closed absent legs & exogenous_data SHA-256 provenance binding
# =============================================================================


def test_p2_2_absent_symbol_fails_closed_no_silent_renormalization():
    panel_eth_only = _synthetic_swarm_panel(("ETHUSDT",), n_hours=400, seed=11)
    sp = sw1.build_swarm_causal_panel(panel_eth_only)
    c = sp.base
    zeros = np.zeros_like(c.close, dtype=bool)
    vol = np.full_like(c.close, 0.03, dtype="float64")

    with pytest.raises(ValueError, match="absent from panel"):
        sw2.simulate_r2_directional(c, vol, zeros, zeros, ("ETHUSDT", "SOLUSDT"))

    with pytest.raises(ValueError, match="absent from panel"):
        sw2.compute_r2_n1_01_weights(sp)

    with pytest.raises(ValueError, match="absent from panel"):
        sw2.compute_r2_n2_01_weights(sp, symbols=("ETHUSDT", "SOLUSDT"))

    with pytest.raises(ValueError, match="absent from panel"):
        sw2.compute_r2_n2_02_weights(sp, symbols=("ETHUSDT", "SOLUSDT"))

    with pytest.raises(ValueError, match="at least one symbol"):
        sw2.simulate_r2_directional(c, vol, zeros, zeros, ())


def test_p2_2_r7_ledger_binds_exogenous_data_sha256(tmp_path):
    s2_a = _synthetic_r2_s2_data(n_days=60)
    s2_b = {k: v.copy() for k, v in s2_a.items()}
    s2_b["vix"].loc[0, "value"] = float(s2_b["vix"].loc[0, "value"]) + 1.0

    sha_a = exogenous_data_sha256(s2_a)
    sha_b = exogenous_data_sha256(s2_b)
    assert len(sha_a) == 64 and sha_a != sha_b

    base = {
        "strategy": "SWARM-R2-N3-01",
        "scope": "FULL",
        "stage": "L3_fast",
        "git_head": "a" * 40,
        "dirty_patch_sha256": None,
        "plan_sha256": "b" * 64,
    }
    row_no_exog = validate_r7_record(dict(base, params={}))
    assert "exogenous_data_sha256" not in row_no_exog

    row_a = append_r7_record(tmp_path / "r7.jsonl", dict(base, params={"exogenous_data": s2_a}))
    row_b = append_r7_record(tmp_path / "r7.jsonl", dict(base, params={"exogenous_data": s2_b}))

    assert row_a["exogenous_data_sha256"] == sha_a
    assert row_b["exogenous_data_sha256"] == sha_b
    assert "exogenous_data" not in row_a["params"]
    assert row_a["normalized_config_key"] != row_b["normalized_config_key"]
    assert row_a["normalized_config_key"] != row_no_exog["normalized_config_key"]

    # Re-validating serialized JSONL row preserves exogenous_data_sha256 and normalized_config_key
    assert validate_r7_record(row_a) == row_a

    # Tampering with exogenous_data_sha256 fails closed
    with pytest.raises(ValueError, match="normalized_config_key"):
        validate_r7_record(dict(row_a, exogenous_data_sha256=sha_b))
    with pytest.raises(ValueError, match="exogenous_data_sha256 mismatch"):
        validate_r7_record(
            dict(base, params={"exogenous_data": s2_a}, exogenous_data_sha256=sha_b)
        )

    # Nested component exogenous_data inside portfolio is also bound
    port_rec = dict(
        base,
        strategy="SWARM_R2_PORT_CUSTOM",
        params={
            "components": [
                {"strategy": "SWARM-R2-N3-01", "weight": 1.0, "params": {"exogenous_data": s2_a}}
            ]
        },
    )
    port_row = validate_r7_record(port_rec)
    assert len(port_row["exogenous_data_sha256"]) == 64
    assert "exogenous_data" not in port_row["params"]["components"][0]["params"]


# =============================================================================
# P2.3 — Unified exit clock semantics (BAR_COUNT vs ELAPSED_MS) & untradable rows
# =============================================================================


def test_p2_3_time_stop_clock_mode_validation_fail_closed():
    # BAR_COUNT rejects ms args
    with pytest.raises(ValueError, match="BAR_COUNT"):
        exits.TimeStopExit(max_hold_bars=10, max_hold_ms=10 * HOUR_MS)
    # ELAPSED_MS rejects bar args and FREEZE_CLOCK
    with pytest.raises(ValueError, match="ELAPSED_MS"):
        exits.TimeStopExit(
            clock_mode=exits.ExitClockMode.ELAPSED_MS,
            max_hold_ms=10 * HOUR_MS,
            max_hold_bars=10,
        )
    with pytest.raises(ValueError, match="FREEZE_CLOCK"):
        exits.TimeStopExit(
            clock_mode=exits.ExitClockMode.ELAPSED_MS,
            max_hold_ms=10 * HOUR_MS,
            untradable_policy=exits.UntradableRowPolicy.FREEZE_CLOCK,
        )
    # ELAPSED_MS requires snapshot.elapsed_ms
    rule = exits.TimeStopExit(
        clock_mode=exits.ExitClockMode.ELAPSED_MS,
        max_hold_ms=10 * HOUR_MS,
    )
    snap_no_ms = exits.PositionSnapshot(
        symbol="ETHUSDT",
        side=1,
        entry_price=100.0,
        current_price=101.0,
        best_price=101.0,
        bars_held=10,
        daily_vol=0.02,
    )
    with pytest.raises(ValueError, match="elapsed_ms"):
        rule.evaluate(snap_no_ms)


def test_p2_3_elapsed_ms_and_untradable_deferred_exit_flush():
    entry_ms = 1_700_000_000_000
    clock = exits.ExitClockState(entry_ms=entry_ms)
    # Advance across a 3h gap with only 1 panel row (bars_held=1, elapsed_ms=3h)
    clock = clock.advance(
        entry_ms + 3 * HOUR_MS,
        exit_tradable=False,
        untradable_policy=exits.UntradableRowPolicy.COUNT_AND_DEFER,
    )
    assert clock.bars_held == 1 and clock.elapsed_ms == 3 * HOUR_MS

    bar_rule = exits.TimeStopExit(max_hold_bars=3, clock_mode=exits.ExitClockMode.BAR_COUNT)
    ms_rule = exits.TimeStopExit(
        max_hold_ms=3 * HOUR_MS, clock_mode=exits.ExitClockMode.ELAPSED_MS
    )

    snap_untrad = exits.PositionSnapshot(
        symbol="SOLUSDT",
        side=-1,
        entry_price=100.0,
        current_price=98.0,
        best_price=98.0,
        bars_held=clock.bars_held,
        elapsed_ms=clock.elapsed_ms,
        daily_vol=0.03,
        exit_tradable=False,
    )
    # Under BAR_COUNT (1 < 3): not expired -> pending_exit=False
    d_bar = bar_rule.evaluate(snap_untrad)
    assert d_bar.action == exits.ExitAction.HOLD and d_bar.pending_exit is False
    # Under ELAPSED_MS (3h >= 3h) on untradable bar: HOLD + pending_exit=True (deferred)
    d_ms = ms_rule.evaluate(snap_untrad)
    assert d_ms.action == exits.ExitAction.HOLD
    assert d_ms.pending_exit is True
    assert d_ms.reason == "untradable_deferred_exit"

    # Composed overlay on next tradable bar flushes the pending exit immediately
    snap_next = exits.PositionSnapshot(
        symbol="SOLUSDT",
        side=-1,
        entry_price=100.0,
        current_price=97.0,
        best_price=97.0,
        bars_held=2,
        elapsed_ms=4 * HOUR_MS,
        daily_vol=0.03,
        exit_tradable=True,
        pending_exit=d_ms.pending_exit,
    )
    d_flush = exits.compose_exit_overlays([exits.LetRunExit(min_mfe_vol=0.5), ms_rule], snap_next)
    assert d_flush.action == exits.ExitAction.EXIT
    assert d_flush.pending_exit is False

    # FREEZE_CLOCK does not increment bars_held on untradable rows
    frozen = exits.ExitClockState(entry_ms=entry_ms).advance(
        entry_ms + HOUR_MS,
        exit_tradable=False,
        untradable_policy=exits.UntradableRowPolicy.FREEZE_CLOCK,
    )
    assert frozen.bars_held == 0 and frozen.elapsed_ms == HOUR_MS
