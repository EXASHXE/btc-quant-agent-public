import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal as D
from itertools import pairwise
from pathlib import Path

import pytest
from fixtures.generate import END_MS, SIGNAL_END, START_MS, archives
from quant_research._common import DAY, ResearchError, digest, exact
from quant_research.interfaces import ComposedStrategy, EntrySignal, ExitPlan, StrategySpec, Target
from quant_research.metrics import calculate_metrics
from quant_research.records import MarketSlice
from quant_research.registry import ExperimentRegistry, PromotionStatus
from quant_research.report import load_report, verify_report
from quant_research.validation import SplitConfig, split_chronologically
from test_simulator import WIDTH, bar, run


def test_chronological_windows_purge_embargo_and_sealed_final_holdout():
    config = SplitConfig(0, 35 * DAY, 8 * DAY, 4 * DAY, 6 * DAY)
    plan = split_chronologically(config)
    windows = (plan.train, *plan.walk_forward, plan.final_holdout)
    assert len(plan.walk_forward) == 3
    for left, right in pairwise(windows):
        assert right.start_ms - left.end_ms >= config.purge_ms + config.embargo_ms >= DAY
        assert left.contains(left.end_ms - 1) and not left.contains(left.end_ms)
        assert not left.contains(right.start_ms) and not right.contains(left.end_ms - 1)
    assert (
        plan.select("train") == plan.train and plan.select("walk-forward-2") == plan.walk_forward[1]
    )
    with pytest.raises(ResearchError, match="Final OOS holdout is sealed"):
        plan.select("final-holdout")
    with pytest.raises(ResearchError, match="Unknown chronological"):
        plan.select("walk-forward-0")
    with pytest.raises(ResearchError, match="cannot fit"):
        split_chronologically(replace(config, end_ms=16 * DAY))
    first = plan.sealed_metadata("a" * 64, "b" * 64, "train")
    second = plan.sealed_metadata("a" * 64, "b" * 64, "walk-forward-1")
    assert first["holdout_seal"] == second["holdout_seal"]
    assert second["final_holdout_status"] == "SEALED"
    assert (
        plan.sealed_metadata("c" * 64, "b" * 64, "train")["holdout_seal"] != first["holdout_seal"]
    )


def test_registry_reopen_multiple_specs_trials_and_concurrent_writers(tmp_path):
    registry = ExperimentRegistry(tmp_path / "registry.sqlite")

    def trial(spec, status=PromotionStatus.BASELINE):
        return registry.register(
            dataset_manifest_hash="1" * 64,
            spec_hash=spec * 64,
            split_config={"partition": "walk-forward-1", "purge_ms": DAY},
            metrics_summary={"net_r": D("1.200"), "count": 2},
            promotion_status=status,
        )

    first = trial("a")
    second = trial("b", PromotionStatus.CANDIDATE)
    with ThreadPoolExecutor(max_workers=4) as workers:
        records = tuple(workers.map(trial, ("c", "d", "e", "f")))
    assert {item.trial_index for item in records} == {3, 4, 5, 6}
    reopened = ExperimentRegistry(registry.path)
    assert reopened.get(first.experiment_id) == first
    assert reopened.get(second.experiment_id).promotion_status == "CANDIDATE"
    assert reopened.get("0" * 64) is None
    assert first.metrics_summary["net_r"] == "1.200"
    assert [record.trial_index for record in reopened.list("1" * 64)] == list(range(1, 7))
    with pytest.raises(ResearchError, match="Invalid promotion"):
        trial("a", "LIVE")
    assert len(reopened.list()) == 6


