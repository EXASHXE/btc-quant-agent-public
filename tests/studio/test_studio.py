from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from quant_research.step4.lanes.common import l3_simulator as sim
from quant_research.studio.compute.runner import admit_job
from quant_research.studio.compute.store import atomic, identity, read, seal, verify
from quant_research.studio.data import market
from quant_research.studio.engine.audit import remainder
from quant_research.studio.engine.capital import DEFAULT_CAPITALS, expand
from quant_research.studio.engine.replay import TABLES, replay
from quant_research.studio.engine.screen import exposure_guard, screen
from quant_research.studio.sdk import WeightStrategy, net_sleeves
from quant_research.studio.sdk.market_rules import (
    build_approximate_market_rules,
    build_scenario_margin_schedules,
)

from . import oracle

S = "BTCUSDT"
T = 1672531200000
H = 3600000
F = 300000


def bars(count=480):
    t = T + np.arange(count) * F
    close = 43000 + 10 * np.sin(np.arange(count))
    return pd.DataFrame(
        {
            "open_ms": t,
            "close_ms": t + F,
            "available_ms": t + F,
            "open": close,
            "close": close,
            "high": close + 15,
            "low": close - 15,
            "volume": 2000.0,
            "quote_volume": 86000000.0,
        }
    )


def funding(hours=(0, 8, 16, 24, 32, 40)):
    ts = T + np.array(hours) * H
    return pd.DataFrame(
        {
            "funding_time_ms": ts,
            "available_ms": ts + 57,
            "funding_rate": 0.0001,
            "interval_hours": 8,
        }
    )


def prepared(mark=None):
    p = bars()
    m = p if mark is None else mark
    raw = {"raw_5m_perp_by_symbol": {S: p}, "raw_5m_mark_by_symbol": {S: m}}
    return dict(
        raw,
        prepared_tape=sim.prepare_market_tape(**raw),
        funding_by_symbol={S: market.funding_ledger(S, funding(), m, (T, T + 40 * H))},
        authorized_start_ms=T + H,
        authorized_end_ms=T + 40 * H,
        rule_schedule=build_approximate_market_rules([S]),
        margin_schedules=build_scenario_margin_schedules([S]),
    )


def decisions(mod):
    actions = {T + H: -0.007, T + 12 * H: -0.0035, T + 25 * H: 0.0}

    def decide(v, s, m):
        t = v.decision_ms
        return [
            mod.TargetOrderIntent(
                str(t),
                str(t),
                S,
                actions[t],
                t,
                t,
                "proof",
                reference_price=v.reference_prices[S],
                initial_risk_usdt=2.0,
            )
        ]

    return {"decide": decide, "decision_timestamps_ms": list(actions)}


@pytest.mark.parametrize(
    "shift,anomaly",
    [(100, None), (-100, None), (0, "duplicate"), (0, "missing"), (0, "liquidation"), (0, "tier")],
)
def test_pinned_intervals(monkeypatch, tmp_path, shift, anomaly):
    old = oracle.pinned(monkeypatch)
    marks = bars()
    if anomaly == "missing":
        marks = marks.drop(index=52)
    if anomaly == "duplicate":
        marks = pd.concat([marks, marks.iloc[[52]]]).sort_values("open_ms")
    if anomaly == "liquidation":
        marks.loc[52, "high"] = 200000.0
    kw = prepared(marks)
    if anomaly == "tier":
        schedule = kw["margin_schedules"][S]
        kw["margin_schedules"][S] = replace(
            schedule, tiers=(sim.MarginTierSpec(301.0, 0.1, 0.03), *schedule.tiers)
        )
    ref = old.run_attribution_bridge_replay(
        **{k: v for k, v in kw.items() if k != "prepared_tape"},
        **decisions(old),
        run_id="fshift",
        initial_capital_usdt=1000,
        funding_boundary_shift_ms=shift,
    )
    for arms in ("EX", "EGOX"):
        out = tmp_path / arms
        actual, bridge, stats = replay(
            kw, decisions(sim), "fshift", 1000, arms=arms, shift=shift, output=out
        )
        for arm, v in actual.items():
            expected = getattr(ref, "arm_" + arm)
            assert v.account_id == expected.account_id == f"fshift:{arm}:1000"
            assert len(v.fills) > 0
            assert stats[arm]["rows"] == len(expected.risk_5m)
            for name in TABLES:
                other = getattr(expected, name)
                got = (
                    pd.read_parquet(out / f"{arm}_{name}.parquet")
                    if name == "risk_5m"
                    else getattr(v, name)
                )
                pd.testing.assert_frame_equal(got, other, rtol=0, atol=1e-11)
            for k, val in expected.summary.items():
                if isinstance(val, float):
                    assert v.summary[k] == pytest.approx(val, abs=1e-11, rel=0, nan_ok=True)
                else:
                    assert v.summary[k] == val
        if bridge:
            assert bridge["total_usdt"] == pytest.approx(ref.total_usdt, rel=0, abs=1e-11)


