"""Integration seams. All economic projections come from invented fixtures."""

import hashlib
import json
from dataclasses import replace
from decimal import Decimal as D
from itertools import groupby

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from quant_research._common import DAY, HOUR, ResearchError
from quant_research.r22 import lifecycle as life
from quant_research.r22 import oi_dev as oi
from quant_research.r22 import s2_integrated as job
from quant_research.r22 import s2_report as reports
from quant_research.r22 import s2_sol as sol
from quant_research.r22.s2_learned_eval import POLICIES, Account
from quant_research.r22.s2_sources import END, STEP, inspect_clock
from test_r22_oi_deleveraging import BASE_MS, _build_synthetic_tape
from test_r22_s2_learned_dev import (
    ETH,
    T,
    make_catalog,  # noqa: F401
)


def test_grants_are_separate_exact_and_one_use(monkeypatch, tmp_path):
    monkeypatch.setattr(job, "EVIDENCE", tmp_path)
    head = {"commit": "a" * 40, "tree": "b" * 40}
    monkeypatch.setattr(job, "checkout", lambda: head)
    templates = [job.proposal(k) for k in job.KEYS]
    assert len({t["output"] for t in templates}) == 6
    for t in templates:
        assert t["status"] == "NOT ISSUED"
        receipt = tmp_path / (t["run"] + ".ISSUED.json")
        for bad in (
            t,
            t | {"status": "ISSUED", "code": head | {"tree": "drift"}},
            t | {"status": "ISSUED", "plan": {}},
            t | {"status": "ISSUED", "max_attempts": True},
        ):
            receipt.write_bytes(job.canonical(bad))
            with pytest.raises(ResearchError, match="grant"):
                job.reserve(t)
        receipt.write_bytes(job.canonical(t | {"status": "ISSUED"}))
        assert job.reserve(t).exists()
        with pytest.raises(FileExistsError):
            job.reserve(t)
    assert len(templates[0]["plan"]["blocks"]) == 18
    assert len(templates[-2]["plan"]["paths"]) == 36 // 3


def test_clock_and_file_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(pq, "read_table", lambda *a, **kw: pytest.fail("access before cutoff"))
    with pytest.raises(ResearchError):
        oi.DevTapeSource().get_tape(ETH, END - STEP, END + 1)
    with pytest.raises(ValueError):
        list(job.e.source([tmp_path / "period=2026-05" / "x"], ["close_ms"]))
    f = tmp_path / "x"
    f.write_bytes(b"drift")
    with pytest.raises(ResearchError):
        inspect_clock([(f, "0" * 64)], "klines", STEP, [])


def test_mixed_quality_rejected():
    r = life.Record(
        ETH, "one", T, T, life.Observation(D("1.003")), "fixture", quality="CERTIFIED_DEV_SCENARIO"
    )
    with pytest.raises(ResearchError, match="Invalid"):
        life.replay(
            [r, replace(r, source="two", quality="SYNTHETIC")],
            lambda *_: (),
            cash=D(100),
            terms=job.b.PATHS[0].terms(D(".001")),
            execution=sol.BASE,
            funding_times=(),
            scenario=sol.PATHS[0],
        )


@pytest.mark.parametrize("bad", [D("NaN"), D("Infinity"), D("-Infinity")])
def test_sol_nonfinite(bad):
    with pytest.raises(ValueError):
        sol.Price(D(1), bad, D(1))
    rows = list(sol.fixture())
    b, term = rows[0]
    for bar in (replace(b, volume=bad), replace(b, coupon=(b.end, bad))):
        with pytest.raises(ValueError):
            sol.run([(bar, term)], sol.FADE, sol.PATHS[0])
    with pytest.raises(ValueError):
        sol.run(rows, sol.FADE, sol.PATHS[0], replace(sol.BASE, impact=bad))