def test_versioned_strategy_spec_and_composition():
    class Regime:
        module_id = "fixture-regime@1"

        def evaluate(self, market):
            return "UP"

    class Factor:
        module_id = "fixture-factor@1"

        def evaluate(self, market, regime):
            return {"regime": regime, "cutoff": market.decision_ms}

    class Entry:
        module_id = "fixture-entry@1"

        def evaluate(self, market, regime, factors):
            assert factors[Factor.module_id]["regime"] == regime
            assert factors[Factor.module_id]["cutoff"] == market.decision_ms
            return EntrySignal(
                "fixture",
                market.symbol,
                market.decision_ms,
                "LONG",
                "TREND_PULLBACK",
                regime,
                "90",
                "110",
                market.decision_ms + 2 * WIDTH,
            )

    class Exit:
        module_id = "fixture-exit@1"

        def evaluate(self, market, entry):
            assert market.decision_ms == entry.decision_ms
            return ExitPlan("80", (Target("TP1", "120", "1"),), "20", WIDTH)

    source = {"list": [D("1.25"), {"a": "b"}], "id": 1}
    spec = StrategySpec(
        "composition-fixture",
        "1",
        Regime.module_id,
        (Factor.module_id,),
        Entry.module_id,
        Exit.module_id,
        source,
    )
    checksum = spec.spec_hash
    assert checksum == replace(spec, parameters=dict(reversed(tuple(source.items())))).spec_hash
    source["list"][1]["a"] = "changed"
    assert spec.spec_hash == checksum and spec.parameters["list"][1]["a"] == "b"
    with pytest.raises(TypeError):
        spec.parameters["id"] = 2
    with pytest.raises(TypeError):
        spec.parameters["list"][1]["a"] = "rewrite"
    composed = ComposedStrategy(spec, Regime(), (Factor(),), Entry(), Exit())
    (item,) = composed.evaluate(MarketSlice("BTCUSDT", START_MS, {}))
    assert item.code == "EXECUTABLE" and item.intent.entry.regime == "UP"
    with pytest.raises(ResearchError, match="implementation differs"):
        ComposedStrategy(replace(spec, exit="other@1"), Regime(), (Factor(),), Entry(), Exit())


@exact
def test_daily_metrics_use_realized_utc_cashflows_and_decimal_math():
    intro = 5 * WIDTH
    win = run(
        [bar(intro), bar(intro + WIDTH), bar(intro + 2 * WIDTH, high="112")],
        start=intro,
        end=intro + 3 * WIDTH,
        fraction="1",
    )
    next_day = DAY + intro
    loss = run(
        [bar(next_day), bar(next_day + WIDTH), bar(next_day + 2 * WIDTH, low="94")],
        start=next_day,
        end=next_day + 3 * WIDTH,
        fraction="1",
    )
    result = replace(
        win,
        config=replace(win.config, end_ms=next_day + 3 * WIDTH),
        trades=win.trades + loss.trades,
    )
    metrics = calculate_metrics(result)
    winner, loser = result.trades
    returns = (
        winner.net_pnl / result.config.initial_equity_usdt,
        loser.net_pnl / (result.config.initial_equity_usdt + winner.net_pnl),
    )
    mean = sum(returns) / 2
    stdev = sum((value - mean) ** 2 for value in returns).sqrt()
    downside = (returns[1] ** 2 / 2).sqrt()
    assert metrics["daily_return_sharpe"] == mean * D(365).sqrt() / stdev
    assert metrics["daily_return_sortino"] == mean * D(365).sqrt() / downside
    assert metrics["profit_factor"] == winner.net_pnl / -loser.net_pnl
    assert metrics["win_rate"] == D("0.5") and metrics["avg_loss_r"] == loser.net_r
    assert metrics["holding_hours_percentiles"]["p50"] == D(1) / 12
    assert metrics["max_drawdown_r"] > 0 and metrics["max_drawdown_percent"] > 0


def command(*args, ok=True):
    cli = Path(sys.executable).with_name("quant-research")
    child = subprocess.run(
        [str(cli), *map(str, args)], check=False, capture_output=True, text=True, timeout=30
    )
    assert child.returncode == (0 if ok else 2), (child.stdout, child.stderr)
    return json.loads(child.stdout if ok else child.stderr)


