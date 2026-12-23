import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages/quant_research/src"))
from quant_research.step4.lanes.common import l3_simulator as engine
from quant_research.step4.workbench import (
    CausalPanel,
    ComposableStrategySpec,
    WeightStrategy,
    run_e2e,
    run_preflight_checks,
    run_variant_sweep,
)
from quant_research.step4.workbench.hygiene import (
    FIELDS,
    daily_returns,
    moving_block_bootstrap,
    save_checkpoint,
    weekly_returns,
)

S = "BTCUSDT"
T = 1672531200000
F = 300000
END = T + 3 * 86400000


def raw():
    t = np.arange(T, END, F)
    x = 100 + np.sin(np.arange(len(t)) * 0.04) * 5
    return pd.DataFrame(
        {
            "open_ms": t,
            "close_ms": t + F,
            "available_ms": t + F,
            "open": x,
            "close": x,
            "high": x + 0.1,
            "low": x - 0.1,
            "volume": 1000.0,
        }
    )


@pytest.mark.parametrize(
    "clock,direction,horizon,entry,mode,exit_name,size",
    [
        ("15m", "long", "6h", "breakout", "static", "fixed_horizon", "fixed_r"),
        ("1h", "short", "12h", "pullback", "rolling_quantile", "trend_invalidation", "vol_target"),
        (
            "4h",
            "both",
            "7d",
            "reacceleration",
            "regime_conditioned",
            "dynamic_protection",
            "quality_weighted",
        ),
    ],
)
def test_loop(tmp_path, clock, direction, horizon, entry, mode, exit_name, size):
    frames = {S: raw()}
    panel = CausalPanel.from_frames(frames, clock, (T, END), cache_dir=tmp_path)
    assert panel.execution[S]["next_5m_open"][0] == frames[S].open.iloc[1]
    assert not panel.decision[S]["close"].flags.writeable
    spec = ComposableStrategySpec(
        direction, clock, horizon, entry, mode, exit_name, size, lookback=3
    )
    path = tmp_path / "registry"
    rows = run_variant_sweep(
        spec, {"risk_fraction": [0.1, 0.2]}, panel=panel, capitals=[300], registry_path=path
    )
    assert len(rows) == 2 and all(
        set(json.loads(line)) == FIELDS for line in path.read_text().splitlines()
    )
    result = run_e2e(
        spec,
        "l3_full",
        panel=panel,
        inputs={
            "raw_5m_perp_by_symbol": frames,
            "raw_5m_mark_by_symbol": frames,
            "funding_by_symbol": {},
        },
        capitals=[300],
        cost_bps=[8, 12],
        adverse_funding_mults=[1, 3],
    )
    assert set(result["accounts"]["300"]) >= {"E", "G", "O", "X", "12bp-1x", "8bp-3x"}
    json.dumps(result, allow_nan=False)


def test_gate(tmp_path):
    df = raw()
    df.loc[0, "available_ms"] = T + 5000000
    p = CausalPanel.from_frames({S: df}, "1h", (T, END))
    assert np.isnan(p.decision[S]["close"][1])
    leaked = WeightStrategy(lambda d: {S: np.nan_to_num(np.roll(d[S]["close"], -1))})
    with pytest.raises(ValueError, match="PIT"):
        run_preflight_checks(leaked, p)
    good = WeightStrategy(lambda d: {S: np.ones(len(d[S]["close"]))})
    with pytest.raises(ValueError, match="PIT"):
        run_preflight_checks(
            good, p, panel_probe=lambda _, source: {S: source.execution[S]["next_5m_vol"]}
        )
    with pytest.raises(ValueError, match="omitted"):
        run_preflight_checks(good, p, sparse_schedule=[])
    with pytest.raises(ValueError, match="scope|DEV"):
        run_preflight_checks(good, replace(p, window=(T, 1777593600000)))
    save_checkpoint(tmp_path / "cache", {"capital": 300}, 1)
    with pytest.raises(ValueError, match="stale"):
        run_preflight_checks(good, p, checkpoint=tmp_path / "cache", binding={"capital": 500})


def test_views_and_releases():
    df = raw()
    df.loc[0, "available_ms"] = T + 10 * F
    frames = {S: df}
    inputs = {"raw_5m_perp_by_symbol": frames, "raw_5m_mark_by_symbol": frames}
    tape = engine.prepare_market_tape(**inputs)
    seen = []

    def policy(v, s, m):
        a = v.bars_5m[S]
        if len(a):
            assert a.close.iloc[-1] == v.reference_prices[S]
            a.iloc[-1, a.columns.get_loc("close")] = -1
            assert v.bars_5m[S].close.iloc[-1] > 0
        seen.append(v.decision_ms)
        return []

    for _ in range(2):
        res = engine.simulate_v2_replay(
            engine.V2ReplayConfig("a", "b", "ECONOMIC", 500, T, END),
            **inputs,
            prepared_tape=tape,
            decide=policy,
            funding_by_symbol={},
            decision_timestamps_ms=[T + 10 * F],
        )
        assert len(res.risk_5m) == len(df)
    assert len(seen) == 2
    journal = engine._CashJournal()
    events = [(10, 1.0), (None, 7.0), (3, -0.1), (4, 4.0)]
    for event in events:
        journal.append(event)
    for t in (10, 3, 5):
        assert journal.released(t) == sum(v for r, v in events if r is not None and r <= t)
        assert journal.withheld(t) == sum(v for r, v in events if v > 0 and (r is None or r > t))


def test_intervals():
    end = 1775001600000
    for start, n in ((1640995200000, 1551), (1704067200000, 821)):
        daily = daily_returns(
            pd.DataFrame({"close_ms": np.arange(start, end, 3600000) + 3600000, "bar_pct": 1.0})
        )
        assert len(daily) == n and daily.iloc[-1] == 24
        assert (weekly_returns(daily).index.weekday == 0).all()
    x = moving_block_bootstrap([np.ones((3, 2)), np.zeros((3, 2))])
    assert (x == 0.5).all()


def test_system_probe_and_refit():
    from quant_research.step4.workbench import SystemStrategy

    frames = {S: raw()}
    p = CausalPanel.from_frames(frames, "1h", (T, END))
    inputs = {
        "raw_5m_perp_by_symbol": frames,
        "raw_5m_mark_by_symbol": frames,
        "funding_by_symbol": {},
    }
    spec = SystemStrategy(
        lambda v, s, m: [], refit=lambda v, s: engine.ModelRef("id", "v", T, T, T, T, T, T, "hash")
    )
    out = run_e2e(spec, "preflight", panel=p, inputs=inputs)
    assert out["replay_probe"]["sampled_decisions"] == 72
    bad = replace(spec, refit=lambda v, s: engine.ModelRef("id", "v", T, T, END, T, T, T, "hash"))
    with pytest.raises(ValueError, match="invalid refit"):
        run_e2e(bad, "preflight", panel=p, inputs=inputs)


def test_non_monotonic_release_and_duplicate():
    x = raw().iloc[:4].copy()
    x.loc[0, "available_ms"] = T + 4 * F
    _, index, _ = engine._index_raw_5m_table(pd.concat([x, x.iloc[[1]]]), label=S)
    assert index.price(T + F) is None
    assert index.price(T + 4 * F) == x.close.iloc[3]
    assert index.get(T + F)["_is_duplicate"]
    with pytest.raises(ValueError):
        index.columns["close"][0] = 0
