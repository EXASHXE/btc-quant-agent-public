"""Frozen Package 2 B2 runs over the locked development calendar only."""

from .._common import SYMBOLS, ResearchError, digest, jsonable
from ..baseline_b2 import BaselineB2
from ..data_store import DEV_ONLY, ResearchStore
from ..evaluation.metrics import run_comparisons, run_cost_sensitivity
from ..partitions import DEV_NAME, MANIFEST_NAME, read_manifest
from ..report import build_report, render_markdown, verify_report
from ..simulator import SimulationConfig, Simulator
from ..validation import PACKAGE2_PARTITIONS, package2_plan

HISTORICAL_SCHEMA = "QUANT_RESEARCH_PACKAGE2_DIAGNOSTIC_V2"


def run_historical_diagnostic(root):
    store = ResearchStore(root / DEV_NAME)
    tags = store.metadata()
    manifest = read_manifest(root / MANIFEST_NAME)
    plan = package2_plan()
    if (
        tags.get("role") != DEV_ONLY
        or tags.get("split_id") != plan.split_id
        or manifest["split_id"] != plan.split_id
        or tags.get("full_archive_manifest_sha256") != manifest["manifest_sha256"]
    ):
        raise ResearchError("Store is not bound to the locked physical development manifest")
    baseline_manifest = store.manifest()
    spec = BaselineB2().spec
    reports = {}
    for partition in PACKAGE2_PARTITIONS:
        window = plan.select(partition)
        _, tapes = store.dataset(
            SYMBOLS,
            start_ms=window.start_ms,
            end_ms=window.end_ms,
            warmup_bars=spec.warmup_bars,
            include_manifest=False,
        )
        config = SimulationConfig(window.start_ms, window.end_ms)
        simulator = Simulator(config)
        prepared = simulator.prepare(tapes, BaselineB2)
        result = simulator.run(tapes, prepared=prepared)
        reports[partition] = build_report(
            baseline_manifest,
            spec,
            result,
            validation=plan.sealed_metadata(
                baseline_manifest.manifest_hash, spec.spec_hash, partition
            ),
            sensitivity=run_cost_sensitivity(tapes, BaselineB2, config, prepared=prepared),
            comparisons=run_comparisons(tapes, prepared, config),
        )
    body = jsonable(
        {
            "schema_version": HISTORICAL_SCHEMA,
            "data_class": "PERSONAL_PUBLIC_MARKET",
            "development_store": DEV_NAME,
            "full_archive_manifest_sha256": manifest["manifest_sha256"],
            "split_id": plan.split_id,
            "final_holdout_status": "PHYSICALLY_SEALED_UNEVALUATED",
            "partitions": reports,
        }
    )
    return {**body, "report_hash": digest(body)}


def historical_markdown(report):
    body = {key: val for key, val in report.items() if key != "report_hash"}
    if report.get("schema_version") != HISTORICAL_SCHEMA or report.get("report_hash") != digest(
        body
    ):
        raise ResearchError("Package 2 diagnostic report hash mismatch")
    lines = [
        "# QUANT Package 2 frozen B2 historical diagnostic",
        "",
        f"- Physical archive manifest SHA-256 `{report['full_archive_manifest_sha256']}`",
        f"- Split SHA-256 `{report['split_id']}`",
        "- Scored windows use a 24-hour left embargo and a 24-hour right purge.",
        "- The final holdout remained physically sealed throughout the diagnostic.",
        "",
        "| Partition | Signals | Closed fills | Next-open fills | Closed R/signal | Next-open R/signal |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    details = []
    plan = package2_plan()
    if set(report["partitions"]) != set(PACKAGE2_PARTITIONS):
        raise ResearchError(
            "Package 2 diagnostic must contain the locked IS and walk-forward windows"
        )
    for partition in PACKAGE2_PARTITIONS:
        item = verify_report(report["partitions"][partition])
        window = plan.select(partition)
        config = item["simulation"]["config"]
        if (config["start_ms"], config["end_ms"]) != (window.start_ms, window.end_ms):
            raise ResearchError("Diagnostic report does not match the locked scored window")
        closed = item["baseline"]["metrics"]
        opened = next(
            row["metrics"]
            for row in item["comparisons"]["execution"]
            if row["config"]["execution_mode"] == "NEXT_BAR_OPEN"
            and row["config"]["entry_delay_bars"] == 0
        )
        lines.append(
            f"| {partition} | {closed['executable_signal_count']} | {closed['trade_count']} | "
            f"{opened['trade_count']} | {closed['unconditional_expectancy_r']} | "
            f"{opened['unconditional_expectancy_r']} |"
        )
        markdown = render_markdown(item).splitlines()[1:]
        details.extend(
            [
                "",
                f"## {partition}",
                *[f"#{line}" if line.startswith("## ") else line for line in markdown],
            ]
        )
    return "\n".join([*lines, *details, ""])