def test_cli_ingest_manifest_reproducible_report_and_sensitivity(tmp_path):
    inputs = archives(tmp_path / "inputs")
    database, registry = tmp_path / "data.sqlite", tmp_path / "experiments.sqlite"
    output, markdown = tmp_path / "b2.json", tmp_path / "b2.md"
    manifest = command("ingest-local", "--db", database, "--synthetic", *inputs)
    assert command("manifest", "--db", database) == manifest
    dataset_before = database.read_bytes()
    args = (
        "backtest-b2",
        "--db",
        database,
        "--symbol",
        "BTCUSDT",
        "--start-ms",
        START_MS,
        "--end-ms",
        END_MS,
    )
    first = command(
        *args, "--registry", registry, "--output-json", output, "--output-markdown", markdown
    )
    assert load_report(output) == first and first["evidence"] == "SYNTHETIC_FIXTURE_DIAGNOSTIC"
    assert (
        first["experiment"]["trial_index"] == 1
        and first["experiment"]["promotion_status"] == "BASELINE"
    )
    assert first["dataset_manifest"]["manifest_hash"] == manifest["manifest_hash"]
    assert first["baseline"]["ledger_hash"] == digest(first["baseline"]["trades"])
    assert first["baseline"]["metrics_hash"] == digest(first["baseline"]["metrics"])
    costs = {
        (item["modeled_fee_role"], item["slippage_bps_each_side"]): item
        for item in first["cost_sensitivity"]
    }
    assert set(costs) == {(fee, bps) for fee in ("MAKER", "TAKER") for bps in ("0", "2", "5", "10")}
    assert D(costs["TAKER", "0"]["net_pnl_usdt"]) > D(costs["TAKER", "10"]["net_pnl_usdt"])
    assert D(costs["MAKER", "2"]["net_pnl_usdt"]) > D(costs["TAKER", "2"]["net_pnl_usdt"])
    rebuilt_md = tmp_path / "rebuild.md"
    assert command("report", "--input-json", output, "--output-markdown", rebuilt_md) == first
    assert rebuilt_md.read_bytes() == markdown.read_bytes()
    assert "Historical L2 and bookTicker are unavailable" in markdown.read_text()
    replay = command(*args, "--registry", registry, "--no-sensitivity")
    assert replay["experiment"]["trial_index"] == 2
    assert replay["baseline"] == first["baseline"]
    assert database.read_bytes() == dataset_before
    assert "paths must differ" in command(*args, "--output-json", database, ok=False)["error"]
    assert "already exists" in command(*args, "--output-json", output, ok=False)["error"]
    with pytest.raises(ResearchError, match="hash mismatch"):
        verify_report({**first, "evidence": "rewritten"})


def test_cli_runs_only_named_diagnostic_partition_in_a_split(tmp_path):
    inputs = archives(tmp_path / "inputs")
    database = tmp_path / "data.sqlite"
    command("ingest-local", "--db", database, "--synthetic", *inputs)
    path = tmp_path / "splits.json"
    path.write_text(
        json.dumps(
            {
                "start_ms": START_MS,
                "end_ms": SIGNAL_END + 14 * DAY,
                "train_ms": END_MS - START_MS,
                "walk_forward_ms": DAY,
                "holdout_ms": DAY,
            }
        )
    )
    args = (
        "backtest-b2",
        "--db",
        database,
        "--symbol",
        "BTCUSDT",
        "--split-config",
        path,
        "--partition",
    )
    assert "holdout is sealed" in command(*args, "final-holdout", ok=False)["error"]
    results = command(*args, "train", "--no-sensitivity")
    assert results["validation"]["final_holdout_status"] == "SEALED"
    assert results["validation"]["selected_window"] == {"start_ms": START_MS, "end_ms": END_MS}
    assert all(
        START_MS <= trade["opened"]["time_ms"] <= trade["exits"][-1]["time_ms"] < END_MS
        for trade in results["baseline"]["trades"]
    )


@pytest.mark.parametrize(
    ("args", "error"),
    [
        ((), "explicit --opt-in"),
        (("--opt-in",), "AUTHORIZE_DATA_VISION_DOWNLOAD"),
        (
            ("--opt-in", "--authorization", "AUTHORIZE_DATA_VISION_DOWNLOAD"),
            "disabled during pytest",
        ),
    ],
)
def test_downloader_requires_authorization_and_disables_network_during_pytest(
    args, error, tmp_path
):
    assert error in command("download", "--root", tmp_path, *args, ok=False)["error"]
