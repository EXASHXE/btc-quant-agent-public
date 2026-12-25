"""Run serially with flock -x -w 180 /tmp/quant-wave-d-heavy.lock python -m quant_research.r22.s2_v15_cont_run."""

import argparse
import json

import numpy as np

from .s2_v15_cont_contracts import (
    AGES,
    ASSETS,
    COSTS,
    LEADERS,
    OUT,
    PURGE,
    RULES,
    SIDES,
    sha,
    tracks,
)
from .s2_v15_cont_eval import CASH, MOM, REFERENCE, build_controls, evaluate, verdict
from .s2_v15_cont_exec import schedule
from .s2_v15_cont_labels import FEATURES, build_shadow
from .s2_v15_exec_contracts import DEV_CUTOFF_MS, MS_4H, OOS_START_MS
from .s2_v15_exit_eval import EXIT_MANAGERS, OOS_FULL_DAY_END_EXCL_MS
from .s2_v15_risk_reval_contracts import (
    RISK_REVAL_CACHE_DIR,
    V15_RISK_25_LEV_5,
    check_host_memory,
    enforce_r5_host_env,
    write_json_strict,
)

BASE, ADV = COSTS
Q40, GV = LEADERS


def pct(x):
    return f"{x:.1%}" if x is not None else "—"


def num(x):
    return f"{x:.4f}" if x is not None else "—"


