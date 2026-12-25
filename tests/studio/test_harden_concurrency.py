"""Rejected orders, risk reporting and spawned DEV replay regression controls."""

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from quant_research.step4.lanes.common import l3_simulator as sim
from quant_research.studio.api import batch
from quant_research.studio.compute.runner import admit_job, worker_budget
from quant_research.studio.compute.store import read
from quant_research.studio.engine.replay import TABLES, Traces, prepare, replay
from quant_research.studio.sdk.causal_panel import AbcWeightPolicy, compute_invvol_weights
from quant_research.studio.sdk.reference import make_terminal_safety_decide, reference

from . import oracle
from ._synthetic import T0, _synthetic_r2_s2_data, _synthetic_swarm_panel
from .test_studio import F, H, S, T, decisions, prepared

WINDOW = (T + H, T + 40 * H)


def thin(*hours):
    kw = prepared()
    raw = kw["raw_5m_perp_by_symbol"][S].copy()
    raw.loc[raw.open_ms.isin([T + h * H + F for h in hours]), "volume"] = 0.001
    kw["raw_5m_perp_by_symbol"] = {S: raw}
    kw.pop("prepared_tape")
    kw["prepared_tape"] = sim.prepare_market_tape(
        raw_5m_perp_by_symbol={S: raw}, raw_5m_mark_by_symbol=kw["raw_5m_mark_by_symbol"]
    )
    return kw


@pytest.mark.parametrize(
    "name",
    ["SWARM_R1_SYS_A1_N3_01", "S25-03", "SPACK1-B3-N202-LIQ", "SPACK1-B2-R2N101-MFE"],
)
def test_terminal_clocks(name):
    panel = _synthetic_swarm_panel(n_hours=480)
    end = T0 + 480 * H
    params = {"exogenous_data": _synthetic_r2_s2_data()} if name in ("SWARM_R1_SYS_A1_N3_01", "S25-03") else {}
    for hours in (48, 2):
        policy = reference(name, panel, (end - hours * H, end), 5000, params)
        assert policy["decision_timestamps_ms"][-4:] == list(range(end - min(4, hours) * H, end, H))


def test_terminal_safety_after_rejected_exit():
    def decide(v, state, model):
        t = v.decision_ms
        if t not in (T + H, T + 36 * H):
            return []
        return [
            sim.TargetOrderIntent(
                str(t), str(t), S, 0.01 if t == T + H else 0.0, t, t, "test", initial_risk_usdt=2.0
            )
        ]

    policy = {
        "decide": decide,
        "safety_decide": make_terminal_safety_decide(),
        "decision_timestamps_ms": [T + H, *range(T + 36 * H, WINDOW[1], H)],
    }
    results, _, _ = replay(thin(36, 38), policy, "safety", 1000)
    for res in results.values():
        assert len(res.rejections) == 2
        assert res.fills.iloc[-1].fill_ms == T + 39 * H + F
        assert res.fills.iloc[-1].intent_id.startswith("SAFETY_TERM:")
        assert res.positions_end.empty and not res.replay_valid


@pytest.mark.parametrize("before,after", [(0.5, 0.0), (0.5, -0.4), (0.0, 0.5), (0.5, 0.25)])
def test_retry_is_hourly_and_account_local(before, after):
    panel = SimpleNamespace(
        symbols=[S],
        sym_to_idx={S: 0},
        decision_ms=T + np.arange(40) * H,
        tradable=np.ones((40, 1), bool),
    )
    weights = np.full((40, 1), before)
    weights[8:24] = after
    weights[24:] = 0
    p = AbcWeightPolicy("abc", panel, weights, np.full_like(weights, 0.02), start_ms=WINDOW[0])
    kw = thin(8, 9)
    sparse = p.decision_timestamps(*WINDOW)
    assert T + 10 * H not in sparse

    def run(clock):
        return replay(kw, {"decide": p.decide, "decision_timestamps_ms": clock}, "abc", 1000)[0]

    a, b = run(sparse), run(p.dense_decision_timestamps(*WINDOW))
    for arm, res in a.items():
        assert list(res.rejections.reasons) == ["capacity_limit_exceeded"] * 2
        assert T + 10 * H + F in res.fills.fill_ms.values
        assert res.positions_end.empty
        assert not res.replay_valid
        for table in ("fills", "intents", "attempts", "rejections", "hourly_mtm"):
            pd.testing.assert_frame_equal(
                getattr(res, table), getattr(b[arm], table), check_exact=True
            )
        assert res.summary == b[arm].summary


def test_leading_missing_returns_are_zero(monkeypatch):
    monkeypatch.setattr(pd.DataFrame, "bfill", lambda *_: pytest.fail("future price"))
    px = np.array([[np.nan], [np.nan], [5.0], [5.0], [10.0], [10.0]])
    sleeves = [np.ones_like(px), np.zeros_like(px)]
    _, alloc = compute_invvol_weights(
        SimpleNamespace(close=px), sleeves, lookback_hours=3, min_periods=2
    )
    assert (alloc[:5] == 0.5).all() and alloc[5, 0] < 0.5


