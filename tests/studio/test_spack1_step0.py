"""Step 0 audit defect closure tests for absent-symbol fail-closed & unified exit clock."""

from __future__ import annotations

import numpy as np
import pytest
from quant_research.studio.data.exogenous import HOUR_MS
from quant_research.studio.sdk import exits
from quant_research.studio.sdk.plugins.spack1_crisis import compute_spack1_crisis_weights
from quant_research.studio.sdk.plugins.spack1_microstructure import compute_spack1_micro_weights
from quant_research.studio.sdk.swarm_common import build_swarm_causal_panel
from quant_research.studio.sdk.swarm_directional import simulate_r2_directional

from ._synthetic import _synthetic_swarm_panel

# =============================================================================
# P2.2 — Fail-closed absent legs (no silent renormalization)
# =============================================================================


def test_p2_2_absent_symbol_fails_closed_no_silent_renormalization():
    panel_eth_only = _synthetic_swarm_panel(("ETHUSDT",), n_hours=400, seed=11)
    sp = build_swarm_causal_panel(panel_eth_only)
    c = sp.base
    zeros = np.zeros_like(c.close, dtype=bool)
    vol = np.full_like(c.close, 0.03, dtype="float64")

    with pytest.raises(ValueError, match="absent from panel"):
        simulate_r2_directional(c, vol, zeros, zeros, ("ETHUSDT", "SOLUSDT"))

    with pytest.raises(ValueError, match="absent from panel"):
        compute_spack1_crisis_weights("SPACK1-B2-R2N101-MFE", panel_eth_only, {})

    with pytest.raises(ValueError, match="absent from panel"):
        compute_spack1_micro_weights(
            "SPACK1-B3-N201-REG", panel_eth_only, {"symbols_subset": ["ETHUSDT", "SOLUSDT"]}
        )

    with pytest.raises(ValueError, match="absent from panel"):
        compute_spack1_micro_weights(
            "SPACK1-B3-N202-LIQ", panel_eth_only, {"symbols_subset": ["ETHUSDT", "SOLUSDT"]}
        )

    with pytest.raises(ValueError, match="at least one symbol"):
        simulate_r2_directional(c, vol, zeros, zeros, ())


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


def test_qa_fix5_exit_clock_strict_policy_validation_and_binding():
    entry_ms = 1_700_000_000_000
    clock = exits.ExitClockState(entry_ms=entry_ms)

    for bad_policy in ("FREEZE_CLOCK", "COUNT_AND_DEFER", "bogus", None, 123):
        with pytest.raises(TypeError, match="UntradableRowPolicy"):
            clock.advance(entry_ms + HOUR_MS, exit_tradable=False, untradable_policy=bad_policy)  # type: ignore[arg-type]

    count_rule = exits.TimeStopExit(
        max_hold_bars=5,
        untradable_policy=exits.UntradableRowPolicy.COUNT_AND_DEFER,
    )
    freeze_rule = exits.TimeStopExit(
        max_hold_bars=5,
        untradable_policy=exits.UntradableRowPolicy.FREEZE_CLOCK,
    )
    c_count = count_rule.advance_clock(clock, entry_ms + HOUR_MS, exit_tradable=False)
    c_freeze = freeze_rule.advance_clock(clock, entry_ms + HOUR_MS, exit_tradable=False)
    assert c_count.bars_held == 1 and c_count.elapsed_ms == HOUR_MS
    assert c_freeze.bars_held == 0 and c_freeze.elapsed_ms == HOUR_MS