def d_parquet(tmp_path, tape, monkeypatch):
    entries = []

    def write(kind, rows, market="perp"):
        file = tmp_path / market / kind / "period=2024-01" / "data.parquet"
        file.parent.mkdir(parents=True)
        pq.write_table(pa.Table.from_pylist(rows), file)
        key = {
            "venue": "binance",
            "market_type": market,
            "symbol": ETH,
            "dataset": kind,
            "frame": "settlement" if kind == "funding" else "5m",
        }
        entries.append(
            {
                "partition": key,
                "locator": [str(file)],
                "time_unit": "ms",
                "metadata": {
                    "locator_sha256s": {str(file): hashlib.sha256(file.read_bytes()).hexdigest()}
                },
            }
        )

    for kind, market, bars in (
        ("klines", "perp", tape.perp_bars),
        ("klines", "spot", tape.spot_bars),
        ("mark_klines", "perp", tape.mark_bars),
    ):
        write(
            kind,
            [
                dict(
                    open_ms=b.open_ms,
                    close_ms=b.close_ms,
                    available_ms=b.available_ms,
                    quote_volume=str(b.volume * b.close),
                    **{k: str(getattr(b, k)) for k in ("open", "high", "low", "close", "volume")},
                )
                for b in bars
            ],
            market,
        )
    write(
        "oi_metrics",
        [
            {"create_time_ms": t, "available_ms": av, "sum_open_interest": v}
            for t, v, av in tape.oi_raw
        ],
    )
    write(
        "funding",
        [
            {
                "funding_time_ms": f.time_ms,
                "available_ms": f.time_ms,
                "interval_hours": f.interval_hours,
                "funding_rate": str(f.rate),
            }
            for f in tape.funding_events
        ],
    )
    manifest = tmp_path / oi.INVENTORY
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"entries": entries}))
    monkeypatch.setattr(oi, "ROOT", tmp_path)
    monkeypatch.setitem(oi.PINS, oi.INVENTORY, hashlib.sha256(manifest.read_bytes()).hexdigest())


def d_case():
    coupon = oi.life.FundingEvent(BASE_MS + 318 * STEP + 5, D(".001"))
    return _build_synthetic_tape(shocks={313: (-0.03, -0.02, -0.003)}, funding_events=(coupon,))


def test_d_streaming_parquet_matches_one_account(tmp_path, monkeypatch):
    tape, cal = d_case()
    d_parquet(tmp_path, tape, monkeypatch)
    path = job.D_PATHS[0]
    oracle = oi.life.evaluate_oi_deleveraging(
        oi.life.InMemoryTapeSource({ETH: tape}), ETH, path, cal
    )
    assert oracle.filled_episodes and oracle.total_funding
    result = oi.account(
        oi.DevTapeSource(),
        ETH,
        path,
        oi.POLICIES[0],
        [tape.funding_events[0].time_ms],
        lambda *_: None,
        cal,
        block=18 * STEP,
    )
    assert result["nav"] == oracle.final_nav and result["episodes"] == list(oracle.episodes)
    assert result["quality"] == "CERTIFIED_DEV_SCENARIO"
    assert reports.oi_report(ETH, oi.POLICIES[0], path, result, cal)["trade_stats"]["fills"] == 1
    with pytest.raises(ResearchError, match="grid"):
        oi.account(
            oi.DevTapeSource(),
            ETH,
            replace(path, activation_ms_override=1000),
            oi.POLICIES[0],
            [],
            lambda *_: None,
            cal,
        )


def test_d_gap_stops_before_later_input():
    tape, cal = _build_synthetic_tape(
        shocks={313: (-0.03, -0.02, -0.003)}, missing_mark_indices={317}
    )

    class Limited(oi.life.InMemoryTapeSource):
        def get_tape(self, symbol, start_ms, end_ms):
            assert end_ms <= BASE_MS + 320 * STEP + 1
            return super().get_tape(symbol, start_ms, end_ms)

    result = oi.account(
        Limited({ETH: tape}),
        ETH,
        job.D_PATHS[0],
        oi.POLICIES[0],
        [],
        lambda *_: None,
        cal,
        block=21 * STEP,
    )
    assert result["unsupported"] == (BASE_MS + 318 * STEP, "EXPOSED_MISSING_MARK")
    assert result["nav"] is None and result["episodes"][0].net_pnl is None