@pytest.mark.parametrize(
    "change",
    [
        {"end_ms": 1777593600001},
        {"end_ms": 1775001600001},
        {"symbols": ["ETHUSDT"]},
        {"cache_key": "other"},
    ],
)
def test_denial(tmp_path, monkeypatch, change):
    meta = {"start_ms": T, "end_ms": T + H, "symbols": [S], "cache_key": "k"}
    meta.update(change)
    monkeypatch.setattr(market, "file_hash", lambda p: pytest.fail("hashed before admission"))
    with pytest.raises(ValueError):
        market.payload(tmp_path, "test", meta, [S], (T, T + H), "k", "x")


def test_funding(tmp_path):
    raw = funding((0, 8, 24, 32))
    span = (T, T + 40 * H)
    assert oracle.missing([0, 8, 24, 32], 8) == [16]
    ledger = market.funding_ledger(S, raw, bars(), span)
    assert not ledger.validate_exposure_interval(T + H, T + 25 * H)[0]
    assert list(ledger.df.available_ms) == list(raw.available_ms)
    direct = market._cached(tmp_path, S, span, "funding", lambda: raw)
    cached = market._cached(tmp_path, S, span, "funding", lambda: pytest.fail("raw reread"))
    for frame in (direct, cached):
        assert market.funding_ledger(S, frame, bars(), span).event_ids == ledger.event_ids
    with pytest.raises(ValueError):
        market.funding_ledger(S, raw.drop(columns="interval_hours"), bars(), span)
    changed = funding()
    changed.loc[1:2, "interval_hours"] = 2
    assert not market.funding_ledger(S, changed, bars(), span).validate_exposure_interval(
        T + H, T + 20 * H
    )[0]


def test_screen_pit():
    t = np.arange(13) * 168 * H
    assert oracle.spells([(0, -1), (t[3], 0), (t[4], -0.1)]) == (-1.1, 0)
    assert exposure_guard(t, [-1] * 13, [True] * 13) == "expired_without_flat"
    for residual in (-411.7332, -178.6504):
        assert exposure_guard(t[:3], [residual, 0, 0], [True, False, False]) == "terminal_residual"
        assert (
            exposure_guard(t[:3], [residual, 0, 0], [True, False, False], t[2] - 1)
            == "unresolved_delisting"
        )
    raw = bars()
    raw["next_5m_vol"] = 6030.7
    raw["fill_price"] = 1.0
    _, tape, _ = sim._index_raw_5m_table(raw, label="control")
    assert tape.price(T + H) > 0
    from quant_research.studio.engine.tape import _VisibleBars

    raw["_clock_valid"] = True
    assert not {"next_5m_vol", "fill_price"} & set(_VisibleBars(raw, True).visible(T + H))


def test_exit():
    rule = build_approximate_market_rules([S]).rule_at(S, T)
    for qty in ("-0.007", "-0.003", "0.003"):
        assert remainder(float(qty), 0.5, 43000, 1, rule) == oracle.half(qty, "0.001", 100, 43000)
    with pytest.raises(ValueError, match="infeasible"):
        remainder(-0.007, 0.5, 43000, 0.001, rule)


def test_search_admission():
    a = {
        "strategy": "SPACK2-PORTFOLIO",
        "params": {"keep_rank_k": None, "avoid_squeeze_prem_thresh": -0.0005},
    }
    b = dict(a, params={"keep_rank_k": None, "avoid_squeeze_prem_thresh": None})
    prov = {"data": "fixture"}
    assert identity(a, prov)["trial_id"] != identity(b, prov)["trial_id"]
    assert identity(dict(a, capital=500), prov)["trial_id"] == identity(a, prov)["trial_id"]
    assert not admit_job(2048, 900, 3600)
    assert not admit_job(2800, 900, 700, [700])
    assert admit_job(4096, 900, 700)


def test_tiers_and_netting():
    from quant_research.studio.data.panel import MarketPanel

    p = MarketPanel.from_frames({S: bars()}, window=(T, T + 40 * H))
    long = WeightStrategy(lambda d: {S: np.full(len(d[S]["close"]), 0.4)})
    short = WeightStrategy(lambda d: {S: np.full(len(d[S]["close"]), -0.4)})
    net = net_sleeves((1.0, long), (1.0, short))
    report = screen(p, net, "L2_shift_left")
    assert report["net"] == report["turnover"] == 0.0
    assert set(report["executability"]) == {"500", "1000", "5000"}
    kw = prepared()
    for spec in expand([{"stage": "L3_fast"}]):
        res, _, _ = replay(kw, decisions(sim), "tiers", spec["capital"])
        assert all(a.reconciliation["reconciled"] for a in res.values())
    assert tuple(x["capital"] for x in expand([{"stage": "L3_audit"}])) == DEFAULT_CAPITALS
    assert len(list(expand([{"stage": "L3_fast", "capital": 500}]))) == 1