def describe(asset, report):
    verdict = report["verdict"]
    primary = verdict["primary"]
    streams = report["streams"]
    q = streams[Q40]
    q4 = q[primary]
    folds = report["models"][tracks(asset)[0]][BASE]["outer"]
    one = q4["L1"][BASE]
    passed = verdict["advance"]
    decision = (
        "Advance X4 on " + ", ".join(passed)
        if passed
        else "Drop X4. Keep X3 as the only adaptive JOINT candidate alongside X0 and cash"
    )
    lines = [
        f"## {asset} · {primary}",
        "",
        f"**{decision}.**",
        "",
        "Outer BASE calibration slopes for 2023 / 2024 / 2025 / 2026 are "
        + " / ".join(num(v["calibration"]["slope"]) for v in folds.values())
        + ". The corresponding momentum charges are "
        + " / ".join(num(v["rho"]["rho"]) for v in folds.values())
        + ".",
        "",
        "### Q40 breakout comparison",
        "",
        (
            "L2 is mean R per scheduled clock. L3 shows compounded return and adverse maximum drawdown. "
            "The last two columns measure BASE shadow decisions on supported live forks."
        ),
        "",
        "| Manager | L2 base | L2 adv | L3 base | L3 adv | DD adv | EXIT | X3 agreement |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for m in (CASH, MOM, *EXIT_MANAGERS, *(f"{t}__{r}" for t in tracks(asset) for r in RULES)):
        row = q[m]
        two, three = row["L2"], row["L3"]
        entry = row["L1"][BASE] if row["L1"] else {}
        ex = one["x3_exit_rate"] if m == "X3" else entry.get("exit_rate")
        lines.append(
            f"| {m} | {num(two[BASE]['vs_cash']['mean'])} | {num(two[ADV]['vs_cash']['mean'])} "
            f"| {pct(three[BASE]['net_return'])} | {pct(three[ADV]['net_return'])} "
            f"| {pct(three[ADV]['max_drawdown'])} | {pct(ex)} | {pct(entry.get('x3_agreement'))} |"
        )
    lines += [
        "",
        (
            f"BASE Q40 has {one['n']:,} labeled forks. Calibrated MSE {num(one['mse_cal'])} "
            f"vs training mean {num(one['mse_constant'])}. Mean realized dV on HOLD {num(one['hold_dv'])} "
            f"and EXIT {num(one['exit_dv'])}. OOS raw slope {num(one['oos_raw_slope'])}, intercept {num(one['oos_raw_intercept'])}. Fitting adverse labels flips {pct(one['adverse_fit_disagreement'])} of decisions."
        ),
        "",
        "EXIT at 4 / 8 / 12 / 16 / 20H is "
        + " / ".join(pct(one["exit_by_age"][str(a)]) for a in AGES)
        + ".",
        "",
        "X3 at the same checkpoints exits "
        + " / ".join(pct(one["x3_exit_by_age"][str(a)]) for a in AGES)
        + ".",
        "",
        "### Primary X4 across entries under adverse costs",
        "",
        "LBWO removes the strongest week of the paired lead. Rank 1 beats all 19 shifts. The null applies only to Q40 and GV.",
        "",
        "| Entry | R/clock | Δ vs 24H | Δ vs X3 | Null rank /20 | Null lift ± weekly SE | Return | X3 return | LBWO vs 24H | LBWO vs X3 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sid in (*LEADERS, *(k for k in streams if k not in LEADERS)):
        row = streams[sid][primary]
        two, three = row["L2"][ADV], row["L3"][ADV]
        null = two.get("null")
        rank = null["cand_rank_of_20"] if null else "—"
        lift = f"{null['paired_lift_r']:.5f} ± {null['se_7d']:.5f}" if null else "—"
        lines.append(
            f"| {sid} | {num(two['vs_cash']['mean'])} | {num(two['vs_X0@24H']['mean'])} "
            f"| {num(two['vs_X3']['mean'])} | {rank} | {lift} | {pct(three['net_return'])} "
            f"| {pct(streams[sid]['X3']['L3'][ADV]['net_return'])} "
            f"| {pct(three['lbwo']['X0@24H']['lbwo_return_lead'])} "
            f"| {pct(three['lbwo']['X3']['lbwo_return_lead'])} |"
        )
    three = q4["L3"][ADV]
    lev = three["actual_leverage"]
    lines += [
        "",
        (
            f"Adverse Q40 stub return {pct(three['stub_2026_return'])}, DD {pct(three['stub_2026_max_drawdown'])}. "
            f"Filled leverage mean / p90 / max {lev['mean']:.2f} / {lev['p90']:.2f} / {lev['max']:.2f}×, "
            f"cap {pct(lev['at_cap_rate'])}, clipped {pct(three['capacity_clipped_rate'])}."
        ),
        "",
    ]
    if one["hold_n"] == 0:
        lines.extend(
            [
                "No Q40 HOLD decisions were observed. The lower rule exited at the first live checkpoint.",
                "",
            ]
        )
    if asset == "SOLUSDT":
        exposed = sorted(
            {
                f"{v['policy']} ({v['mark_gap_exposed_count']})"
                for rows in streams.values()
                for row in rows.values()
                for v in row["L3"].values()
                if v["mark_gap_exposed_count"]
            }
        )
        lines.extend(
            [
                "November 2023 SOL mark gap exposures by account, counting each shared peer once — "
                + (", ".join(exposed) or "zero across all accounts")
                + ".",
                "",
            ]
        )
    return lines


def verify_export(asset):
    file = OUT / f"x4_oos_decisions_{asset}_0h.npz"
    times = np.arange(OOS_START_MS, OOS_FULL_DAY_END_EXCL_MS, MS_4H)
    with np.load(file, allow_pickle=False) as f:
        np.testing.assert_array_equal(f["origin_ms"], times)
        np.testing.assert_array_equal(f["sides"], SIDES)
        np.testing.assert_array_equal(f["ages_h"], AGES)
        if np.any(times + PURGE >= DEV_CUTOFF_MS) or len(f.files) != 3 + 2 * len(
            tracks(asset)
        ) * len(RULES):
            raise ValueError("Invalid export calendar or track count")
        for track in tracks(asset):
            for rule in RULES:
                key = track + "__" + rule
                a = f[key + "_action"]
                if a.shape != (len(times), 2, 5) or not np.isin(a, (-1, 0, 1)).all():
                    raise ValueError(key)
                np.testing.assert_array_equal(schedule(a), f[key + "_exit_h"])
    return file


def publish():
    assets = {a: json.loads((OUT / f"report_{a}.json").read_text()) for a in ASSETS}
    for asset, data in assets.items():
        data["verdict"] = verdict(asset, data["streams"])
    files = [verify_export(a) for a in ASSETS]
    episodes = [
        v for a in assets.values() for c in a["episode_parity"].values() for v in c.values()
    ]
    accounts = [v for a in assets.values() for v in a["l3_parity"].values()]
    mismatches = sum(v["mismatches"] for v in episodes + accounts)
    if mismatches or len(accounts) != 2 * sum(len(tracks(a)) for a in ASSETS):
        raise ValueError("Incomplete X4 parity evidence")
    samples = sum(v["n"] for v in episodes)

    resources = [r for a in assets.values() for r in a["resources"].values()]
    runtime = round(sum(r["runtime_s"] for r in resources), 2)
    peak = max(r["peak_rss_mib"] for r in resources)
    oom = sum(r["oom_kill_delta"] for r in resources)
    report = {
        "assets": assets,
        "config": V15_RISK_25_LEV_5.as_dict(),
        "clock_shift_h": 0,
        "start_ms": OOS_START_MS,
        "end_origin_exclusive_ms": OOS_FULL_DAY_END_EXCL_MS,
        "purge_ms": PURGE,
        "holdout_locked_ms": DEV_CUTOFF_MS,
        "runtime_s": runtime,
        "peak_rss_mib": peak,
        "oom_kill_delta": oom,
        "features": FEATURES,
        "parity": {"episodes": samples, "full_accounts": len(accounts), "mismatches": mismatches},
        "state": "Channel and ATR frozen at entry. RV is the root sum of 48 squared 5-minute price changes in entry ATR units. Dislocation is signed completed mark minus perp in entry ATR units.",
        "training": "Expanding annual fits. Inner quarterly forward MSE from 2022 Q3. Ridge penalty on mean loss with free intercept. Jackknife by UTC 7-day origin block. LOWER holds iff calibrated mean exceeds one SE.",
        "cost_order": COSTS,
        "scope": "DEV only. Holdout locked. No Registry, live services, or private data. OOS decisions for offline JOINT only.",
        "rho": "BASE 12H momentum single-slot, per mature scheduled clock, floored at zero",
        "fit": "BASE reference ticket and state. ADVERSE label refit diagnostic only. L1 MSE uses cost-specific fits, decision splits use BASE actions for both costs.",
        "gate": "An asset advances if primary LOWER passes on Q40 or GV. At both costs, L2 must beat cash and the shift mean. L3 must beat cash, momentum, fixed and selected X0, and X3. Adverse L2 must also beat X0 and X3, with shift lift above one weekly SE. Adverse L3 leads must survive removal of the best week.",
    }
    write_json_strict(OUT / "cont_dev_report.json", report)
    lines = [
        "# V15-CONT · supervised continuation on exposed DEV",
        "",
        (
            "Each asset starts with 10,000 USDT. Risk is 2.5% of NAV with a 5× cap. L2 uses a 250 USDT budget. "
            "The 0h grid covers 7,284 scheduled origins from January 2023 through April 28, 2026. All resolutions precede May 1. "
            "The 50h10m purge excludes the last 12 origins from every account. Published risk-revalidation L2 controls match exactly. "
            "The JSON retains original L3 returns for comparison with the matched reruns."
        ),
        "",
        "JOINT decisions — "
        + ", ".join(
            f"{a} {'advance' if d['verdict']['advance'] else 'drop'} X4" for a, d in assets.items()
        )
        + ".",
        "",
        report["gate"],
        "",
        (
            "ETH and BTC use all-clock training for the primary model. SOL uses M1 breakouts only. CAL and RAW are diagnostics. "
            "L1 uses live shadow forks, including ones a prior EXIT would suppress in replay. "
            "A fixed BASE decision tape drives both cost paths. The actual account sizes each entry from current NAV."
        ),
        "",
        f"Native lifecycle parity covered {samples} sampled X4 episodes and {len(accounts)} Q40 accounts across both costs with {mismatches} mismatches.",
        "",
        f"Serial shard compute {runtime:.1f} s, peak RSS {peak:.1f} MiB, host OOM kill delta {oom}.",
        "",
    ]
    with (OUT / "exploration_log.jsonl").open("w", encoding="utf-8") as log:
        for asset, data in assets.items():
            lines.extend(describe(asset, data))
            for sid, managers in data["streams"].items():
                for m, row in managers.items():
                    record = {
                        "asset": asset,
                        "stream": sid,
                        "manager": m,
                        "primary": m == data["verdict"]["primary"],
                        "r_clock": [row["L2"][c]["vs_cash"]["mean"] for c in COSTS],
                        "returns": [row["L3"][c]["net_return"] for c in COSTS],
                        "adv_dd": row["L3"][ADV]["max_drawdown"],
                        "adv_rank": row["L2"][ADV].get("null", {}).get("cand_rank_of_20"),
                    }
                    log.write(json.dumps(record, allow_nan=False) + "\n")
    (OUT / "SUMMARY.md").write_text("\n".join(lines), encoding="utf-8")
    files += [OUT / n for n in ("SUMMARY.md", "cont_dev_report.json", "exploration_log.jsonl")]
    write_json_strict(
        OUT / "manifest.json",
        {
            "sha256": {f.name: sha(f) for f in files},
            "inputs": {
                f.name: sha(f)
                for f in [REFERENCE, *(RISK_REVAL_CACHE_DIR / f"{a}_0h.npz" for a in ASSETS)]
            },
            "decision_cost": BASE,
            "tracks": {a: tracks(a) for a in ASSETS},
            "schema": "origin_ms[n] UTC, sides[+1,-1], ages_h[4,8,12,16,20]. <track>__<rule>_action[n,2,5] = 1 HOLD, 0 EXIT, -1 absent (no live state or outside SOL scope). _exit_h[n,2] is first EXIT else 24, subject to prior stop. Use only on evaluated streams or their shift destinations for SOL. Never filter entries on future checkpoint availability. Ignore instructions after the first EXIT or stop.",
            "rules": RULES,
            "verdicts": {a: v["verdict"] for a, v in assets.items()},
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--stage", choices=("shadow", "controls", "evaluate", "publish", "all"), default="all"
    )
    parser.add_argument("--asset", choices=ASSETS)
    args = parser.parse_args()
    enforce_r5_host_env()
    check_host_memory()
    for asset in [args.asset] if args.asset else ASSETS:
        for stage, fn in (
            ("shadow", build_shadow),
            ("controls", build_controls),
            ("evaluate", evaluate),
        ):
            if args.stage in (stage, "all"):
                fn(asset)
    if args.stage == "publish" or (args.stage == "all" and not args.asset):
        publish()


if __name__ == "__main__":
    main()