def test_synthetic_matrix(make_catalog, tmp_path):  # noqa: F811
    groups = []
    a = job.a
    for fixture, evaluate in [
        (a.build_synthetic_eth_recovery_fixture, a.run_eth_recovery_suite),
        (a.build_synthetic_btc_retest_fixture, a.run_btc_retest_suite),
    ]:
        bundle, cfg, terms = fixture()
        suite = evaluate(bundle, terms=terms, candidate_config=cfg, retain_steps=False)
        job.canonical(suite)
        groups.extend(
            list(rows) for _, rows in groupby(reports.bar_reports(suite), lambda r: r["scenario"])
        )
    source = job.b.DevSource(make_catalog(hours=5), ETH, job.b.PATHS[0])
    result = job.b.evaluate(source, ETH, job.b.PATHS[0], (T, T + 3 * HOUR, T + 6 * HOUR))
    groups.append(list(reports.learned_reports(result)))
    streamed = job.b.evaluate(
        source,
        ETH,
        job.b.PATHS[0],
        (T, T + 3 * HOUR, T + 6 * HOUR),
        emit=lambda _, x: job.canonical(x),
    )
    assert list(reports.learned_reports(streamed)) == groups[-1]
    tape, cal = d_case()
    for path in job.D_PATHS[:2]:
        rows = []
        for policy in oi.POLICIES:
            result = oi.account(
                oi.life.InMemoryTapeSource({ETH: tape}),
                ETH,
                path,
                policy,
                [tape.funding_events[0].time_ms],
                lambda *_: None,
                cal,
                block=18 * STEP,
            )
            rows.append(reports.oi_report(ETH, policy, path, result, cal))
        groups.append(rows)
    bars = list(sol.fixture())
    for _, records in groupby(job.e.study(lambda: iter(bars)), lambda r: r[1:3]):
        groups.append(
            [
                reports.sol_report(r, bars[0][0].end - STEP, bars[-1][0].end + 1)
                for r in records
                if r[0] == "account"
            ]
        )
    assert {r["lane"] for rows in groups for r in rows} == set("ABDE")
    assert all(r["annualized"] is None for rows in groups for r in rows)
    payload = {
        "mode": "SYNTHETIC_ONLY",
        "accounts": groups,
        "comparisons": [reports.comparison(rows) for rows in groups],
    }
    (tmp_path / "synthetic.json").write_bytes(job.canonical(payload))


def test_economics_and_contamination():
    t = reports.Trade(T, 1, "fixture", D(10), D(5), D(2), HOUR, T)
    s = reports.stats([t, replace(t, pnl=D(-4))])
    assert s["profit_factor"] == D("2.5") and s["planned_expectancy_r"] == D(".6")
    assert s["filled_expectancy_r"] == D("1.5")
    row = reports.summary(
        "A",
        ETH,
        "fixture",
        [],
        T,
        T + 365 * DAY,
        D(10006),
        {},
        [t],
        0,
        0,
        0,
        0,
        0,
        {},
        flags=["capacity"],
    )
    assert reports.comparison([row])["ranks"] is None and row["annualized"] is None


def test_a_synthetic_parquet_exact_matrix(tmp_path, monkeypatch):
    tape, cal = d_case()
    d_parquet(tmp_path, tape, monkeypatch)
    monkeypatch.setattr(job, "ROOT", tmp_path)
    monkeypatch.setattr(job, "HALVES", (cal.active_start_ms, cal.end_ms))
    plan = {"blocks": list(job.bar_configs("A-ETH", "invented"))}
    groups = list(job.evaluate("A-ETH", plan, {}, lambda _, r: job.canonical(r)))
    assert len(groups) == 16 and all(len(group) == 3 for group in groups)


def test_e_paired_entrypoint(monkeypatch):
    from quant_research.r22 import s2_sol_data

    monkeypatch.setattr(s2_sol_data, "partitions", dict)
    monkeypatch.setattr(job.e, "calendar", lambda files: sol.fixture())
    monkeypatch.setattr(job.e, "BEGIN", sol.START)
    monkeypatch.setattr(job, "END", sol.START + 18 * STEP)
    groups = list(job.evaluate("E", {}, {"coverage": {}}, lambda _, row: job.canonical(row)))
    assert len(groups) == 4 and all(len(g) == 4 for g in groups)
    assert groups[0][-1]["common_origins"]["missed_count"] == 1
    assert groups[0][0]["common_origins"]["failed_count"] == 1


