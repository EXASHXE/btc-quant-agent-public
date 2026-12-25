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
    _drawdown,
    anchored_clusters,
    block_indices,
    bootstrap,
    cluster_floor,
    common_calendar,
    daily_statistics,
    evaluate_gates,
    has_open_position_gap,
    trade_diagnostics,
)


def panel(values, *, portfolio=False, gap=None, start=0):
    dates = tuple(range(start, start + len(values) * DAY, DAY))
    valid = tuple(i != gap for i in range(len(values)))
    return DailyPanel(
        dates,
        valid,
        tuple(values),
        valid,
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
    assert not dict(gate([-20.01, 22] * 200).checks)["mdd"]
    assert dict(gate([-20.0, 22] * 200).checks)["mdd"]
    x = panel([0.1] * 400)
    stress = evaluate_gates(
        x, track="A", s2=x, s5=panel([0.0] * 400), discrete=info, replicates=100
    )
    assert not stress.passed and not dict(stress.checks)["s5"]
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


def test_drift07_cluster_ratio_and_panel_intervals():
    rows = []
    totals = np.zeros(400)
    counts = np.zeros(400, dtype=int)
    daily = np.zeros(400)
    for i, trade in enumerate(trades(80)):
        day = i * 5
        count = 1 + i % 3
        total = 2.32 if i % 2 == 0 else -2.0
        totals[day], counts[day] = total, count
        for j in range(count):
            # Some fills land on the next day, but the entire cluster belongs to its anchor.
            entry = day * DAY + j * 15 * HOUR
            daily[entry // DAY] += total / count
            rows.append(
                SimpleNamespace(
                    entry_open_ms=entry,
                    net_r=total / count,
                    symbol=trade.symbol,
                    event_id=f"{i}-{j}",
                )
            )
    x = panel(daily)
    info = trade_diagnostics(rows)
    assert info.cluster_anchor_days == x.calendar_date[::5]
    np.testing.assert_allclose(info.cluster_net_r, totals[::5])
    assert info.cluster_counts == tuple(counts[::5])
    result = evaluate_gates(x, track="A", s2=x, s5=x, discrete=info, replicates=1000)
    stats = dict(result.diagnostics)
    daily_stats = dict(evaluate_gates(x, replicates=1000).diagnostics)
    for block in (14, 7, 28):
        idx = np.vstack(list(block_indices(x.calendar_date, block, 1000)))
        ratios = totals[idx].sum(axis=1) / counts[idx].sum(axis=1)
        means = daily[idx].mean(axis=1)
        for key, q in (("lb80", 0.10), ("ci80_hi", 0.90), ("ci95_lo", 0.025), ("ci95_hi", 0.975)):
            assert stats[f"{key}_{block}"] == pytest.approx(np.quantile(ratios, q, method="linear"))
            assert daily_stats[f"{key}_{block}"] == pytest.approx(
                np.quantile(means, q, method="linear")
            )
        assert stats[f"undefined_frac_{block}"] == 0
        if block == 14:
            assert stats["lb80_14"] < 0 < np.quantile(ratios, 0.20)
            assert abs(stats["lb80_14"] - daily_stats["lb80_14"]) > 0.0001
    assert not dict(result.checks)["bootstrap"]
    assert bootstrap(x, replicates=1000)["mean"] == daily_stats["lb80_14"]


def test_drift07_undefined_ratio_and_excluded_anchors():
    rows = trades(3)
    for trade, day in zip(rows, (0, 35, 70), strict=True):
        trade.entry_open_ms = day * DAY
    info = trade_diagnostics(rows)
    x = panel([0.1] * 140)
    result = evaluate_gates(x, track="A", s2=x, s5=x, discrete=info, replicates=1000)
    stats = dict(result.diagnostics)
    assert stats["undefined_frac_14"] == 0.026
    assert stats["lb80_14"] > 0 and not dict(result.checks)["bootstrap"]
    sparse = evaluate_gates(
        x, track="A", s2=x, s5=x, discrete=trade_diagnostics(rows[:1]), replicates=1000
    )
    assert dict(sparse.diagnostics)["lb80_14"] == -np.inf

    full = panel([0.1] * 400)
    legacy = replace(
        trade_diagnostics(trades(80)), cluster_anchor_days=(), cluster_net_r=(), cluster_counts=()
    )
    result = evaluate_gates(full, track="A", s2=full, s5=full, discrete=legacy)
    assert not result.passed and not dict(result.checks)["cluster_calendar_valid"]
    for other in (panel([0.1] * 400, gap=5), panel([0.1] * 399, start=DAY)):
        result = evaluate_gates(
            full, track="A", s2=other, s5=full, discrete=trade_diagnostics(trades(80))
        )
        assert not result.passed and not dict(result.checks)["cluster_calendar_valid"]


def test_drift07_track_b_synchronized_contribution_quantiles():
    p = panel([-1.0, 1.2] * 40, portfolio=True)
    b = panel([0.5, 0.1] * 40)
    pb = panel([-0.25, 0.65] * 40, portfolio=True)
    values = np.full(80, 10.0)
    values[::2] = np.linspace(-1, 1, 40) + 0.22
    contribution = panel(values, portfolio=True)
    result = evaluate_gates(
        b,
        track="B",
        s2=b,
        primary=p,
        paired=pb,
        contribution=contribution,
        discrete=trade_diagnostics(trades(60)),
        replicates=1000,
    )
    stats = dict(result.diagnostics)
    assert stats["drawdown_days"] == stats["drawdown_episodes"] == 40
    idx = np.vstack(list(block_indices(p.calendar_date, 14, 1000)))
    mask = idx % 2 == 0
    samples = np.sum(values[idx] * mask, axis=1) / mask.sum(axis=1)
    for key, q in (("lb80", 0.10), ("ci80_hi", 0.90), ("ci95_lo", 0.025), ("ci95_hi", 0.975)):
        assert stats[f"contribution_{key}_14"] == pytest.approx(np.quantile(samples, q))
    assert stats["contribution_lb80_14"] < 0 < np.quantile(samples, 0.20)
    assert not dict(result.checks)["bootstrap"]


def test_drift09_segmented_drawdown_and_paired_bootstrap():
    x = panel([5, -3, 999, -4, 1], gap=2)
    dates, (values,) = common_calendar(x)
    assert _drawdown(values).tolist() == [0, 3, 7, 6]
    assert _drawdown(values, dates).tolist() == [0, 3, 4, 3]
    stats = daily_statistics(x)
    assert stats["mdd_r"] == 4 and stats["calmar_r"] == 365 * values.mean() / 4
    p = panel([-1, -2, 0, -3, -1], gap=2, portfolio=True)
    pb = panel([1] * 5, portfolio=True)
    assert bootstrap(p, paired=pb, replicates=100)["mdd_delta"] == -4
    result = evaluate_gates(
        x,
        track="B",
        s2=x,
        primary=p,
        paired=pb,
        contribution=pb,
        discrete=trade_diagnostics(trades(60)),
        replicates=100,
    )
    stats = dict(result.diagnostics)
    assert stats["mdd_r"] == 4
    assert stats["drawdown_days"] == 4 and stats["drawdown_episodes"] == 2
    assert stats["calmar_p"] == 365 * (-7 / 4) / 4


def test_drift09_open_valuation_gap_fails_each_track_within_window_only():
    x = panel([0.1] * 400, gap=1)
    active = replace(x, active_exposure=(True,) * 400)
    assert not has_open_position_gap(x)
    assert has_open_position_gap(x, active)
    assert not has_open_position_gap(active, panel([0.1] * 10, start=2 * DAY))
    info = trade_diagnostics(trades(80))
    assert evaluate_gates(x, track="A", s2=x, s5=x, discrete=info, replicates=100).passed
    p = replace(x, risk_basis=RiskBasis.PORTFOLIO)
    results = (
        evaluate_gates(x, track="A", s2=active, s5=x, discrete=info),
        evaluate_gates(
            x,
            track="B",
            s2=x,
            primary=p,
            paired=p,
            contribution=replace(active, risk_basis=RiskBasis.PORTFOLIO),
            discrete=info,
        ),
        evaluate_gates(
            active,
            track="L2",
            mu_l1=0.1,
            unchanged=True,
            discrete=replace(info, symbols=frozenset({"LINKUSDT"})),
        ),
    )
    for result in results:
        assert not result.passed and not dict(result.checks)["open_position_gap_free"]
        assert dict(result.diagnostics)["inconclusive_open_position_gap"] == 1.0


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
