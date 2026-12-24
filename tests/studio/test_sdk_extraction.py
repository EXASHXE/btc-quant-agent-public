"""Offline tests for H1: Studio SDK surgical extraction (primitives, exits, registry/plugins)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from quant_research.studio.data import MAJORS_3
from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS, HOUR_MS
from quant_research.studio.engine.evaluate import STAGES, evaluate, market_key
from quant_research.studio.sdk import (
    batch1_abc,
    exits,
    primitives,
    swarm_r1,
    swarm_r2,
    swarm_r2b,
)
from quant_research.studio.sdk import (
    reference as ref_mod,
)
from quant_research.studio.sdk.registry import StrategyRegistration, StrategyRegistry


def test_primitive_aliases_delegate_to_shared_module() -> None:
    assert batch1_abc._shift is primitives.shift
    assert batch1_abc._rolling_mean is primitives.rolling_mean
    assert batch1_abc._rolling_std is primitives.rolling_std
    assert batch1_abc._rolling_sum is primitives.rolling_sum
    assert batch1_abc._rolling_max is primitives.rolling_max
    assert batch1_abc._rolling_min is primitives.rolling_min

    assert swarm_r1._rolling_median is primitives.rolling_median
    assert swarm_r1._mask_daily_gaps is primitives.mask_daily_gaps
    assert swarm_r1.compute_distinct_daily_sma is primitives.distinct_daily_sma
    assert swarm_r1.compute_distinct_daily_return is primitives.distinct_daily_return
    assert swarm_r1.compute_distinct_daily_sum is primitives.distinct_daily_sum

    assert swarm_r2.compute_distinct_daily_diff is primitives.distinct_daily_diff
    assert swarm_r2._apply_settlement_delay is primitives.apply_settlement_delay
    assert swarm_r2._align_delayed_s2 is primitives.align_delayed_s2


def test_primitives_exact_numerical_equivalence() -> None:
    rng = np.random.default_rng(42)
    x = rng.normal(100.0, 5.0, size=(60, 3))
    x[5, 1] = np.nan
    x[20:23, 2] = np.nan

    # Shift equivalence
    legacy_shift = np.full_like(x, np.nan, dtype="float64")
    legacy_shift[4:] = x[:-4]
    np.testing.assert_array_equal(primitives.shift(x, 4), legacy_shift)
    np.testing.assert_array_equal(primitives.shift(x, 0), x)

    # Rolling operators equivalence
    df = pd.DataFrame(x)
    np.testing.assert_array_equal(
        primitives.rolling_mean(x, 7, 4), df.rolling(7, min_periods=4).mean().to_numpy("float64")
    )
    np.testing.assert_array_equal(
        primitives.rolling_std(x, 7, 4), df.rolling(7, min_periods=4).std().to_numpy("float64")
    )
    np.testing.assert_array_equal(
        primitives.rolling_sum(x, 7, 4), df.rolling(7, min_periods=4).sum().to_numpy("float64")
    )
    np.testing.assert_array_equal(
        primitives.rolling_max(x, 7, 4), df.rolling(7, min_periods=4).max().to_numpy("float64")
    )
    np.testing.assert_array_equal(
        primitives.rolling_min(x, 7, 4), df.rolling(7, min_periods=4).min().to_numpy("float64")
    )
    np.testing.assert_array_equal(
        primitives.rolling_median(x, 7, 4), df.rolling(7, min_periods=4).median().to_numpy("float64")
    )

    # Distinct daily operators + gap mask equivalence
    vals = np.array([10.0, 11.0, 12.0, np.nan, 14.0, 15.0, 16.0, 18.0], dtype="float64")
    base_ms = 1_700_000_000_000
    # Insert a 10-day gap before index 6 (> 120h max_gap_hours)
    avail = np.array(
        [base_ms + i * 24 * HOUR_MS for i in range(6)]
        + [base_ms + 16 * 24 * HOUR_MS, base_ms + 17 * 24 * HOUR_MS],
        dtype=np.int64,
    )
    sma = primitives.distinct_daily_sma(vals, 2, available_ms=avail, max_gap_hours=120.0)
    assert np.isnan(sma[0])
    assert sma[1] == 10.5
    assert sma[2] == 11.5
    assert np.isnan(sma[3]) and np.isnan(sma[4])
    assert sma[5] == 14.5
    assert np.isnan(sma[6])  # crosses release gap
    assert sma[7] == 17.0

    ret = primitives.distinct_daily_return(vals, 2, available_ms=avail, max_gap_hours=120.0)
    assert ret[2] == pytest.approx(12.0 / 10.0 - 1.0)
    assert np.isnan(ret[6]) and np.isnan(ret[7])

    s_out = primitives.distinct_daily_sum(vals, 2, available_ms=avail, max_gap_hours=120.0)
    assert s_out[1] == 21.0
    assert np.isnan(s_out[6])
    assert s_out[7] == 34.0

    diff_out = primitives.distinct_daily_diff(vals, 2, available_ms=avail, max_gap_hours=120.0)
    assert diff_out[2] == 2.0
    assert np.isnan(diff_out[6]) and np.isnan(diff_out[7])

    # Settlement delay + ACTIVE_DEV_END_MS filter
    delayed = primitives.apply_settlement_delay(avail, 6.0)
    np.testing.assert_array_equal(delayed, avail + 6 * HOUR_MS)
    dec_ms = np.array([base_ms + 30 * HOUR_MS, base_ms + 60 * HOUR_MS], dtype=np.int64)
    al_vals, _, al_mask = primitives.align_delayed_s2(
        dec_ms, delayed, vals, max_staleness_hours=72.0
    )
    assert np.all(al_mask)
    np.testing.assert_array_equal(al_vals, np.array([11.0, 12.0]))

    # Observations on/after ACTIVE_DEV_END_MS are dropped fail-closed
    future_avail = np.array([ACTIVE_DEV_END_MS, ACTIVE_DEV_END_MS + HOUR_MS], dtype=np.int64)
    fv, _, fm = primitives.align_delayed_s2(
        np.array([ACTIVE_DEV_END_MS - HOUR_MS], dtype=np.int64),
        future_avail,
        np.array([1.0, 2.0]),
        max_staleness_hours=72.0,
    )
    assert np.isnan(fv[0]) and not fm[0]


def test_exits_overlays_and_composition() -> None:
    snap_open = exits.PositionSnapshot(
        symbol="BTCUSDT",
        side=1,
        entry_price=100.0,
        current_price=104.0,
        best_price=104.0,
        bars_held=10,
        daily_vol=0.02,
        exit_tradable=True,
    )
    assert exits.LetRunExit(min_mfe_vol=1.5).evaluate(snap_open).action == exits.ExitAction.LET_RUN
    assert exits.TimeStopExit(max_hold_bars=24).evaluate(snap_open).action == exits.ExitAction.HOLD
    assert exits.TimeStopExit(max_hold_bars=10).evaluate(snap_open).action == exits.ExitAction.EXIT

    ratchet = exits.MfeRatchetStop(mfe_arm_vol=1.5, lock_trail_vol=1.0, base_trail_vol=3.0)
    d_arm = ratchet.evaluate(snap_open)
    assert d_arm.action == exits.ExitAction.PROTECT
    assert d_arm.mfe_armed is True
    assert d_arm.stop_price == pytest.approx(104.0 * (1.0 - 0.02))

    snap_pullback = exits.PositionSnapshot(
        symbol="BTCUSDT",
        side=1,
        entry_price=100.0,
        current_price=101.5,
        best_price=104.0,
        bars_held=12,
        daily_vol=0.02,
        exit_tradable=True,
        mfe_armed=True,
    )
    assert ratchet.evaluate(snap_pullback).action == exits.ExitAction.EXIT
    assert exits.VolTrailStop(trail_vol=1.0).evaluate(snap_pullback).action == exits.ExitAction.EXIT

    # Untradable bar holds safely
    snap_blocked = exits.PositionSnapshot(
        symbol="BTCUSDT",
        side=-1,
        entry_price=100.0,
        current_price=95.0,
        best_price=95.0,
        bars_held=999,
        daily_vol=0.02,
        exit_tradable=False,
    )
    assert exits.TimeStopExit(max_hold_bars=10).evaluate(snap_blocked).action == exits.ExitAction.HOLD
    assert exits.VolTrailStop(trail_vol=0.5).evaluate(snap_blocked).action == exits.ExitAction.HOLD

    # Custom TRIM overlay verifies ExitRule protocol and EXIT > TRIM > PROTECT > LET_RUN > HOLD
    class _TrimRule:
        def evaluate(self, snapshot: exits.PositionSnapshot) -> exits.ExitDecision:
            return exits.ExitDecision(
                exits.ExitAction.TRIM, reason="trim_half", trim_fraction=0.5
            )

    assert isinstance(_TrimRule(), exits.ExitRule)
    composed_trim = exits.compose_exit_overlays(
        [exits.LetRunExit(min_mfe_vol=1.0), ratchet, _TrimRule()], snap_open
    )
    assert composed_trim.action == exits.ExitAction.TRIM
    assert composed_trim.trim_fraction == 0.5
    assert composed_trim.mfe_armed is True

    composed_exit = exits.compose_exit_overlays(
        [exits.LetRunExit(min_mfe_vol=1.0), _TrimRule(), exits.TimeStopExit(max_hold_bars=5, block_same_bar_reentry=True)],
        snap_open,
    )
    assert composed_exit.action == exits.ExitAction.EXIT
    assert composed_exit.block_same_bar_reentry is True


def test_exits_causal_prefix_truncation() -> None:
    prices_a = [100.0, 101.0, 103.5, 102.0, 101.2, 99.0, 97.0, 120.0, 130.0]
    prices_b = [100.0, 101.0, 103.5, 102.0, 101.2, 99.0, 80.0, 40.0, 10.0]
    overlays = [
        exits.LetRunExit(min_mfe_vol=1.0),
        exits.MfeRatchetStop(mfe_arm_vol=1.5, lock_trail_vol=1.0, base_trail_vol=3.0),
        exits.VolTrailStop(trail_vol=2.5),
        exits.TimeStopExit(max_hold_bars=6),
    ]

    def _trace(prices: list[float], cutoff: int) -> list[exits.ExitDecision]:
        best = prices[0]
        armed = False
        out: list[exits.ExitDecision] = []
        for idx, px in enumerate(prices[:cutoff]):
            best = max(best, px)
            snap = exits.PositionSnapshot(
                symbol="ETHUSDT",
                side=1,
                entry_price=prices[0],
                current_price=px,
                best_price=best,
                bars_held=idx,
                daily_vol=0.02,
            )
            dec = exits.compose_exit_overlays(overlays, snap)
            armed = armed or dec.mfe_armed
            out.append(dec)
        return out

    assert _trace(prices_a, 6) == _trace(prices_b, 6)


def test_registry_builtins_and_fail_closed_duplicates() -> None:
    names = ref_mod.REGISTRY.names()
    assert names == ref_mod.CATALOG
    assert names[:6] == ref_mod.PACK2_CATALOG
    assert names[6:15] == batch1_abc.BATCH1_ABC_CATALOG
    for fam_cat in (
        swarm_r1.SWARM_R1_CATALOG,
        swarm_r2.SWARM_R2_CATALOG,
        swarm_r2b.SWARM_R2B_CATALOG,
    ):
        for strat in fam_cat:
            assert ref_mod.REGISTRY.contains(strat)

    reg = StrategyRegistry()
    sample = StrategyRegistration(
        name="TEST_DUP",
        builder=lambda name, panel, window, capital, params, *, symbols=None: {},
        family="test",
    )
    reg.register(sample)
    with pytest.raises(ValueError, match="duplicate"):
        reg.register(sample)
    with pytest.raises(ValueError, match="non-empty"):
        reg.register(StrategyRegistration(name="  ", builder=sample.builder, family="test"))


def test_market_key_exact_regression_all_strategies() -> None:
    window = [1_700_000_000_000, 1_700_086_400_000]
    builtins = (
        *ref_mod.PACK2_CATALOG,
        *batch1_abc.BATCH1_ABC_CATALOG,
        *swarm_r1.SWARM_R1_CATALOG,
        *swarm_r2.SWARM_R2_CATALOG,
        *swarm_r2b.SWARM_R2B_CATALOG,
    )
    for name in (*ref_mod.CATALOG, "template", "CUSTOM_B1"):
        for stage in (STAGES[0], STAGES[2]):
            spec = {"strategy": name, "window": window, "stage": stage, "symbols": list(MAJORS_3)}
            if name in builtins or name in ("template", "CUSTOM_B1"):
                is_swarm = (
                    name in swarm_r1.SWARM_R1_CATALOG
                    or name in swarm_r2.SWARM_R2_CATALOG
                    or name in swarm_r2b.SWARM_R2B_CATALOG
                )
                expected = (
                    tuple(spec.get("symbols", MAJORS_3)),
                    tuple(spec["window"]),
                    spec.get("clock", "1h"),
                    name in ref_mod.CATALOG,
                    name.endswith("B1")
                    or name in batch1_abc.BATCH1_ABC_ROTATION
                    or name in swarm_r1.SWARM_R1_NEEDS_24_CONTEXT
                    or name in swarm_r2.SWARM_R2_NEEDS_24_CONTEXT
                    or name in swarm_r2b.SWARM_R2B_NEEDS_24_CONTEXT,
                    spec["stage"] in STAGES[2:],
                    tuple(spec.get("feeds", ())),
                    name in batch1_abc.BATCH1_ABC_CATALOG or is_swarm,
                    is_swarm,
                )
            else:
                reg = ref_mod.REGISTRY.get(name)
                expected = (
                    tuple(spec.get("symbols", MAJORS_3)),
                    tuple(spec["window"]),
                    spec.get("clock", "1h"),
                    True,
                    name.endswith("B1") or reg.needs_24_context,
                    spec["stage"] in STAGES[2:],
                    tuple(spec.get("feeds", ())),
                    reg.extended_panel,
                    reg.swarm_panel,
                )
            assert market_key(spec) == expected


def test_dynamic_plugin_discovery_without_editing_evaluate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin_file = tmp_path / "dummy_alpha.py"
    plugin_name = "PLUGIN_DUMMY_ALPHA"
    plugin_file.write_text(
        "\n".join(
            [
                "from quant_research.studio.sdk.registry import StrategyRegistration",
                "",
                "def _build(name, panel, window, capital, params, *, symbols=None):",
                "    return {",
                "        'decide': lambda view, state, model_ref: [],",
                "        'safety_decide': lambda view, state: [],",
                "        'decision_timestamps_ms': list(window),",
                "        'plugin_marker': name,",
                "    }",
                "",
                "def register(registry):",
                "    registry.register(",
                "        StrategyRegistration(",
                f"            name={plugin_name!r},",
                "            builder=_build,",
                "            family='test_plugin',",
                "            needs_24_context=True,",
                "            extended_panel=True,",
                "            swarm_panel=True,",
                "        )",
                "    )",
                "",
            ]
        ),
        encoding="utf-8",
    )

    saved_entries = dict(ref_mod.REGISTRY._entries)
    saved_loaded = set(ref_mod.REGISTRY._loaded_plugins)
    try:
        loaded = ref_mod.REGISTRY.discover_plugins(path=tmp_path)
        assert loaded == ["dummy_alpha"]
        # Repeated discovery is idempotent
        assert ref_mod.REGISTRY.discover_plugins(path=tmp_path) == []
        assert ref_mod.REGISTRY.contains(plugin_name)

        window = [1_700_000_000_000, 1_700_086_400_000]
        spec = {"strategy": plugin_name, "window": window, "stage": "L3_fast"}
        mk = market_key(spec)
        assert mk[3] is True  # registered
        assert mk[4] is True  # needs_24_context
        assert mk[7] is True  # extended_panel
        assert mk[8] is True  # swarm_panel

        captured: dict[str, object] = {}

        def _fake_replay(tape, policy, run_id, cap, **kw):
            captured["policy"] = policy
            dummy = SimpleNamespace(
                summary={"net_pnl_usdt": 0.0},
                verdict="PASS",
                replay_valid=True,
                positions_end=pd.DataFrame(),
                violations=pd.DataFrame(),
                reconciliation={},
            )
            return {"E": dummy}, {}, {"E": {}}

        monkeypatch.setattr("quant_research.studio.engine.evaluate.replay", _fake_replay)
        monkeypatch.setattr(
            "quant_research.studio.engine.evaluate.statistics",
            lambda res, trials: {},
        )
        out = evaluate(spec, (object(), object()), tmp_path / "out")
        assert "E" in out["accounts"]
        assert captured["policy"]["plugin_marker"] == plugin_name
    finally:
        ref_mod.REGISTRY._entries = saved_entries
        ref_mod.REGISTRY._loaded_plugins = saved_loaded
