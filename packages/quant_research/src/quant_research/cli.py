"""Local archive, manifest and frozen B2 diagnostic commands."""

import argparse
import json
import sqlite3
import sys

from . import __version__
from ._common import SYMBOLS, ResearchError, digest, local_path
from .baseline_b2 import BaselineB2
from .costs import CostModel
from .data_store import ResearchStore
from .downloader import DEFAULT_ROOT, download, external_root
from .historical import historical_markdown, run_historical_diagnostic
from .ingestion import LOCAL_ARCHIVE, SYNTHETIC_FIXTURE, ArchiveInput
from .metrics import calculate_metrics, run_comparisons, run_cost_sensitivity
from .partitions import build_partitioned_stores
from .profiler import profile_archives, profile_download, write_profile
from .registry import ExperimentRegistry
from .report import build_report, load_report, pretty_json, render_markdown, write_output
from .simulator import SimulationConfig, Simulator
from .validation import (
    SplitConfig,
    Window,
    guard_research_window,
    package2_plan,
    split_chronologically,
)


def _output_args(command):
    command.add_argument("--output-json")
    command.add_argument("--output-markdown")


def parser():
    cli = argparse.ArgumentParser(prog="quant-research", allow_abbrev=False)
    cli.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = cli.add_subparsers(dest="command", required=True)
    ingest = commands.add_parser("ingest-local", allow_abbrev=False)
    ingest.add_argument("--db", required=True)
    ingest.add_argument("--symbol", choices=SYMBOLS)
    ingest.add_argument("--series", choices=("klines", "funding", "oi"))
    ingest.add_argument("--frame")
    ingest.add_argument("--synthetic", action="store_true")
    ingest.add_argument("archives", nargs="+")
    manifest = commands.add_parser("manifest", allow_abbrev=False)
    manifest.add_argument("--db", required=True)
    acquire = commands.add_parser("download", allow_abbrev=False)
    acquire.add_argument("--opt-in", action="store_true")
    acquire.add_argument("--authorization")
    acquire.add_argument("--root", default=DEFAULT_ROOT)
    _output_args(acquire)
    profile = commands.add_parser("profile-archives", allow_abbrev=False)
    profile.add_argument("--root")
    profile.add_argument("archives", nargs="*")
    _output_args(profile)
    build = commands.add_parser("build-partitions", allow_abbrev=False)
    build.add_argument("--root", default=DEFAULT_ROOT)
    build.add_argument("--profile-json", required=True)
    historical = commands.add_parser("diagnose-package2", allow_abbrev=False)
    historical.add_argument("--root", default=DEFAULT_ROOT)
    _output_args(historical)
    backtest = commands.add_parser("backtest-b2", aliases=("sensitivity",), allow_abbrev=False)
    backtest.add_argument("--db", required=True)
    backtest.add_argument("--symbol", action="append", choices=SYMBOLS)
    backtest.add_argument("--start-ms", type=int)
    backtest.add_argument("--end-ms", type=int)
    backtest.add_argument("--split-config")
    backtest.add_argument("--partition")
    backtest.add_argument("--registry")
    backtest.add_argument("--quantity", default="0.10")
    backtest.add_argument("--initial-equity", default="10000")
    backtest.add_argument("--maker-fee", default="0.0002")
    backtest.add_argument("--taker-fee", default="0.0005")
    backtest.add_argument("--entry-slippage-bps", default="2")
    backtest.add_argument("--exit-slippage-bps", default="2")
    backtest.add_argument("--entry-liquidity", default="TAKER", choices=("MAKER", "TAKER"))
    backtest.add_argument("--target-liquidity", default="MAKER", choices=("MAKER", "TAKER"))
    backtest.add_argument("--exit-liquidity", default="TAKER", choices=("MAKER", "TAKER"))
    backtest.add_argument("--no-sensitivity", action="store_true")
    backtest.add_argument("--comparisons", action="store_true")
    _output_args(backtest)
    track_a = commands.add_parser("evaluate-track-a", allow_abbrev=False)
    track_a.add_argument("--offline-test-results", required=True)
    track_b = commands.add_parser("evaluate-track-b", allow_abbrev=False)
    track_b.add_argument("--offline-evidence-dir", required=True)
    report = commands.add_parser("report", allow_abbrev=False)
    report.add_argument("--input-json", required=True)
    _output_args(report)
    return cli