def test_tick_floor_margin_sensitivity():
    bars = list(sol.fixture())
    bar, _ = bars[12]
    extreme = replace(bar.perp, close=bar.perp.high)
    bars[12] = (replace(bar, perp=extreme, mark=extreme), False)
    account = sol.run(bars, "CONTINUE", sol.PATHS[0])
    report = reports.sol_report(
        ["account", "base", sol.PATHS[0], "CONTINUE", vars(account)],
        sol.START,
        sol.START + 18 * STEP,
    )
    assert report["counts"]["tick_floor"] == report["counts"]["tick_floor_over_margin"] == 1
    assert report["counts"]["infeasible"] == 1


def test_b_protection_shortfall(make_catalog):  # noqa: F811
    from quant_research.r22.s2_learned import execute, observe

    path = job.b.PATHS[0]
    source = job.b.DevSource(make_catalog(), ETH, path)
    state = observe(source, ETH, T, path, None)
    tape = source.window(ETH, T, T + job.b.HORIZON)
    rows = tuple(
        replace(row, value=replace(row.value, capacity=D(0)))
        if row.time_ms == T + 4 * 60000
        else row
        for row in tape.rows
    )
    trade = execute(state, 1, replace(tape, rows=rows))
    assert trade.intraminute_stop_triggered
    assert trade.protective_capacity_shortfall == trade.coins > 0


@pytest.mark.parametrize("prefix", [2015, 2016, 2017])
def test_d_cooldown_across_flat_flush(monkeypatch, prefix):
    tape, cal = _build_synthetic_tape(
        n_5m_bars=2400,
        shocks={
            **dict.fromkeys((2311, 2314, 2317), (-0.030, -0.020, -0.002)),
            2353: (-0.03, -0.02, -0.003),
        },
    )
    cal = replace(cal, active_start_ms=BASE_MS + (2316 + 1 - prefix) * STEP)
    source = oi.life.InMemoryTapeSource({ETH: tape})
    path, policy = job.D_PATHS[0], oi.POLICIES[0]
    oracle = oi.life.evaluate_oi_deleveraging(source, ETH, path, cal)
    steps, origins, flushes = [], [], []
    reconcile = oi.life._reconcile_postings_and_episodes

    def capture(**kwargs):
        steps.extend(kwargs["steps"])
        flushes.append(len(steps))
        return reconcile(**kwargs)

    monkeypatch.setattr(oi.life, "_reconcile_postings_and_episodes", capture)
    result = oi.account(source, ETH, path, policy, [], lambda _, s: origins.append(s), cal)
    assert steps == list(oracle.steps)
    assert origins == [s for s in oracle.signals if s.disposition == "EMIT"]
    followups = [s.decision_ms for s in oracle.signals if s.parent_episode_id]
    assert [
        i
        for i, step in enumerate(steps, 1)
        if step.record.source.startswith("BAR:") and step.record.time_ms in followups
    ] == [prefix, prefix + 3]
    assert flushes[0] == 2016
    assert result["counters"]["SUPPRESSED_COOLDOWN"] == 2
    assert result["episodes"] == list(oracle.episodes)
    assert result["episodes"][0].suppressed_children == 2
    assert result["nav"] == oracle.final_nav and oracle.total_fees > 0
    assert result["declines"] == oracle.declined_reasons
    row = reports.oi_report(ETH, policy, path, result, cal)
    without_counts = dict(
        result, episodes=[replace(e, suppressed_children=0) for e in oracle.episodes]
    )
    baseline = reports.oi_report(ETH, policy, path, without_counts, cal)
    assert row == baseline
    control = {**row, "policy": "flat", "net_return": D(0)}
    assert reports.comparison([row, control]) == reports.comparison([baseline, control])


