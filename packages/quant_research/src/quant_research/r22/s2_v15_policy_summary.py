"""Summarize completed shards without rerunning models or execution."""

import json
from datetime import UTC, datetime

from .s2_v15_policy_data import ARMS

BASE, ADV = "BASE_PROXY", "ADVERSE_PROXY"
LADDER = ("H5", "MECH", "FUSION")


def table(title, note, columns, rows):
    lines = [
        f"## {title}",
        "",
        note,
        "",
        "| " + " | ".join(columns) + " |",
        "|" + "---|" * len(columns),
    ]
    for row in rows:
        if len(row) != len(columns):
            raise ValueError(title)
        lines.append("| " + " | ".join(map(str, row)) + " |")
    return [*lines, ""]


def rho_text(x):
    return "**0 (zero)**" if x["zero"] else f"{x['rho']:.7f}"


def forecast_errors(folds):
    values = [f["l1"][f["family"]]["full"] for f in folds.values()]
    total = sum(v["n"] for v in values)

    def weighted(stage, metric):
        return sum(v["n"] * sum(map(sum, v[stage][metric])) for v in values) / (4 * total)

    return [
        f"{weighted(stage, metric):.6f}"
        for metric in ("mse", "bias")
        for stage in ("raw", "calibrated")
    ]


