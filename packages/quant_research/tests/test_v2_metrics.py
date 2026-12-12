"""Synthetic panel qualification and append-only ledger tests."""

import json
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from quant_research._common import DAY, HOUR, SYMBOLS, ResearchError
from quant_research.v2 import ledger
from quant_research.v2.contracts import DailyPanel, RiskBasis
from quant_research.v2.metrics import (
    anchored_clusters,
    block_indices,
    bootstrap,
    cluster_floor,
    common_calendar,
    daily_statistics,
    evaluate_gates,
    trade_diagnostics,
)


def panel(values, *, portfolio=False, gap=None, start=0):
    dates = tuple(range(start, start + len(values) * DAY, DAY))
    valid = tuple(i != gap for i in range(len(values)))
    return DailyPanel(
        dates,
        valid,
        tuple(values),
        (True,) * len(values),
        tuple("" if v else "GAP" for v in valid),
        RiskBasis.PORTFOLIO if portfolio else RiskBasis.UNIT,
    )


def trades(n=90, *, net_r=0.1):
    return [
        SimpleNamespace(
            entry_open_ms=i * 5 * DAY, net_r=net_r, symbol=SYMBOLS[i % 3], event_id=str(i)
        )
        for i in range(n)
    ]


def test_t10_common_calendar_and_panel_only():
    x = panel([1, 2, -10, 3, 4], gap=2)
    y = panel([4, 5, 6, 7], gap=2, start=DAY)
    dates, values = common_calendar(x, y)
    assert dates.tolist() == [DAY, 4 * DAY]
    assert values.tolist() == [[2, 4], [4, 7]]
    result = evaluate_gates(x)
    assert not result.passed
    stats = dict(result.diagnostics)
    assert stats["mean"] == 2.5 and stats["mdd_r"] == 0
    assert all(stats[f"lb80_{b}"] > 0 for b in (7, 14, 28))


def test_t11_cluster_boundaries_loso_and_two_winners():
    rows = trades(6)
    for row, hour, r in zip(rows, [0, 47, 48, 72, 119, 120], [10, 1, 9, -1, 2, -3], strict=True):
        row.entry_open_ms = hour * HOUR
        row.net_r = r
    assert [[t.event_id for t in g] for g in anchored_clusters(rows)] == [
        ["0", "1"],
        ["2", "3"],
        ["4", "5"],
    ]
    info = trade_diagnostics(rows)
    assert (info.clusters, info.clusters_72h, info.clusters_120h) == (3, 2, 2)
    assert info.cl2wo == -0.5 and info.l2wo == -0.25
    assert info.loso
    rows[2].net_r = -9
    assert not trade_diagnostics(rows, f6=True).loso
    assert not trade_diagnostics(rows).loso
    assert [cluster_floor(k, "1h") for k in ("A", "B", "L2")] == [80, 60, 30]
    for frequency in ("4h", "1d"):
        assert [cluster_floor(k, frequency) for k in ("A", "B", "L2")] == [50, 45, 15]


def test_t11_equal_cluster_sums_drop_earliest_anchor_first():
    rows = trades(4)
    for row, day, net_r in zip(rows, [0, 0, 5, 10], [1, 2, 3, 4], strict=True):
        row.entry_open_ms = day * DAY
        row.net_r = net_r
    rows[0].event_id = "z"
    rows[1].event_id = "a"
    assert anchored_clusters(rows[::-1])[0] == (rows[0], rows[1])
    # Drop the 4R cluster and the earlier two-trade 3R cluster, leaving one 3R trade.
    assert trade_diagnostics(rows[::-1]).cl2wo == 3


def test_t11_synchronized_gap_bootstrap_and_k():
    x = panel([0.1, -0.2, 0.4, 1000, 0.2, -0.1, 0.1, 0.25], gap=3)
    dates, _ = common_calendar(x)
    batches = list(block_indices(dates, 14, replicates=100))
    assert max(map(len, batches)) <= 64
    idx = np.vstack(batches)
    assert (idx[:, :3] < 3).all() and (idx[:, 3:] >= 3).all()
    assert np.all(np.diff(idx[:, 3:], axis=1) % 4 == 1)
    assert np.array_equal(idx, np.vstack(list(block_indices(dates, 14, 100))))
    assert idx[0, 0] == np.random.default_rng(20261226).integers(3)
    bounds = bootstrap(x, paired=x)
    assert bounds["calmar_delta"] == bounds["mdd_delta"] == 0
    stats = daily_statistics(x, k_explore=12)
    assert stats["m_conservative"] == 13 and stats["dsr_conservative"] < stats["psr_vs_zero"]
    assert stats["mdd_r"] == pytest.approx(0.2)