def test_b_empty_accounts_encode_decimal_amounts():
    result = {
        "calendar": (T, T + 3 * HOUR, T + 6 * HOUR),
        "scenario": "fixture",
        "asset": ETH,
        "missing_r": None,
        "rows": [],
        "protective_shortfalls": 0,
        "accounts": {p: Account().report(T + 3 * HOUR, T + 6 * HOUR) for p in POLICIES},
    }
    rows = json.loads(job.canonical(list(reports.learned_reports(result))))
    assert {r["policy"] for r in rows} == {"cash", "rule", "matched", "learned"}
    amounts = ("fees", "impact", "funding", "capital_usdt_ms", "peak_risk")
    for row in rows:
        assert row["final_nav"] == "10000" and row["net_return"] == row["gross_reference"] == "0"
        assert row["trade_stats"]["fills"] == 0
        assert all(row[k] == "0" for k in amounts)
        assert all(row["trade_stats"][k] == "0" for k in ("net_pnl", "planned_risk", "filled_risk"))
        raw = result["accounts"][row["policy"]]
        assert all(isinstance(raw[k], D) for k in ("capital_hours", "notional_hours", "peak_risk"))


@pytest.mark.parametrize("prefix", [2015, 2016, 2017])
def test_d_stopped_parent_flushed_before_later_cooldown(monkeypatch, prefix):
    tape, cal = _build_synthetic_tape(
        n_5m_bars=2400,
        shocks=dict.fromkeys((2308, 2320, 2323), (-0.030, -0.020, -0.002)),
        post_drift={2313: -0.040},
    )
    # Three extra mark records precede the stop on the 2314th five-minute close.
    cal = replace(cal, active_start_ms=BASE_MS + (2318 - prefix) * STEP)
    source = oi.life.InMemoryTapeSource({ETH: tape})
    path = job.D_PATHS[0]
    oracle = oi.life.evaluate_oi_deleveraging(source, ETH, path, cal)
    (parent,) = oracle.episodes
    assert parent.exit_status == "STOPPED"
    followups = [s.decision_ms for s in oracle.signals if s.parent_episode_id == parent.episode_id]
    assert len(followups) == 2 and max(followups) < parent.origin_ms + 2 * HOUR
    (close_index,) = [
        i
        for i, step in enumerate(oracle.steps, 1)
        if step.record.time_ms == parent.closed_ms and step.record.source.startswith("BAR:")
    ]
    assert close_index == prefix
    flushes = []
    reconcile = oi.life._reconcile_postings_and_episodes

    def capture(**kwargs):
        steps = kwargs["steps"]
        flushes.append((len(steps), steps[-1].record.time_ms, dict(kwargs["suppressed_by_parent"])))
        return reconcile(**kwargs)

    monkeypatch.setattr(oi.life, "_reconcile_postings_and_episodes", capture)
    result = oi.account(source, ETH, path, oi.POLICIES[0], [], lambda *_: None, cal)
    size, when, counts = flushes[0]
    assert size == max(2016, prefix) and parent.closed_ms <= when < min(followups)
    assert not counts and flushes[-1][2] == {parent.episode_id: 2}
    assert result["counters"]["SUPPRESSED_COOLDOWN"] == parent.suppressed_children == 2
    assert result["episodes"] == [parent] and result["nav"] == oracle.final_nav


@pytest.mark.parametrize("lane", ["B", "D", "E"])
@pytest.mark.parametrize(
    "hold,flat", [(0, 4), (HOUR - 1, 3), (HOUR, 3), (HOUR + 1, 2), (2 * DAY + HOUR, 1)]
)
def test_flat_days_half_open_utc(lane, hold, flat):
    start = 1704067200000
    opened = start + 23 * HOUR
    trade = reports.Trade(opened, 1, "fixture", D(10), D(5), D(2), hold, opened)

    def row(name, **kwargs):
        return reports.summary(
            name,
            ETH,
            "fixture",
            [],
            start,
            start + 4 * DAY,
            D(10010),
            {},
            [trade],
            D(0),
            D(1),
            D(0),
            D(0),
            D(0),
            {},
            **kwargs,
        )

    actual = row(lane)
    legacy = row(lane, flat_days=4 - ((opened + hold) // DAY - opened // DAY + 1))
    assert actual == {**legacy, "flat_days": flat}
    assert reports.comparison([actual]) == reports.comparison([legacy])
    assert row("A", flat_days=0)["flat_days"] == 0
