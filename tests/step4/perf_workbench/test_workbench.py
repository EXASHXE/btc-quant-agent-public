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


def test_filled_exit_policy():
    from quant_research.step4.workbench import adapt_to_v2_policy

    hour = 12 * F
    end = T + 9 * hour
    bars = raw().iloc[:108].copy()
    # Signal at 100, fill at 110. 108 is below the fill but above the signal.
    px = np.repeat([100.0, 108.0, 114.0, 115.0, 115.0, 115.0, 115.0, 115.0, 115.0], 12)
    bars["open"] = bars["close"] = px
    bars["high"] = px + 1
    bars["low"] = px - 1
    bars.loc[13, ["open", "high"]] = [110.0, 111.0]
    frames = {S: bars}
    panel = CausalPanel.from_frames(frames, "1h", (T, end))
    spec = ComposableStrategySpec(
        entry=lambda data, _: (data["decision_ms"] == T + hour).astype(float),
        risk_fraction=0.15,
        lookback=2,
        exit="dynamic_protection",
        protect=0.02,
        trailing=0.05,
    )
    rule = engine.MarketFilterRule(
        S, ".001", ".1", ".001", "1000", "100", T, end, T, "test", "test"
    )

    def replay(strategy, capital):
        decide, safety = adapt_to_v2_policy(strategy, panel)
        return engine.simulate_v2_replay(
            engine.V2ReplayConfig("test", "X", "EXECUTION", capital, T, end),
            raw_5m_perp_by_symbol=frames,
            raw_5m_mark_by_symbol=frames,
            funding_by_symbol={},
            rule_schedule=engine.MarketRuleSchedule([rule]),
            decide=decide,
            safety_decide=safety,
        )

    skipped = replay(spec, 500)
    assert skipped.attempts.reason.tolist() == ["below_min_notional"]
    assert skipped.intents.reason.tolist() == ["entry"]
    live = replay(spec, 1000)
    assert live.intents.reason.tolist() == ["entry", "trim"]
    assert live.fills.iloc[-1].dust_adjusted  # R2 closes the sub-minimum remainder.
    assert live.intents.iloc[1].decision_ms == T + 3 * hour
    assert live.intents.iloc[1].target_units == pytest.approx(0.75)
    trend = replay(replace(spec, exit="trend_invalidation"), 1000)
    assert trend.intents.reason.tolist() == ["entry", "exit"]
    assert trend.intents.iloc[1].decision_ms == T + 2 * hour
    fixed = replay(replace(spec, exit="fixed_horizon", hold_horizon="6h"), 1000)
    assert fixed.intents.iloc[1].decision_ms == T + 8 * hour

    def custom(data, i, pos, entry, best, age):
        assert len(data["close"]) == i + 1
        assert (pos, entry, age) == (1.5, 110.0, hour - F)
        return 0.0

    assert replay(replace(spec, exit=custom), 1000).intents.reason.tolist() == ["entry", "exit"]


def test_registry_vocabulary(tmp_path):
    from quant_research.step4.workbench.hygiene import append_registry
    from quant_research.step4.workbench.sdk import _registry

    path = tmp_path / "registry"
    panel = CausalPanel.from_frames({S: raw()}, "1h", (T, END))
    spec = ComposableStrategySpec(lookback=3)
    run_e2e(spec, panel=panel, registry_path=path)
    run_variant_sweep(
        spec,
        [{}],
        panel=panel,
        registry_path=path,
        registry_status="FAIL",
        failure_class="conditional",
    )
    _registry(
        path,
        spec,
        panel,
        {"l3": {"accounts": {"500": {"stress": {"verdict": "PASS", "violations": 1}}}}},
    )
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(r["status"], r["failure_class"]) for r in rows] == [
        ("INCONCLUSIVE", "none"),
        ("FAIL", "conditional"),
        ("INVALID", "engineering_invalid"),
    ]
    with pytest.raises(ValueError):
        run_e2e(spec, panel=panel, registry_status="RESEARCH_ONLY")
    with pytest.raises(ValueError):
        run_variant_sweep(spec, [{}], panel=panel, failure_class="")
    with pytest.raises(ValueError):
        append_registry(path, {**rows[0], "status": "OTHER"})
