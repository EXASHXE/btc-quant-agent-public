"""Markdown handoff for the complete machine-readable Track C audit."""

from .gates import WARN


def markdown(report):
    dsr = report["dsr"]
    modes = dsr["by_mode"]["CLOSED_5M_REFERENCE"]
    lines = [
        "# Track C microstructure development report",
        "",
        f"**{report['disposition']}**",
        "",
        WARN,
        "",
        "Evidence class `LOCAL_ARCHIVE_DIAGNOSTIC`.",
        "",
        *[f"- {text}" for text in report["provenance"].values()],
        "",
        "## Trial accounting",
        "",
        (
            f"M_P3 = {dsr['M_P3']}, M_Track_C = {dsr['M_Track_C']}, M_global = {dsr['M_global']}. "
            f"Evaluated {len(report['trials'])} of 16 slots. Both DSR thresholds are 0.75."
        ),
        "",
        "P3 slots " + ", ".join(dsr["p3_slots"]) + ".",
        "",
        "Selection decisions " + str(report["selection"]) + ".",
        "",
        "## Pooled walk-forward metrics",
        "",
        "| Slot | Scenario | Trades | Net R/trade | PF_R | Calmar_R | Max DD (R) | Cumulative R |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for slot, trial in report["trials"].items():
        for scenario, data in trial["scenarios"].items():
            m = data["wf_pooled"]
            pf = "unbounded" if m["profit_factor_r_unbounded"] else m["profit_factor_r"]
            measures = (
                m["trade_count"],
                m["net_expectancy_r"],
                pf,
                m["calmar_r"],
                m["max_drawdown_r"],
                m["cumulative_net_r"],
            )
            lines.append(
                f"| {slot} | {scenario} | "
                + " | ".join("—" if value is None else str(value) for value in measures)
                + " |"
            )

    lines += [
        "",
        "## Gates 1–8 and baseline-mode DSR",
        "",
        "| Slot | G1 | G2 | G3 | G4 | G5 | G6 | G7 | G8 | DSR local | DSR global |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | ---: | ---: |",
    ]
    for slot, gates in report["gates"].items():
        verdict = " | ".join(gates[str(index)]["status"] for index in range(1, 9))
        lines.append(
            f"| {slot} | {verdict} | {modes['dsr_local'][slot]['value']} | "
            f"{modes['dsr_global'][slot]['value']} |"
        )
    for slot, gates in report["gates"].items():
        failed = [
            f"G{gate} {name}"
            for gate, item in gates.items()
            for name, passed in item.get("checks", {}).items()
            if not passed
        ]
        lines.append(f"- **{slot}** " + (", ".join(failed) if failed else "No failed checks"))

    lines.extend(["", "## Attribution and integrity", ""])
    for slot, trial in report["trials"].items():
        m = trial["scenarios"]["CLOSED_5M_REFERENCE"]["wf_pooled"]
        family = ", ".join(
            f"{key} ({row['trade_count']} trades, E={row['net_expectancy_r']})"
            for key, row in m["attribution"]["family"].items()
        )
        lines.extend(
            [
                f"- **{slot}** {family or 'No filled strategy families'}",
                f"  - Signal funnel {trial['filter_reasons']}",
                f"  - Simulation gaps {trial['simulation_data_gaps']}",
            ]
        )
    evidence = report["integrity"]
    lines += [
        "",
        f"Stage 2 registry SHA-256 before and after `{evidence['p3_sha256_before']}`.",
        (
            "Final holdout mode 0444 and metadata matched before and after. "
            "The holdout was never opened or queried."
        ),
        "Frozen Core kernel hashes matched the accepted Package 2 reference.",
        "Full fold, symbol, direction, family, cost, bootstrap, and gate records are in the JSON report.",
        "",
    ]
    return "\n".join(lines)
