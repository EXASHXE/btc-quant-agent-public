"""Render the Track A gate audit and paired metrics from the structured report."""

from decimal import Decimal

from ..simulator import CLOSED_5M_REFERENCE as CLOSE
from ..simulator import NEXT_BAR_OPEN as OPEN


def _show(value):
    if value is None:
        return "Unavailable"
    if isinstance(value, str):
        return format(Decimal(value), ".4f")
    return str(value)


def markdown(report):
    lines = [
        "# QUANT Stage 2 Package 3A Track A",
        "",
        f"- Disposition {report['disposition']}",
        f"- Accepted Package 2 anchor {report['p2_commit']}",
        f"- Dataset manifest {report['dataset_manifest_hash']}",
        f"- Verified Package 2 ledger and metrics hashes for {len(report['anchor_bit_identical'])} windows in both execution modes.",
        f"- Registry capacity used {report['budget']['used']} of {report['budget']['cap']}.",
        "- The final holdout remained sealed.",
        "",
        "## Pooled walk-forward results",
        "",
        "| Trial | Mode | Signals | Fills | Canceled | Occupancy-suppressed | Fill rate | R/trade | R/signal | PF R | Calmar R | Max DD R | Window-end fraction |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    trials = sorted(report["trials"], key=lambda slot: (slot != "T00", slot))
    for trial in trials:
        row = report["trials"][trial]
        for mode in (CLOSE, OPEN):
            pooled = row["scenarios"][mode]["wf_pooled"]
            pf = (
                "Unbounded"
                if pooled["profit_factor_r_unbounded"]
                else _show(pooled["profit_factor_r"])
            )
            results = [
                _show(pooled[key])
                for key in (
                    "executable_signal_count",
                    "trade_count",
                    "canceled_entry_count",
                    "occupancy_suppression_count",
                    "fill_rate",
                    "net_expectancy_r",
                    "unconditional_expectancy_r",
                )
            ]
            results += [
                pf,
                *[
                    _show(pooled[key])
                    for key in ("calmar_r", "max_drawdown_r", "window_end_trade_fraction")
                ],
            ]
            lines.append("| " + " | ".join([trial, mode, *results]) + " |")
    lines.extend(
        [
            "",
            "## Gate audit",
            "",
            "| Trial | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for trial, gates in sorted(report["gates"].items()):
        lines.append(
            "| " + " | ".join([trial, *[gates[str(i)]["status"] for i in range(1, 9)]]) + " |"
        )
    for trial, reason in sorted(report["skipped_conditional_trials"].items()):
        lines.append(f"\n- {trial} skipped. {reason}.")
    lines.extend(["", "### Failed checks", ""])
    for trial, gates in sorted(report["gates"].items()):
        for index, gate in sorted(gates.items()):
            failures = [
                name.replace("_", " ")
                for name, passed in sorted(gate.get("checks", {}).items())
                if not passed
            ]
            if failures:
                lines.append(f"- {trial} gate {index} — {', '.join(failures)}.")
    lines.extend(
        [
            "",
            "## Horizon ablation attribution",
            "",
            "| Trial | Mode | Scope | Common signals | Anchor R/trade | Candidate R/trade | Newly filtered episodes | Retimed anchor signals |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for trial in ("TA-01", "TA-02"):
        for mode, scopes in sorted(report["trials"][trial]["matched_signal_attribution"].items()):
            for label, stats in sorted(scopes.items()):
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            trial,
                            mode,
                            label,
                            str(stats["common_anchor"]["signals"]),
                            _show(stats["common_anchor"]["conditional_expectancy_r"]),
                            _show(stats["common_candidate"]["conditional_expectancy_r"]),
                            str(stats["newly_filtered_anchor_episodes"]["signals"]),
                            str(stats["retimed_anchor_signals"]["signals"]),
                        ]
                    )
                    + " |"
                )
    lines.extend(
        [
            "",
            "## Statistical sensitivity",
            "",
            "| Trial | Mode | Trade-block p | Calendar-block p | DSR | Trials in DSR | No-new-entry R/trade |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for trial in trials:
        row = report["trials"][trial]
        for mode in (CLOSE, OPEN):
            pooled = row["scenarios"][mode]["wf_pooled"]
            dsr = row.get("deflated_sharpe_ratio", {}) if mode == CLOSE else {}
            censor = row["scenarios"][mode + "_CENSOR_ENTRIES"]["wf_pooled"]
            lines.append(
                "| "
                + " | ".join(
                    [
                        trial,
                        mode,
                        _show(pooled["bootstrap_expectancy_p_value"]),
                        _show(pooled["calendar_block_p_value"]),
                        _show(dsr.get("value")),
                        _show(dsr.get("trial_count")),
                        _show(censor["net_expectancy_r"]),
                    ]
                )
                + " |"
            )
    lines.extend(
        [
            "",
            "The one-sided bootstrap centers R under a zero-expectancy null. It uses 2,000 fixed-length circular resamples of five trades or five scored calendar days and seed 20261125. Calendar blocks use equal-1R daily portfolio cash flows across all symbols.",
            "",
            "DSR uses unannualized daily Sharpe, sample moment skewness and non-excess kurtosis, and observed Sharpe dispersion across completed candidate specs. The JSON reports the sample size and moments. Dependence among trials and small samples limit inference.",
            "",
            "The boundary sensitivity suppresses entries that would leave less than a full holding horizon before the end of the scored window. Drawdown is based on realized R cash flows. Fills and order-book inputs are modeled.",
            "",
            f"Report SHA-256 {report['report_hash']}",
            "",
        ]
    )
    return "\n".join(lines)