def _validation(args):
    if args.split_config:
        if any(value is not None for value in (args.start_ms, args.end_ms)) or not args.partition:
            raise ResearchError(
                "Use --split-config with --partition or an explicit diagnostic window"
            )
        data = json.loads(local_path(args.split_config).read_text(encoding="utf-8"))
        plan = split_chronologically(SplitConfig.from_json(data))
        return plan.select(args.partition), plan
    if args.partition and args.start_ms is None and args.end_ms is None:
        plan = package2_plan()
        return plan.select(args.partition), plan
    if args.partition is not None or args.start_ms is None or args.end_ms is None:
        raise ResearchError("An explicit diagnostic window or split partition is required")
    return Window(args.start_ms, args.end_ms), None


def _check_destinations(args, inputs=()):
    paths = [
        local_path(path)
        for path in (*inputs, args.output_json, args.output_markdown)
        if path is not None
    ]
    if len(paths) != len(set(paths)):
        raise ResearchError("Input, registry and output paths must differ")
    for path in (args.output_json, args.output_markdown):
        if path is not None and local_path(path).exists():
            raise ResearchError(f"Output already exists: {local_path(path).name}")


def _backtest(args):
    _check_destinations(args, (args.db, args.registry, args.split_config))
    window, plan = _validation(args)
    guard_research_window(window.start_ms, window.end_ms)
    config = SimulationConfig(
        window.start_ms,
        window.end_ms,
        CostModel(
            args.maker_fee,
            args.taker_fee,
            args.entry_slippage_bps,
            args.exit_slippage_bps,
            args.entry_liquidity,
            args.target_liquidity,
            args.exit_liquidity,
        ),
        args.quantity,
        args.initial_equity,
    )
    selected = tuple(args.symbol or SYMBOLS)
    spec = BaselineB2().spec
    store = ResearchStore(args.db)
    tags = store.metadata()
    if tags and plan and tags["split_id"] != plan.split_id:
        raise ResearchError("Split configuration differs from the physical development split")
    manifest, tapes = store.dataset(
        selected,
        start_ms=window.start_ms,
        end_ms=window.end_ms,
        warmup_bars=spec.warmup_bars,
    )
    validation = (
        plan.sealed_metadata(manifest.manifest_hash, spec.spec_hash, args.partition)
        if plan
        else {
            "mode": "DIAGNOSTIC_WINDOW",
            "window": window,
            "final_holdout_status": "NOT_CONFIGURED",
        }
    )
    simulator = Simulator(config)
    prepared = simulator.prepare(tapes, BaselineB2)
    simulation = simulator.run(tapes, prepared=prepared)
    metrics = calculate_metrics(simulation)
    sensitivity = (
        ()
        if args.no_sensitivity
        else run_cost_sensitivity(
            tapes,
            BaselineB2,
            config,
            prepared=prepared,
        )
    )
    comparisons = (
        run_comparisons(tapes, prepared, config)
        if args.comparisons or args.command == "sensitivity"
        else None
    )
    experiment = None
    if args.registry:
        experiment = ExperimentRegistry(args.registry).register(
            dataset_manifest_hash=manifest.manifest_hash,
            spec_hash=spec.spec_hash,
            split_config=validation,
            metrics_summary={
                "trade_count": metrics["trade_count"],
                "cumulative_net_r": metrics["cumulative_net_r"],
                "metrics_hash": digest(metrics),
                "ledger_hash": simulation.ledger_hash,
                "simulation_config_hash": digest(config),
                "symbols": simulation.symbols,
            },
        )
    return build_report(
        manifest,
        spec,
        simulation,
        validation=validation,
        sensitivity=sensitivity,
        experiment=experiment,
        metrics=metrics,
        comparisons=comparisons,
    )


