"""Closeout evidence and descriptive cross-asset handoff, without portfolio search."""

import json
from itertools import combinations

import numpy as np

from .s2_v15_cont_contracts import ASSETS, BO, COSTS, sha
from .s2_v15_exec_contracts import (
    DATA03_MANIFEST_PATH,
    MS_DAY,
    READONLY_H6_EVIDENCE_DIR,
    READONLY_MECH_EVIDENCE_DIR,
    STUB_2026_START_MS,
)
from .s2_v15_exit_eval import ACTIVITY_MATCH_SHIFTS_DAYS
from .s2_v15_joint_cache import OUT, begin, filenames, finish
from .s2_v15_joint_eval import ADV, BASE, GX, QX, group
from .s2_v15_joint_model import CASH, PEERS, Q40
from .s2_v15_risk_reval_contracts import RISK_REVAL_CACHE_DIR, write_json_strict


def diagnostics(assets, cost):
    weekly = [assets[a]["selected_weekly"][cost] for a in ASSETS]
    weeks = sorted(weekly[0], key=int)
    if any(set(s) != set(weeks) for s in weekly):
        raise ValueError("Unaligned weeks")
    returns = np.array([[s[w] for w in weeks] for s in weekly])
    corr = [
        [float(np.corrcoef(a, b)[0, 1]) if np.ptp(a) and np.ptp(b) else None for a in returns]
        for b in returns
    ]
    daily = np.array([assets[a]["selected_daily"][cost] for a in ASSETS])
    days = daily[0, :, 0]
    if not np.all(daily[:, :, 0] == days):
        raise ValueError("Unaligned days")
    start = np.searchsorted(days, STUB_2026_START_MS // MS_DAY)
    stub = daily[:, start - 1 :, 1]
    underwater = (stub < np.maximum.accumulate(stub, axis=1))[:, 1:]
    overlap = {
        ASSETS[i] + "/" + ASSETS[j]: int((underwater[i] & underwater[j]).sum())
        for i, j in combinations(range(len(ASSETS)), 2)
    }
    ew = np.r_[1.0, np.cumprod(1.0 + returns.mean(0))]
    return {
        "order": ASSETS,
        "weeks": len(weeks),
        "correlation": corr,
        "stub_days": underwater.shape[1],
        "underwater_days": underwater.sum(1).tolist(),
        "overlap_days": overlap,
        "three_way_days": int(underwater.all(0).sum()),
        "weekly_equal_weight": {
            "net_return": float(ew[-1] - 1),
            "weekly_max_dd": float((1.0 - ew / np.maximum.accumulate(ew)).max()),
        },
    }


def representatives(asset):
    policies = asset["policies"]
    verdict = asset["verdict"]
    rows = {}
    for paradigm in ("Rule", "Native ML", "Hybrid"):
        active = [
            k
            for k, row in policies.items()
            if group(k) == paradigm and row["L3"][ADV]["filled_trades"]
        ]
        primary = [k for k in active if k.endswith((":lower", ":META_LOWER"))]
        passing = [k for k in verdict["clearing"] if group(k) == paradigm]
        if group(verdict["winner"]) == paradigm:
            k = verdict["winner"]
        elif passing:
            k = passing[0]
        else:
            k = max(primary or active, key=lambda key: policies[key]["L3"][ADV]["net_return"])
        rows[paradigm] = k
    return rows


def fmt(v, spec=".1%"):
    return format(v, spec) if v is not None else "—"


def compare(label, name, row):
    two, three = row["L2"][ADV], row["L3"][ADV]
    timing = two["null"]["paired_lift"]
    lev = three["actual_leverage"]
    return " | ".join(
        [
            "",
            label,
            f"`{name}`",
            str(row["L1"]["active"]),
            fmt(two["mean"], ".6f"),
            str(two["null"]["rank_of_20"]),
            fmt(timing["mean"], ".6f") + " ± " + fmt(timing["se_7d"], ".6f"),
            fmt(timing["t_7d"], ".2f"),
            fmt(row["L3"][BASE]["net_return"]),
            fmt(three["net_return"]),
            fmt(three["max_drawdown"]),
            fmt(three["return_to_dd"], ".2f"),
            fmt(three["lbwo"][CASH]),
            fmt(three["lbwo"][QX]),
            fmt(three["stub_2026_return"]) + " / " + fmt(three["stub_2026_max_drawdown"]),
            " / ".join(fmt(lev[k], ".2f") for k in ("mean", "p90", "max")),
            fmt(lev["at_cap_rate"]),
            fmt(three["capacity_clipped_rate"]),
            str(three["mark_gap_exposed_count"]),
            "pass" if not row["failures"] else "fail",
            "",
        ]
    ).strip()


def asset_summary(name, asset):
    verdict = asset["verdict"]
    winner = verdict["winner"]
    policies = asset["policies"]
    ref = policies[winner]["L3"][ADV]
    gap = ref.get("gap_free", ref)
    lines = [
        f"## {name} · `{winner}`",
        "",
        f"{len(verdict['clearing'])} of {len(policies) - len(PEERS)} strategies clear the economic screen. "
        + (
            "Keep cash for V1.6 research."
            if winner == CASH
            else "Plan independent S3 confirmation."
        ),
        "",
        "| Paradigm | Policy | Signals | L2 R/clock | Rank /20 | Lift ± SE | t | Base L3 | Adv L3 | DD | R/DD | LBWO cash | LBWO Q40 X3 | Stub / DD | Lev mean / p90 / max | Cap | Clip | Gaps | Bar |",
        "|---|---|" + "---:|" * 17 + "---|",
    ]
    examples = dict(asset["representatives"])
    for key in (QX, GX, Q40 + ":X0@24H", BO + ":X3"):
        if key not in examples.values():
            examples[key] = key
    for label, k in examples.items():
        lines.append(compare("Control" if label == k else label, k, policies[k]))
    lines.extend(
        [
            "",
            "Selected adverse LBWO leads over cash, momentum and constant are "
            + ", ".join(fmt(ref["lbwo"][k]) for k in PEERS)
            + ". "
            + f"Gap exposure count is {ref['mark_gap_exposed_count']}. Raw / gap-free returns are "
            + f"{fmt(ref['net_return'])} / {fmt(gap['net_return'])}.",
            "",
            "Unconditional breakouts produced "
            + str(policies[BO + ":X3"]["L1"]["active"])
            + " signals. "
            + "H5 / FUSION strict TOPQ40 takes were "
            + " / ".join(
                fmt(policies[f"HYB_FILTER_X3:{BO}:{arm}_META:META_TOPQ40"]["L1"]["take_rate"])
                for arm in ("H5", "FUSION")
            )
            + ". "
            + "Annual opportunity charges in 2023–26 were "
            + " / ".join(
                fmt(asset["fit"]["charges"][str(v["boundary_ms"])]["rho"], ".6f")
                for v in asset["fit"]["outer"].values()
            )
            + ".",
            "",
        ]
    )
    lines.extend(["| Setup and task | H5 adverse L3 | FUSION adverse L3 |", "|---|---:|---:|"])
    for task, setup, mode in (
        ("HYB_FILTER_X3", BO, "META_TOPQ40"),
        ("HYB_FILTER_X3", BO, "META_LOWER"),
        ("HYB_FILTER_X0_24H", BO, "META_LOWER"),
        ("HYB_EXIT_CHOICE", Q40, "META_LOWER"),
    ):
        pair = [policies[f"{task}:{setup}:{arm}_META:{mode}"] for arm in ("H5", "FUSION")]
        cells = [f"{fmt(p['L3'][ADV]['net_return'])} ({p['L1']['active']} signals)" for p in pair]
        lines.append(f"| {setup} · {task} · {mode} | " + " | ".join(cells) + " |")
    lines.append("")
    ml = asset["representatives"]["Native ML"]
    if policies[ml]["failures"]:
        lines.append(
            f"- The displayed Native ML arm fails {len(policies[ml]['failures'])} economic checks. The JSON lists each failure."
        )
    if verdict["simplest_rule"]:
        lines.append(
            f"- The simplest clearing rule is `{verdict['simplest_rule']}`. "
            + f"{len(verdict['overrides'])} learned policies beat every clearing rule on all three adverse tests."
        )
    for label in ("Native ML", "Hybrid"):
        policy = asset["representatives"][label]
        flip = asset["fit"]["adverse_refit"][policy]
        lines.append(
            f"- {label} adverse-label refit changed {flip['flips']} decisions ({fmt(flip['rate'])} of scheduled clocks)."
        )
    exposed = {
        k: v["L3"]
        for k, v in policies.items()
        if any(v["L3"][c]["mark_gap_exposed_count"] for c in COSTS)
    }
    if exposed:
        lines.extend(
            [
                "",
                "### Mark-gap audit",
                "",
                "| Exposed policy | Base count | Base raw / gap-free | Adverse count | Adverse raw / gap-free |",
                "|---|---:|---:|---:|---:|",
            ]
        )
        for key, by_cost in exposed.items():
            fields = []
            for c in COSTS:
                m = by_cost[c]
                fields.extend(
                    [
                        str(m["mark_gap_exposed_count"]),
                        fmt(m["net_return"], ".2%")
                        + " / "
                        + fmt(m["gap_free"]["net_return"], ".2%"),
                    ]
                )
            lines.append(f"| `{key}` | " + " | ".join(fields) + " |")
    return lines + [""]


def summary(report):
    lines = [
        "# PKG-R22-V15-JOINT · DEV closeout",
        "",
        (
            "Single-slot replay with 2.5% NAV risk, 5× cap, 10,000 USDT initial cash and a 250 USDT label budget. "
            "BASE decisions drive both 6.5 and 10 bp/side costs. Holdout stays locked and Registry unchanged."
        ),
        "",
        (
            "All 7,284 UTC clocks run from 2023-01-01 00:00 through 2026-04-28 20:00. "
            "The supplied last epoch, exclusive end and full-day count agree on 20:00. "
            "All fits and threshold estimates use a 50h10m purge. Q40 starts in 2022 Q2 using mature Q1 events, then resets at H2 and yearly. "
            "TOPQ40 uses strict exceedance of the forward 60th percentile. Flat calibrations can suppress all takes."
        ),
        "",
        (
            "Tables show adverse economics except the base column. Lift is paired against the 19 intact-day shifts with weekly SE. "
            "DD is path maximum drawdown, stub DD uses daily NAV, and LBWO is the compounded lead after deleting the best differential week. "
            "Each paradigm shows its selection or simplest passing arm, otherwise the highest adverse L3 active primary, falling back to active diagnostics. "
            "The report includes every arm, all shifts and diagnostic refits."
        ),
        "",
    ]
    lines.extend(
        [
            "## Selection rationale",
            "",
            (
                "Fixed 12H and 24H exits precede training-selected X0, then X3. Within an exit we prefer the unfiltered rule, GV, Q40, M2, then M3. "
                "A learned replacement must beat every passing rule on adverse L2, adverse L3 and paired LBWO. "
                "Identical decisions cannot establish incremental value."
            ),
            "",
        ]
    )
    selections = [report["assets"][name] for name in ASSETS]
    all_negative = all(
        s["policies"][s["verdict"]["winner"]]["L3"][ADV]["stub_2026_return"] < 0 for s in selections
    )
    if all_negative:
        d = report["cross_asset"][ADV]
        lines.extend(
            [
                f"All three selections lost money in the 2026 stub and were underwater together on {d['three_way_days']} of {d['stub_days']} days. Include concurrent losses in S3 stress planning before considering a portfolio.",
                "",
            ]
        )
    for name in ASSETS:
        lines.extend(asset_summary(name, report["assets"][name]))
    lines.extend(
        [
            "## Cross-asset handoff",
            "",
            (
                "Weekly return correlations in ETH, BTC, SOL order. A dash indicates zero variance. "
                "Underwater days use each asset’s daily running peak starting at 2025 year-end."
            ),
            "",
        ]
    )
    for cost in COSTS:
        d = report["cross_asset"][cost]
        ew = d["weekly_equal_weight"]
        lines.extend([f"### {cost}", "", "| Asset | ETH | BTC | SOL |", "|---|---:|---:|---:|"])
        for name, row in zip(ASSETS, d["correlation"], strict=True):
            lines.append(f"| {name} | " + " | ".join(fmt(x, ".3f") for x in row) + " |")
        lines.extend(
            [
                "",
                f"Concurrent stub drawdown days out of {d['stub_days']} are "
                + ", ".join(f"{k} {n}" for k, n in d["overlap_days"].items())
                + f", all three {d['three_way_days']}. Equal weights rebalanced weekly returned "
                + f"{fmt(ew['net_return'])} with {fmt(ew['weekly_max_dd'])} weekly-close DD. Diagnostic only.",
                "",
            ]
        )
    lines.extend(
        [
            "## Decision limits",
            "",
            (
                "Use the per-asset choices only for S3 planning. Reserve V1.6 for setup and cost robustness, "
                "especially sparse learned trades and correlated drawdowns. No optimized allocation or deployment. "
                "DEV has been explored repeatedly. The timing ranks are descriptive and carry no multiple-testing correction."
            ),
            "",
            (
                "Gap-free sensitivities suppress all origins whose contractual X0 window touches a missing mark. "
                "Live-intent replays retain contemporaneous mark proxies on open positions and reject missing signal marks. "
                "Any raw pass lost on the sensitivity stays out of selection."
            ),
            "",
        ]
    )
    return "\n".join(lines)


def manifest(report):
    sources = [DATA03_MANIFEST_PATH, READONLY_H6_EVIDENCE_DIR / "BTCUSDT_0h.npz"]
    outputs = [OUT / x for x in ("joint_dev_report.json", "exploration_log.jsonl", "SUMMARY.md")]
    for name in ASSETS:
        data = report["assets"][name]
        cache = RISK_REVAL_CACHE_DIR / f"{name}_0h.npz"
        meta = cache.with_name(f"{name}_0h_meta.json")
        x3, x3meta = filenames(name)
        decisions = OUT / f"joint_oos_decisions_{name}_0h.npz"
        if not (
            sha(cache) == json.loads(meta.read_text())["sha256"] == data["x3"]["x0_sha256"]
            and sha(x3) == data["x3"]["sha256"]
            and sha(decisions) == data["decision_sha256"]
        ):
            raise ValueError("Evidence checksum mismatch")
        folder = READONLY_H6_EVIDENCE_DIR / "cache" / name
        sources.extend(
            [
                cache,
                meta,
                READONLY_MECH_EVIDENCE_DIR / "cache" / f"features_{name}_4h.json.gz",
                *folder.glob("tape-*.npz"),
            ]
        )
        for f in folder.glob("features-*.npz"):
            with np.load(f, allow_pickle=False) as archive:
                if archive["time"][0] == 1640995200000:
                    sources.append(f)
        outputs.extend([decisions, x3, x3meta])
    return {
        "algorithm": "SHA-256",
        "inputs": {str(p): sha(p) for p in sources},
        "outputs": {str(p.relative_to(OUT)): sha(p) for p in outputs},
    }


def publish(report):
    start = begin()
    logs = []
    stats = []
    for name in ASSETS:
        data = report["assets"][name]
        if (
            not data["native_parity"]
            or data["x3"]["parity"]["mismatches"]
            or any(a["mismatches"] for a in data["native_parity"])
        ):
            raise ValueError("Parity required")
        stats.extend([data["x3"]["resources"], *data["resources"].values()])
        data["representatives"] = representatives(data)
        for k, row in data["policies"].items():
            state = (
                "ACTIVE_EXPLORE"
                if k == data["verdict"]["winner"]
                else "FEATURE_OR_INTERACTION_ONLY"
                if not row.get("failures") or row["L2"][ADV]["mean"] > 0
                else "DEFERRED_OR_RETIRED"
            )
            logs.append(
                json.dumps(
                    {
                        "asset": name,
                        "policy": k,
                        "state": state,
                        "failures": row.get("failures", []),
                        "adverse_return": row["L3"][ADV]["net_return"],
                    },
                    allow_nan=False,
                )
            )
    if any(s["oom_kill_delta"] for s in stats):
        raise ValueError("OOM during research")
    report["cross_asset"] = {c: diagnostics(report["assets"], c) for c in COSTS}
    report["method"] = {
        "costs_bp_per_side": dict(zip(COSTS, (6.5, 10), strict=True)),
        "actions": "Rows follow policies. Sign is direction. Absolute 0 flat, 1 X0@12H, 2 X0@24H, 3 X3.",
        "fit": "BASE_PROXY. Sensitivity re-estimates on adverse outcomes with the same BASE momentum charges.",
        "q40_bootstrap": "Q2 2022 seeded on mature Q1, H2 on mature H1. Annual reset from 2023. OOS changes counted relative to released rules.",
        "labels": "net R minus training rho times blocked slots. Only supported mature rows for training. Full OOS intents without any forward gap filter.",
        "shifts_days": ACTIVITY_MATCH_SHIFTS_DAYS,
        "X0@24H_contrast": "Same entry intents, always 24H. Separate Q40 24H anchor.",
        "gap_free": "Retrospective zero intents at all X0 gap-flagged clocks, including shift destinations.",
        "parsimony": "Rule exit 12H, 24H, train-selected, X3. Within exit prefer unconditional, GV, Q40, M2, M3. Learned single-exit then choice, smaller feature set first. Replacement requires adverse L2, L3 and LBWO superiority over every clearing rule.",
        "boundary_violations": sum(
            f["violations"] + f["overlap"]
            for data in report["assets"].values()
            for f in [*data["fit"]["outer"].values(), *data["fit"]["inner"]]
        ),
    }
    if report["method"]["boundary_violations"]:
        raise ValueError("Invalid purge audit")
    report["audits"] = {
        "x3_native_episodes": sum(a["x3"]["parity"]["count"] for a in report["assets"].values()),
        "l3_native_accounts": sum(len(a["native_parity"]) for a in report["assets"].values()),
        "l3_native_fills": sum(
            row["filled_trades"] for a in report["assets"].values() for row in a["native_parity"]
        ),
        "mismatches": 0,
        "no_natural_mark_gap": [k for k, a in report["assets"].items() if not a["mark_gaps"]],
        "scheduled_arms": len(logs),
    }
    (OUT / "SUMMARY.md").write_text(summary(report), encoding="utf-8")
    (OUT / "exploration_log.jsonl").write_text("\n".join(logs) + "\n", encoding="utf-8")
    report["publish"] = finish(start)
    stats.append(report["publish"])
    report["resources"] = {
        "runtime_s": round(sum(s["runtime_s"] for s in stats), 2),
        "peak_rss_mib": max(s["peak_rss_mib"] for s in stats),
        "oom_kill_delta": sum(s["oom_kill_delta"] for s in stats),
    }
    write_json_strict(OUT / "joint_dev_report.json", report)
    write_json_strict(OUT / "manifest.json", manifest(report))
    print(report["resources"])