def test_peak_drawdown_uses_each_slots_peak():
    trace = Traces()
    for eq, dd in [([100, 200], [20, 10]), ([150, 400], [50, 80])]:
        trace("test:X:100", pd.DataFrame({"close_equity_usdt": eq, "adverse_dd_usdt": dd}))
    assert trace.stats["X"]["max_peak_dd_pct"] == 0.25


@pytest.mark.parametrize("ref", [oracle.BASE, "13f170ffba7ce8170bf5524169278a32d56f10a3"])
@pytest.mark.parametrize("real", [False, True])
def test_exact_oracles(ref, real, monkeypatch, tmp_path):
    kw = prepare([S], WINDOW, tmp_path) if real else prepared()
    args = {"run_id": "oracle", "initial_capital_usdt": 1000}
    with monkeypatch.context() as m:
        old = oracle.pinned(m, ref)
        expected = old.run_dual_account_replay(
            **args, **decisions(old), **{k: v for k, v in kw.items() if k != "prepared_tape"}
        )
    actual = sim.run_dual_account_replay(**args, **decisions(sim), **kw)
    for account in ("economic", "execution"):
        a, b = getattr(actual, account), getattr(expected, account)
        assert a.summary == b.summary and len(a.fills) > 0
        for table in TABLES:
            pd.testing.assert_frame_equal(getattr(a, table), getattr(b, table), check_exact=True)


def test_reserve_and_budgets():
    for stage, budgets in [("L2_shift_left", [512, 768, 1024]), ("L3_fast", [896, 1152, 1536])]:
        for n, budget in zip((4, 10, 24), budgets, strict=True):
            spec = {"stage": stage, "symbols": list(range(n)), "rss_mib": 1}
            assert worker_budget(spec) == budget
            assert not admit_job(1535 + budget, 900, budget)
            assert admit_job(1536 + budget, 900, budget)
            assert not admit_job(20000, 900, budget, [budget] * 6)


@pytest.mark.filterwarnings("error::DeprecationWarning")
def test_spawn_exact_hashes(tmp_path, monkeypatch):
    from quant_research.studio.compute import runner

    monkeypatch.setenv("PYTHONWARNINGS", "error::DeprecationWarning")
    lock_dir = tmp_path / "r5_gate_lock"
    orig_gate = runner.tier2_heavy_exclusive

    def _isolated_gate(**kwargs):
        kwargs.setdefault("lock_dir", lock_dir)
        return orig_gate(**kwargs)

    monkeypatch.setattr(runner, "tier2_heavy_exclusive", _isolated_gate)
    specs = [
        {
            "stage": "L3_fast",
            "symbols": [S],
            "window": WINDOW,
            "capital": 5000,
            "params": {"lookback": 2, "hold_horizon": "6h"},
            "cost": i,
        }
        for i in range(10, 14)
    ]

    def run(workers):
        root = tmp_path / str(workers)
        status = batch(specs, root, workers=workers)
        assert status["state"] == "completed", status
        assert status["peak_workers"] == workers
        assert status["host_oom_delta"] == status["sigkill"] == 0
        metrics = [read(p) for p in root.glob("*/metrics.json")]
        assert len({m["pid"] for m in metrics}) == workers
        assert all(m["peak_mib"] > 0 for m in metrics)
        return {p.parent.name: p.read_bytes() for p in root.glob("*/result.json")}

    assert run(1) == run(4)
    assert (lock_dir / "quant_r5_heavy.lock").is_file()


def test_funding_cache_never_masks_a_gap_or_shift():
    from quant_research.studio.data.market import funding_ledger
    from quant_research.studio.engine.ledger import _FundingIndex

    from .test_studio import bars, funding

    ledger = funding_ledger(S, funding((0, 8, 24, 32)), bars(), (T, WINDOW[1]))
    for shift in (-1, 0, 1):
        index = _FundingIndex(ledger, WINDOW[1] - 1, shift)
        for h in (1, 2, 8, 9, 16, 24, 25, 32, 34, 35, 7):
            t = T + h * H
            for start in (T, T + H):
                assert index.validate_exposure_interval(
                    start, t
                ) == ledger.validate_exposure_interval(start, t)
            assert index.has_settlement(t - F, t) == bool(
                ledger.settlements_in(t - F, t, boundary_shift_ms=shift)
            )


def test_retry_survives_missing_hour():
    grid = np.delete(T + np.arange(40) * H, 9)
    panel = SimpleNamespace(
        symbols=[S], sym_to_idx={S: 0}, decision_ms=grid, tradable=np.ones((39, 1), bool)
    )
    w = np.where(grid[:, None] < T + 8 * H, 0.5, 0.0)
    p = AbcWeightPolicy("abc", panel, w, np.full_like(w, 0.02), start_ms=WINDOW[0])
    for clock in (p.decision_timestamps, p.dense_decision_timestamps):
        results, _, _ = replay(
            thin(8), {"decide": p.decide, "decision_timestamps_ms": clock(*WINDOW)}, "missing", 1000
        )
        assert results["X"].fills.iloc[-1].fill_ms == T + 10 * H + F


def test_peak_is_current_address_space(monkeypatch):
    from pathlib import Path

    from quant_research.studio.compute.runner import _peak_mib

    monkeypatch.setattr(Path, "read_text", lambda p: "VmHWM:   24576 kB\nVmRSS:   15360 kB\n")
    assert _peak_mib() == 24