def _emit_report(args, report):
    if args.output_markdown:
        write_output(args.output_markdown, render_markdown(report))
    if args.output_json:
        write_output(args.output_json, pretty_json(report))
    return report


def run(args):
    if args.command == "evaluate-track-b":
        from .track_b.evaluation import run_track_b

        return run_track_b(args.offline_evidence_dir)
    if args.command == "evaluate-track-a":
        from .track_a.evaluation import offline_integrity, run_track_a

        return run_track_a(offline_integrity(local_path(args.offline_test_results)))
    if args.command == "ingest-local":
        source_kind = SYNTHETIC_FIXTURE if args.synthetic else LOCAL_ARCHIVE
        sources = [
            ArchiveInput.infer(
                path,
                symbol=args.symbol,
                series=args.series,
                frame=args.frame,
                source_kind=source_kind,
            )
            for path in args.archives
        ]
        return ResearchStore(args.db).ingest(sources).as_dict()
    if args.command == "manifest":
        return ResearchStore(args.db).manifest().as_dict()
    if args.command == "download":
        root = external_root(args.root)
        args.output_json = args.output_json or root / "archive_profile.json"
        args.output_markdown = args.output_markdown or root / "archive_profile.md"
        _check_destinations(args)
        acquisition = download(opt_in=args.opt_in, authorization=args.authorization, root=root)
        profile = profile_download(root, acquisitions=acquisition)
        write_profile(profile, args.output_json, args.output_markdown)
        if profile["status"] == "BLOCKED":
            error = acquisition["blocking_error"] or profile["errors"][0]
            raise ResearchError(error["message"])
        return {
            "status": profile["status"],
            "profile_hash": profile["profile_hash"],
            "archive_files_verified": acquisition["archive_files_verified"],
        }
    if args.command == "profile-archives":
        if bool(args.root) == bool(args.archives):
            raise ResearchError("Supply --root for the locked download or local archive paths")
        _check_destinations(args, args.archives)
        if args.root:
            profile = profile_download(args.root)
        else:
            sources = ((path, ArchiveInput.infer(path), None, None) for path in args.archives)
            profile = profile_archives(sources)
        write_profile(profile, args.output_json, args.output_markdown)
        if profile["status"] == "BLOCKED":
            raise ResearchError(profile["errors"][0]["message"])
        return profile
    if args.command == "build-partitions":
        profile = json.loads(local_path(args.profile_json).read_text(encoding="utf-8"))
        manifest = build_partitioned_stores(args.root, profile)
        return {
            "status": "BUILT",
            "manifest_sha256": manifest["manifest_sha256"],
            "split_id": manifest["split_id"],
        }
    if args.command == "diagnose-package2":
        root = external_root(args.root)
        args.output_json = args.output_json or root / "b2_diagnostic.json"
        args.output_markdown = args.output_markdown or root / "b2_diagnostic.md"
        _check_destinations(args)
        report = run_historical_diagnostic(root)
        markdown = historical_markdown(report)
        write_output(args.output_json, pretty_json(report))
        write_output(args.output_markdown, markdown)
        return {"status": "DIAGNOSTIC_COMPLETE", "report_hash": report["report_hash"]}
    if args.command in {"backtest-b2", "sensitivity"}:
        return _emit_report(args, _backtest(args))
    _check_destinations(args, (args.input_json,))
    return _emit_report(args, load_report(args.input_json))


def main(argv=None):
    try:
        report = run(parser().parse_args(argv))
        sys.stdout.write(pretty_json(report))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
