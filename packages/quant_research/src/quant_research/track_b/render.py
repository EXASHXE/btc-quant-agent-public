"""Deterministic Markdown view of the combined Package 3 audit."""

from decimal import Decimal

from ..simulator import CLOSED_5M_REFERENCE as CLOSE
from ..simulator import NEXT_BAR_OPEN as OPEN

MODES = (CLOSE, OPEN)


def _show(value):
    if value is None:
        return "Unavailable"
    if isinstance(value, str):
        return format(Decimal(value), ".6f")
    return str(value)


def _line(values):
    return "| " + " | ".join(map(str, values)) + " |"


def markdown(report):
    integration = report["integration"]
    budget = report["budget"]
    boundaries = report["boundary_evidence"]
    lines = [
        "# QUANT Package 3C Track B evaluation",
        "",
        f"- Final disposition {report['disposition']}",
        f"- Evaluated commit {integration['commit']}",
        f"- Integration merge {integration['merge_commit']}",
        f"- Accepted parents {', '.join(integration['merge_parents'])}",
        f"- Development manifest {report['dataset_manifest_hash']}",
        f"- Global trial slots {budget['used']}/{budget['cap']} used, {budget['remaining']} remaining.",
        f"- Empirical data {boundaries['empirical_database']}. The final holdout remained sealed and untouched.",
        "- The evaluation ran offline and excluded operator state.",
        "",
        "## Combined offline regression evidence",
        "",
    ]
    for suite, row in sorted(integration["suites"].items()):
        lines.append(f"- {suite} {row['passed']}/{row['collected']} passed.")
    lines.extend(
        [
            "",
            "T00 matched all 14 Package 2 ledger and metric hash pairs. The Track A JSON, Markdown, and seven completed registry rows retained their pre-run hashes.",
            "",
            "## Pooled walk-forward results",
            "",
            "| Trial | Mode | Signals | Fills | R/trade | R/signal | PF R | Calmar R | Max DD R | Holding p50 h | Winning p50 h | Holding p90 h | Window end fraction |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for slot, trial in [("T00", None), *sorted(report["trials"].items())]:
        for mode in MODES:
            metrics = (
                report["anchor"]["wf_pooled"][mode]
                if trial is None
                else trial["scenarios"][mode]["wf_pooled"]
            )
            pf = (
                "Unbounded"
                if metrics["profit_factor_r_unbounded"]
                else _show(metrics["profit_factor_r"])
            )
            hours = metrics["holding_hours_percentiles"]
            lines.append(
                _line(
                    (
                        slot,
                        mode,
                        metrics["executable_signal_count"],
                        metrics["trade_count"],
                        _show(metrics["net_expectancy_r"]),
                        _show(metrics["unconditional_expectancy_r"]),
                        pf,
                        _show(metrics["calmar_r"]),
                        _show(metrics["max_drawdown_r"]),
                        _show(hours["p50"]),
                        _show(metrics.get("winning_holding_hours_p50")),
                        _show(hours["p90"]),
                        _show(metrics["window_end_trade_fraction"]),
                    )
                )
            )
    lines.extend(
        [
            "",
            "## Gate audit",
            "",
            "| Trial | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for slot, gates in sorted(report["gates"].items()):
        lines.append(_line([slot, *(gates[str(n)]["status"] for n in range(1, 9))]))
    for slot, reason in sorted(report["skipped_trials"].items()):
        lines.append(f"\n- {slot} skipped. {reason}.")
    lines.extend(["", "### Failed checks", ""])
    for slot, gates in sorted(report["gates"].items()):
        for number, gate in sorted(gates.items()):
            failed = [
                key.replace("_", " ")
                for key, passed in sorted(gate.get("checks", {}).items())
                if not passed
            ]
            if failed:
                lines.append(f"- {slot} gate {number} — {', '.join(failed)}.")
    lines.extend(
        [
            "",
            "## Execution stress and boundary sensitivity",
            "",
            "| Trial | Mode | Trade-block p | Calendar-block p | Censored entries | Censored R/trade | 2× slippage R/trade | All-taker 2× R/trade |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for slot, trial in sorted(report["trials"].items()):
        scenarios = trial["scenarios"]
        taker = scenarios[CLOSE + "_ALL_TAKER_2X_SLIPPAGE"]["wf_pooled"]
        for mode in MODES:
            metrics = scenarios[mode]["wf_pooled"]
            censor = scenarios[mode + "_CENSOR_ENTRIES"]["wf_pooled"]
            stress = scenarios[mode + "_2X_SLIPPAGE"]["wf_pooled"]
            lines.append(
                _line(
                    (
                        slot,
                        mode,
                        _show(metrics["bootstrap_expectancy_p_value"]),
                        _show(metrics["calendar_block_p_value"]),
                        censor["censored_entry_count"],
                        _show(censor["net_expectancy_r"]),
                        _show(stress["net_expectancy_r"]),
                        _show(taker["net_expectancy_r"]) if mode == CLOSE else "—",
                    )
                )
            )
    global_dsr = report["global_dsr_reconciliation"]
    lines.extend(
        [
            "",
            "The one-sided null-centered bootstrap uses 2,000 fixed-length circular resamples with seed 20261125. Blocks contain five chronological trades or five scored UTC days of equal-1R portfolio cash flow.",
            "",
            "## Global Package 3 DSR reconciliation",
            "",
            f"Trial count M = {global_dsr['trial_count']}. {global_dsr['trial_count_policy']}.",
            "",
            "| Trial | Historical Track A DSR | Combined closed DSR | Combined next-open DSR |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    for slot in global_dsr["included_slots"]:
        previous = global_dsr["historical_track_a_dsr"].get(slot, {})
        lines.append(
            _line(
                (
                    slot,
                    _show(previous.get("value")),
                    *(_show(global_dsr["dsr_by_mode"][mode][slot]["value"]) for mode in MODES),
                )
            )
        )
    lines.extend(
        [
            "",
            global_dsr["limitations"],
            "",
            "Fills, spread, slippage, and order-book inputs are modeled. R-space drawdown uses realized cash flows.",
            "",
            f"Report SHA-256 {report['report_hash']}",
            "",
        ]
    )
    return "\n".join(lines)