def test_t11_a_and_l2_strict_boundaries():
    info = trade_diagnostics(trades(80, net_r=0.05))

    def gate(x, discrete=info, **kw):
        return evaluate_gates(
            panel(x),
            track="A",
            s2=panel([0.01] * len(x)),
            s5=panel([0.01] * len(x)),
            discrete=discrete,
            replicates=100,
            **kw,
        )

    sparse = ([0.05] + [0.0] * 9) * 80
    result = gate(sparse, regime_positivity=0, perturbation=-1)
    assert result.passed
    assert dict(result.diagnostics)["daily_mean_r"] == 0.005
    assert dict(result.diagnostics)["trade_mean_r"] == 0.05
    below = trade_diagnostics(trades(80, net_r=np.nextafter(0.05, 0)))
    assert not dict(gate(sparse, below).checks)["s1"]
    assert not dict(gate([-20.01, 22] * 4).checks)["mdd"]
    assert dict(gate([-20.0, 22] * 4).checks)["mdd"]
    x = panel([0.1] * 20)
    assert not evaluate_gates(
        x, track="A", s2=x, s5=panel([0.0] * 20), discrete=info, replicates=100
    ).passed
    threshold = panel(([0.03] + [0.0] * 19) * 15)
    args = {"track": "L2", "mu_l1": 0.1, "discrete": trade_diagnostics(trades(15))}
    assert not evaluate_gates(threshold, frequency="4h", unchanged=True, **args).passed
    link_rows = trades(15, net_r=0.03)
    for trade in link_rows:
        trade.symbol = "LINKUSDT"
    args["discrete"] = trade_diagnostics(link_rows)
    assert not evaluate_gates(threshold, unchanged=True, **args).passed
    assert not evaluate_gates(threshold, frequency="4h", **args).passed
    result = evaluate_gates(threshold, frequency="4h", unchanged=True, **args)
    assert result.passed and dict(result.diagnostics)["trade_mean_r"] == 0.03
    assert dict(result.diagnostics)["daily_mean_r"] == pytest.approx(0.0015)
    for trade in link_rows:
        trade.net_r = 0.029
    args["discrete"] = trade_diagnostics(link_rows)
    result = evaluate_gates(threshold, frequency="4h", unchanged=True, **args)
    assert not dict(result.checks)["s1"]


def test_t11_b_occupied_drawdown_and_basis():
    p = panel([-1.0, 1.2] * 40, portfolio=True)
    b = panel([0.5, 0.1] * 40)
    pb = panel([-0.25, 0.65] * 40, portfolio=True)
    contribution = panel([0.25, 0.05] * 40, portfolio=True)
    args = {
        "track": "B",
        "s2": b,
        "primary": p,
        "paired": pb,
        "contribution": contribution,
        "discrete": trade_diagnostics(trades(60)),
        "replicates": 100,
    }
    result = evaluate_gates(b, **args)
    assert result.passed and result.portfolio_basis == RiskBasis.PORTFOLIO
    assert dict(result.diagnostics)["delta_dd_contribution"] == 0.75
    for expectancy, expected in ((0.0, False), (np.nextafter(0.0, 1), True)):
        discrete = trade_diagnostics(trades(60, net_r=expectancy))
        boundary = evaluate_gates(b, **{**args, "discrete": discrete})
        assert dict(boundary.checks)["s1"] is expected
        assert dict(boundary.diagnostics)["daily_mean_r"] == 0.3
        assert dict(boundary.diagnostics)["trade_mean_r"] == expectancy
    assert not evaluate_gates(b, **{**args, "paired": p}).passed
    assert not evaluate_gates(
        b, **{**args, "contribution": replace(contribution, daily_net_r=(0.0,) * 80)}
    ).passed
    assert not dict(evaluate_gates(panel([-15.01, 16.0] * 40), **args).checks)["mdd"]
    with pytest.raises(ResearchError, match="basis"):
        evaluate_gates(contribution, **args)
    with pytest.raises(ResearchError, match="basis"):
        evaluate_gates(b, **{**args, "primary": b})


def test_t12_ledger(tmp_path):
    path = tmp_path / "synthetic.jsonl"
    row = {
        "seq": 1,
        "recorded_at_utc": "2026-12-12T00:00:00Z",
        "record_type": "EXPLORATION",
        "data_pool": "L1",
        "strategy_id": "synthetic",
        "variant_id": "x",
        "spec_hash": "a" * 64,
        "code_commit": "b" * 40,
        "m_delta": 0,
        "m_after": 0,
        "result_status": "FIXTURE",
        "evidence_path": "synthetic",
        "note": "",
    }
    assert ledger.append(path, row) == (0, 1)
    assert ledger.append(path, dict(row, seq=2, record_type="PARAM_COMPARE")) == (0, 2)
    frozen = dict(row, seq=3, record_type="FROZEN_VERIFY", m_delta=1, m_after=1)
    assert ledger.append(path, frozen) == (1, 2)
    data = path.read_bytes()
    assert json.loads(data.splitlines()[0]) == ledger.HEADER
    assert all(len(r) == 13 for r in ledger.read(path))
    for update in (
        {"seq": 5},
        {"m_after": 1},
        {"data_pool": "L4"},
        {"record_type": "PARAM_COMPARE"},
        {"extra": 1},
        {"record_type": "EXPLORATION"},
        {},
        {"record_type": "OTHER"},
    ):
        with pytest.raises(ResearchError):
            ledger.append(path, {**frozen, "seq": 4, "m_after": 2, **update})
        assert path.read_bytes() == data
