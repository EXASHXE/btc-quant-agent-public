"""Build and verify deterministic JSON and Markdown diagnostics."""

import json
import os
import tempfile
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ._common import ResearchError, digest, jsonable, local_path
from .baseline_b2 import BASELINE_FUNNEL, REFERENCE_MODEL
from .ingestion import SYNTHETIC_FIXTURE
from .metrics import calculate_metrics
from .validation import guard_research_window

REPORT_SCHEMA = "QUANT_RESEARCH_B2_DIAGNOSTIC_V1"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def build_report(
    manifest,
    spec,
    simulation,
    *,
    validation,
    sensitivity=(),
    experiment=None,
    metrics=None,
    comparisons=None,
):
    if spec.spec_hash != simulation.spec_hash:
        raise ResearchError("Report strategy hash differs from simulation")
    metrics = calculate_metrics(simulation) if metrics is None else metrics
    counts = Counter(decision.code for decision in simulation.decisions)
    funnel = {code: counts[code] for code in BASELINE_FUNNEL}
    funnel.update({code: counts[code] for code in sorted(counts.keys() - funnel.keys())})
    filter_reasons = Counter(
        reason
        for row in simulation.decisions
        if row.code == "FILTER_REJECTED"
        for reason in row.reasons
    )
    sources = {source.source_kind for source in manifest.sources}
    if sources == {SYNTHETIC_FIXTURE}:
        evidence = "SYNTHETIC_FIXTURE_DIAGNOSTIC"
    elif SYNTHETIC_FIXTURE in sources:
        evidence = "MIXED_ARCHIVE_AND_SYNTHETIC_DIAGNOSTIC"
    else:
        evidence = "LOCAL_ARCHIVE_DIAGNOSTIC"
    body = jsonable(
        {
            "schema_version": REPORT_SCHEMA,
            "evidence": evidence,
            "data_class": "PERSONAL_PUBLIC_MARKET"
            if sources == {"LOCAL_PUBLIC_ARCHIVE"}
            else evidence,
            "dataset_manifest": manifest.as_dict(),
            "strategy": {"spec": spec, "spec_hash": spec.spec_hash},
            "validation": validation,
            "simulation": {
                "config": simulation.config,
                "config_hash": digest(simulation.config),
                "symbols": simulation.symbols,
                "metadata": simulation.metadata,
                "execution_coverage": simulation.execution_coverage,
            },
            "signal_funnel": {
                "counts": funnel,
                "filter_reasons": dict(sorted(filter_reasons.items())),
                "count_unit": "EMITTED_STAGE_EVENTS",
            },
            "baseline": {
                "ledger_hash": simulation.ledger_hash,
                "metrics_hash": digest(metrics),
                "metrics": metrics,
                "trades": simulation.trades,
                "decisions": simulation.decisions,
            },
            "cost_sensitivity": sensitivity,
            "comparisons": comparisons,
            "experiment": experiment,
            "limitations": {
                "pricing_model": REFERENCE_MODEL,
                "historical_l2_bookticker_available": False,
                "basis_and_depth_checks": "SYNTHETIC_PROXY",
                "equity_curve": "REALIZED_CASH_FLOWS_ONLY",
                "economic_validation": "DIAGNOSTIC_ONLY",
                "archive_lineage": "LOCAL_FILE_CHECKSUMS_NO_VENUE_ATTESTATION",
                "historical_revision_vintages_available": False,
            },
        }
    )
    return {**body, "report_hash": digest(body)}


def verify_report(report):
    if not isinstance(report, dict) or report.get("schema_version") != REPORT_SCHEMA:
        raise ResearchError("Unsupported diagnostic report schema")
    payload = {key: value for key, value in report.items() if key != "report_hash"}
    if report.get("report_hash") != digest(payload):
        raise ResearchError("Diagnostic report hash mismatch")
    config = report["simulation"]["config"]
    guard_research_window(config["start_ms"], config["end_ms"])
    return report


def load_report(path):
    return verify_report(json.loads(local_path(path).read_text(encoding="utf-8")))


def _time(ms):
    return (EPOCH + timedelta(milliseconds=ms)).isoformat(timespec="milliseconds")