def test_stress_binding(tmp_path):
    from quant_research.studio.engine.evaluate import evaluate

    tape = prepared()
    from quant_research.studio.data.panel import MarketPanel

    panel = MarketPanel.from_frames({S: bars()}, window=(T + H, T + 40 * H))
    spec = {
        "stage": "L3_audit",
        "params": {"lookback": 2, "hold_horizon": "6h"},
        "capital": 1000,
        "window": [T + H, T + 40 * H],
    }
    ids = identity(spec, {"data": "fixture"})
    for arm in ("E", "X"):
        out = tmp_path / arm
        stress = dict(spec, stress_arm=arm, cost=15)
        result = evaluate(stress, (panel, tape), out)
        seal(out, stress, ids, result)
        assert len(verify(out, stress, ids)["artifacts"]) == 11
        assert (out / f"{arm}_settlements.parquet").exists()
    out = tmp_path / "base"
    result = evaluate(spec, (panel, tape), out)
    seal(out, spec, ids, result)
    verify(out, spec, ids)
    for change in ("pnl", "bridge", "fills"):
        doc = read(out / "result.json")
        if change == "pnl":
            doc["result"]["accounts"]["E"]["summary"]["net_pnl_usdt"] += 100
        elif change == "bridge":
            del doc["result"]["bridge"]
        else:
            del doc["artifacts"]["X_fills.parquet"]
        atomic(out / "result.json", doc)
        with pytest.raises(ValueError):
            verify(out, spec, ids)
        seal(out, spec, ids, result)
    (out / "X_fills.parquet").unlink()
    with pytest.raises((ValueError, OSError)):
        verify(out, spec, ids)


def test_netted_fills():
    from quant_research.step4.workbench.sdk import adapt_to_v2_policy
    from quant_research.studio.data.panel import MarketPanel

    p = MarketPanel.from_frames({S: bars()}, window=(T + H, T + 40 * H))
    combined = net_sleeves(
        (1.0, WeightStrategy(lambda d: {S: np.full(len(p.decision_ms), 0.5)})),
        (1.0, WeightStrategy(lambda d: {S: np.full(len(p.decision_ms), -0.2)})),
    )
    decide, safety = adapt_to_v2_policy(combined, p)
    out, _, _ = replay(
        prepared(),
        {"decide": decide, "safety_decide": safety, "decision_timestamps_ms": p.decision_ms},
        "net",
        1000,
    )
    for account in out.values():
        assert account.reconciliation["reconciled"]
        assert account.positions_end.empty
        assert account.fills.fill_ms.is_unique
        assert 0 < account.fills.post_fill_units.iloc[0] < 0.008


def test_resume_integrity(monkeypatch, tmp_path):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from quant_research.studio import api
    from quant_research.studio.compute import runner
    from quant_research.studio.data.panel import MarketPanel

    panel = MarketPanel.from_frames({S: bars()}, window=(T + H, T + 40 * H))
    monkeypatch.setattr(
        runner, "tier2_heavy_exclusive", lambda **kw: nullcontext(SimpleNamespace(max_workers=1))
    )
    monkeypatch.setattr(runner, "market", lambda *args: (panel, None))
    monkeypatch.setattr(runner, "memory", lambda: (4096, 1000))
    spec = {"stage": "L2_shift_left", "window": [T + H, T + 40 * H], "symbols": [S]}
    source = tmp_path / "source"
    assert api.submit(spec, source)["state"] == "completed"
    snapshot = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
    assert api.resume(source, tmp_path / "another")["reused"] == 1
    assert all(p.read_bytes() == b for p, b in snapshot.items())
    assert api.replay(source)["verified"] == 1
    path = next(source.glob("*/result.json"))
    doc = read(path)
    doc["result"]["net"] = 100
    atomic(path, doc)
    assert api.resume(source, tmp_path / "bad")["state"] == "failed"
    with pytest.raises(ValueError):
        api.replay(source)


def test_sdk_sweep_features():
    from quant_research.step4.workbench.composable import weights
    from quant_research.studio.data.panel import MarketPanel
    from quant_research.studio.sdk import ComposableStrategy

    p = MarketPanel.from_frames({S: bars()}, window=(T, T + 40 * H))

    def check(symbol, features):
        assert symbol == S
        assert not any(k.startswith(("fill_", "next_5m_")) for k in features)
        with pytest.raises(ValueError):
            features["close"][0] = 1
        return np.ones(len(features["close"]), dtype=bool)

    base = ComposableStrategy(universe=check, lookback=4, hold_horizon="6h")
    x = weights(base, p.decision)
    assert len(x[S]) == len(p.decision_ms)
    assert screen(p, base, "L1_vector")["observations"] > 0
    assert len(list(expand([{"stage": "L3_fast"}], [500]))) == 1