def summarize(folder, report):
    outer, inner, errors, choices = [], [], [], []
    features, subsets, accounts, models = [], [], [], []
    headline = []
    passed = []
    parity = []
    for stem, grid in report["grids"].items():
        folds = json.loads((folder / grid["folds"]).read_text())
        results = json.loads((folder / grid["economics"]).read_text())
        parity.append(grid["parity"])
        for arm in ("H5", "FUSION"):
            lower = results[arm + "/lower"]
            adv = lower[ADV]
            timing = adv["L2"]["shift_lift"]["7d"]
            headline.append(
                [
                    stem,
                    arm,
                    adv["L2"]["valid"],
                    *[
                        f"{results[arm + '/' + rule][ADV]['L3']['net_return']:+.2%}"
                        for rule in ("raw", "calibrated", "lower", "lower_gate")
                    ],
                    f"{adv['L2']['net']['7d']['mean']:+.6f}",
                    f"{timing['mean']:+.6f} ± {timing['se']:.6f}",
                    adv["L3"]["filled_trades"],
                    adv["L2"]["extensions"]["n"],
                ]
            )
        outer.append([stem, *map(rho_text, grid["rho"].values())])
        for split in folds["H5"]["2026"]["inner"]:
            date = datetime.fromtimestamp(split["boundary_ms"] / 1000, UTC)
            inner.append(
                [
                    stem,
                    date.strftime("%Y-%m"),
                    split["scheduled"],
                    split["mature"],
                    f"{split['momentum_net_r']:.4f}",
                    rho_text(split),
                ]
            )
        for arm in LADDER:
            errors.append([stem, arm, *forecast_errors(folds[arm])])
            for rule in ("raw", "calibrated", "lower", "lower_gate"):
                row = results[arm + "/" + rule]
                l2 = row[ADV]["L2"]
                ext = l2["extensions"]
                shares = l2["shares"]
                fixed = arm + ("/fixed12_gate" if rule.endswith("_gate") else "/fixed12")
                choice = "none" if not ext["n"] else "drop" if row["drop_extension"] else "keep"
                choices.append(
                    [
                        stem,
                        arm + "/" + rule,
                        *[
                            f"{shares[k]:.1%}"
                            for k in ("FLAT", "LONG_12H", "SHORT_12H", "LONG_24H", "SHORT_24H")
                        ],
                        ext["n"],
                        f"{row[BASE]['L2']['extensions']['increment_r']:.3f}",
                        f"{ext['increment_r']:.3f}",
                        f"{ext['slot_charge']:.3f}",
                        f"{row[ADV]['L3']['lead'][fixed]['full_return_lead']:+.2%}",
                        choice,
                    ]
                )
            cuts = results[arm + "/lower"][ADV]["L2"]["subsets"]
            for key, sub in cuts.items():
                measure = sub["net"]["7d"]
                subsets.append(
                    [
                        stem,
                        arm,
                        key,
                        sub["scheduled"],
                        measure["n"],
                        sub["nonflat"],
                        "—" if not measure["n"] else f"{measure['mean']:+.6f}",
                    ]
                )
        for arm in ARMS:

            def performance(rule, arm=arm, results=results):
                adv = results[arm + "/" + rule][ADV]
                return adv["L2"]["net"]["7d"]["mean"], adv["L3"]["net_return"]

            full, gate = performance("lower"), performance("lower_gate")
            ridge, tree = performance("ridge"), performance("tree")
            val = results[arm + "/lower"][ADV]["L2"]
            p = val["shift_lift"]
            gains = results[arm + "/lower"]["parent_gains"]
            losses = ", ".join(
                k.split("/")[0] if k.endswith("/lower") else k for k, ok in gains.items() if not ok
            )
            features.append(
                [
                    stem,
                    arm,
                    f"{full[0]:+.6f}",
                    f"{full[1]:+.2%}",
                    f"{gate[0]:+.6f}",
                    f"{gate[1]:+.2%}",
                    "gain" if gate[0] > full[0] and gate[1] > full[1] else "drop",
                    f"{p['7d']['mean']:+.6f}",
                    f"{p['7d']['se']:.6f}",
                    f"{p['14d']['se']:.6f}",
                    val["rank"],
                    losses or "—",
                ]
            )
            selections = " ".join(
                "R" if f["family"] == "ridge" else "T" for f in folds[arm].values()
            )
            models.append(
                [
                    stem,
                    arm,
                    selections,
                    f"{ridge[0]:+.6f}",
                    f"{tree[0]:+.6f}",
                    f"{ridge[1]:+.2%}",
                    f"{tree[1]:+.2%}",
                    "gain" if tree[0] > ridge[0] and tree[1] > ridge[1] else "drop",
                ]
            )
        for name, row in results.items():
            if row.get("passes_economic_screen"):
                passed.append(stem + " " + name)
            if "/" in name and name.split("/")[0] not in LADDER:
                continue
            b, a = row[BASE]["L3"], row[ADV]["L3"]
            lbwo = {k: v["lbwo_return_lead"] for k, v in a["lead"].items() if "/" not in k}
            worst = min((k for k in lbwo if k != "CASH"), key=lbwo.get)
            state = (
                "peer" if "/" not in name else "review" if row["passes_economic_screen"] else "drop"
            )
            accounts.append(
                [
                    stem,
                    name,
                    f"{b['net_return']:+.2%}",
                    f"{b['max_drawdown']:.2%}",
                    f"{a['net_return']:+.2%}",
                    f"{a['max_drawdown']:.2%}",
                    f"{lbwo['CASH']:+.2%}",
                    f"{lbwo['MOMENTUM']:+.2%}",
                    f"{lbwo['FIXED']:+.2%}",
                    f"{worst} {lbwo[worst]:+.2%}",
                    a["filled_trades"],
                    a["displaced_signals"],
                    f"{b['mark_gap_exposed_trades']}/{a['mark_gap_exposed_trades']}",
                    state,
                ]
            )

    lines = [
        "# H6R2 · Paired entry and extension on exposed DEV",
        "",
        (
            "**Review only** · " + ", ".join(passed)
            if passed
            else "**Retain CASH.** No eligible learned policy clears the economic screen."
        ),
        "",
        (
            "2023-01-01 through April 2026 UTC. Each asset and clock runs separately. "
            "The 2h sensitivity uses current H6 features and the last released UTC 4H mechanism bar. "
            "OOS signals stop at the strict 50h10m cutoff. Realized tails and invalid labels are excluded "
            "from training and L1/L2. EXIT admits L3 signals without future gap filtering."
        ),
        "",
        (
            f"P1-H6R2-01 · {sum(p['n'] for p in parity)} native lifecycle comparisons, "
            f"maximum absolute ΔR {max(p['max_abs_error_r'] for p in parity):.3g}, "
            f"{sum(p['resolution_mismatches'] for p in parity)} timing mismatches. "
            "SHA-256, clock, close and ATR joins checked. All L3 paths use the EXIT fast engine. "
            "Calendar weeks and compounded leave-best-week-out (LBWO) leads use EXIT conventions."
        ),
        "",
        (
            "An eligible rule must beat CASH and simple peers in both accounts, clear CASH and the "
            "19-shift mean under both costs, exceed one weekly SE of adverse timing lift and retain "
            "positive adverse LBWO leads. Exposed mark gaps preclude advancement. Added complexity "
            "requires positive adverse L2 and L3 parent gains. Raw, calibration-only, forced-tree and "
            "single-drop rows are diagnostic. No Holdout test or promotion."
        ),
        "",
    ]
    lines += table(
        "Adverse results by grid",
        "Raw, calibrated, lower and gated columns show independent L3 returns. The last four columns describe the ungated lower rule. Timing lift is paired R/clock versus the shift mean, with one weekly SE. A flat account ties CASH.",
        [
            "Grid",
            "Inputs",
            "Valid",
            "Raw",
            "Calibrated",
            "Lower",
            "Gated",
            "R/clock",
            "Lift ± SE",
            "Fills",
            "24H picks",
        ],
        headline,
    )
    lines += table(
        "Training slot charge ρ",
        "BASE momentum net R per scheduled training clock, floored at zero. The charge never enters NAV.",
        ["Grid", "2023", "2024", "2025", "2026 stub"],
        outer,
    )
    lines += table(
        "L1 · Selected family",
        "Clock-weighted errors over both sides and Y/Z, scored on mature test labels. Bias is forecast minus observed. Fold files retain both models, slopes, intercepts, jackknife SEs and subsets.",
        ["Grid", "Inputs", "Raw MSE", "Cal MSE", "Raw bias", "Cal bias"],
        errors,
    )
    lines += table(
        "Q3 · Does 24H earn its slot?",
        "Shares cover all scheduled clocks. Extension counts and sums use valid selected 24H labels versus 12H on the same side. Drop if either cost fails to cover ρΔB or trails the corresponding fixed-12H account. The last column concerns extension alone. A local keep does not override a failed account screen.",
        [
            "Grid",
            "Rule",
            "Flat",
            "L12",
            "S12",
            "L24",
            "S24",
            "N24",
            "Base ΔR",
            "Adv ΔR",
            "ρΔB",
            "Adv L3 vs 12H",
            "24H",
        ],
        choices,
    )
    lines += table(
        "Q5 · Ladder and single-group drops",
        "Selected family, adverse lower score. Gated rules use the same forecasts and stay flat outside GV ∪ M3. Gate gain requires better R/clock and account return. Full-clock timing lift uses intact within-year day shifts 4, 6, …, 40. Rank 1 is highest among 20. Failed parents include single-drop contrasts for FUSION.",
        [
            "Grid",
            "Inputs",
            "Full R/clock",
            "Full L3",
            "Gate R/clock",
            "Gate L3",
            "Gate",
            "Lift",
            "SE7",
            "SE14",
            "Rank",
            "Failed parents",
        ],
        features,
    )
    lines += table(
        "Ridge versus HistGBDT",
        "R or T by year from 2023 to the stub. Ridge wins within one weekly SE of paired forward utility. Standalone adverse results show whether the tree improves both measures. Gain alone does not qualify a policy.",
        [
            "Grid",
            "Inputs",
            "Forward",
            "Ridge R/clock",
            "Tree R/clock",
            "Ridge L3",
            "Tree L3",
            "Tree",
        ],
        models,
    )
    lines += table(
        "Two populations",
        "Adverse lower rule before gating. Union overlaps the first three rows. R/clock includes flats and genuine nonfills on valid clocks. No subset-specific training.",
        ["Grid", "Inputs", "Subset", "Scheduled", "Valid", "Nonflat", "R/clock"],
        subsets,
    )
    lines += table(
        "EXIT L3 · 10,000 USDT and 1% pre-order NAV risk",
        "Path-complete drawdown and paired adverse LBWO return differences. Worst peer is the minimum LBWO lead against all noncash simple comparators, including self for peer rows. Gap counts are BASE/ADVERSE. The economics files contain all arms, weekly returns, individual peer leads, turnover, funding, margin-hours and gap timestamps.",
        [
            "Grid",
            "Rule",
            "Base",
            "Base DD",
            "Adv",
            "Adv DD",
            "LBWO cash",
            "LBWO mom",
            "LBWO fixed",
            "Worst peer",
            "Adv fills",
            "Displaced",
            "Gaps",
            "Decision",
        ],
        accounts,
    )
    lines += table(
        "Inner training charges",
        "Each quarterly boundary appears once per grid. Later expanding outer folds reuse the same earlier validations.",
        ["Grid", "Validation begins", "Scheduled", "Mature", "Momentum R", "ρ"],
        inner,
    )
    (folder / "SUMMARY.md").write_text("\n".join(lines) + "\n")