def render_markdown(report):
    verify_report(report)
    metrics = report["baseline"]["metrics"]
    config = report["simulation"]["config"]
    validation = report["validation"]
    lines = [
        "# QUANT B2 offline baseline diagnostic",
        "",
        f"- Evidence `{report['evidence']}`",
        f"- Symbols {', '.join(report['simulation']['symbols'])}",
        f"- Evaluation window `{_time(config['start_ms'])}` to `{_time(config['end_ms'])}` (exclusive)",
        f"- Dataset `{report['dataset_manifest']['manifest_hash']}`",
        f"- Strategy `{report['strategy']['spec_hash']}`",
        f"- Ledger `{report['baseline']['ledger_hash']}`",
        f"- Metrics `{report['baseline']['metrics_hash']}`",
    ]
    if validation.get("final_holdout_status") == "SEALED":
        lines += [
            f"- Partition `{validation['selected_partition']}`",
            f"- Final OOS holdout `SEALED` (`{validation['holdout_seal']}`)",
        ]
    if report["experiment"]:
        trial = report["experiment"]
        lines += [f"- Registry trial {trial['trial_index']} (`{trial['promotion_status']}`)"]
    lines += ["", "## Baseline metrics", "", "| Metric | Result |", "| --- | ---: |"]
    labels = {
        "trade_count": "Trades",
        "executable_signal_count": "EXECUTABLE signals",
        "fill_rate": "Fill rate (fraction)",
        "conditional_expectancy_r": "Expectancy per trade R",
        "unconditional_expectancy_r": "Expectancy per signal R",
        "trades_per_month": "Trades per month",
        "win_rate": "Win rate (fraction)",
        "avg_win_r": "Average win R",
        "avg_loss_r": "Average loss R",
        "cumulative_net_r": "Cumulative net R",
        "net_pnl_usdt": "Net PnL (USDT)",
        "profit_factor": "Profit factor",
        "max_drawdown_r": "Realized-cashflow drawdown R",
        "max_drawdown_percent": "Realized-cashflow drawdown (%)",
        "daily_return_sharpe": "Daily return Sharpe",
        "daily_return_sortino": "Daily return Sortino",
        "ambiguous_intrabar_count": "Ambiguous intrabar events",
        "execution_data_gap_count": "Observed 5m gap events",
        "canceled_entry_count": "Canceled entries",
        "suppressed_entry_count": "Suppressed eligible entries",
    }
    for key, label in labels.items():
        if key in metrics:
            lines.append(f"| {label} | {_display(metrics[key])} |")
    lines += [
        "",
        "## 5m execution coverage",
        "",
        "| Symbol | Expected | Observed | Missing |",
        "| --- | ---: | ---: | ---: |",
    ]
    for row in report["simulation"]["execution_coverage"]:
        lines.append(
            f"| {row['symbol']} | {row['expected_bars']} | {row['observed_bars']} | {row['missing_bars']} |"
        )
    lines += ["", "## Costs and holding time", ""]
    for key, value in sorted(metrics["cost_drag_usdt"].items()):
        lines.append(f"- {key} (USDT) `{value}`")
    for key, value in sorted(metrics["holding_hours_percentiles"].items()):
        lines.append(f"- Holding {key} (hours) `{_display(value)}`")
    lines += ["", "## Signal funnel", "", "| Stage | Events |", "| --- | ---: |"]
    lines.extend(
        f"| `{code}` | {count} |"
        for code, count in sorted(report["signal_funnel"]["counts"].items())
    )
    if filters := report["signal_funnel"]["filter_reasons"]:
        lines += ["", "Filter reasons", ""]
        lines.extend(f"- `{reason}` {count}" for reason, count in sorted(filters.items()))
    lines += [
        "",
        "## Attribution",
        "",
        "| Dimension | Group | Signals | Trades | Fill rate | Net R | R/signal |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for field, groups in sorted(metrics["attribution"].items()):
        lines.extend(
            f"| {field} | {name} | {_display(data.get('executable_signal_count'))} | "
            f"{data['trade_count']} | {_display(data.get('fill_rate'))} | "
            f"{data['cumulative_net_r']} | {_display(data.get('unconditional_expectancy_r'))} |"
            for name, data in sorted(groups.items())
        )
    if report["cost_sensitivity"]:
        lines += [
            "",
            "## Cost sensitivity",
            "",
            "| Fee role | Slippage per side (bps) | Trades | Net R |",
            "| --- | ---: | ---: | ---: |",
        ]
        lines.extend(
            f"| {row['modeled_fee_role']} | {row['slippage_bps_each_side']} | {row['trade_count']} | "
            f"{row['cumulative_net_r']} |"
            for row in report["cost_sensitivity"]
        )
    if comparisons := report.get("comparisons"):
        lines += [
            "",
            "## Paired execution, sizing and funding",
            "",
            "| Mode | Delay (min) | Sizing | Funding × | Signals | Canceled | Fill rate | R/trade | R/signal | USDT |",
            "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for category in ("execution", "sizing", "funding"):
            for row in comparisons[category]:
                model, results = row["config"], row["metrics"]
                metrics_cells = (
                    results[key]
                    for key in (
                        "executable_signal_count",
                        "canceled_entry_count",
                        "fill_rate",
                        "conditional_expectancy_r",
                        "unconditional_expectancy_r",
                        "net_pnl_usdt",
                    )
                )
                cells = (
                    model["execution_mode"],
                    5 * model["entry_delay_bars"],
                    model["sizing_mode"],
                    model["funding_multiplier"],
                    *metrics_cells,
                )
                lines.append("| " + " | ".join(_display(item) for item in cells) + " |")
    lines += [
        "",
        "## Limitations",
        "",
        (
            "- Historical L2 and bookTicker are unavailable. The diagnostic models fills from 5m OHLC, "
            "uses synthetic depth and spread proxies and applies adverse slippage. Funding uses archived rates and a causal closed-price proxy "
            "when the archive has no mark price."
        ),
        "- Archive rows are final versions. Their original publication and revision vintages are unavailable.",
        (
            "- Equity and returns use realized cash flow. Synthetic fixtures and local archives in this report "
            "qualify for offline diagnostics only."
        ),
        "",
    ]
    return "\n".join(lines)


def _display(value):
    return "Unavailable" if value is None else str(value)


def pretty_json(value):
    return (
        json.dumps(jsonable(value), ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
        + "\n"
    )


def write_output(path, contents):
    path = local_path(path)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".quant-research-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(contents)
        os.link(temporary, path)
    except FileExistsError as exc:
        raise ResearchError(f"Output already exists: {path.name}") from exc
    finally:
        Path(temporary).unlink()
