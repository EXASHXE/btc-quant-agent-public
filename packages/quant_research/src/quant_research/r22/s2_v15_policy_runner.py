"""Run one locked, sequential DEV study after V15-EXIT publishes the canonical cache."""

import json
import os
import resource
import time

import numpy as np

from .s2_h6_data import ASSETS, END, ROOT
from .s2_v15_policy_account import Replay
from .s2_v15_policy_data import (
    ARMS,
    OUTPUT,
    SHARED,
    VERSION,
    load_x0,
    manifest,
    populations,
    released,
)
from .s2_v15_policy_evaluation import COSTS, account, l1, l2, lead
from .s2_v15_policy_fit import fit_arm, mature, targets
from .s2_v15_policy_parity import single


def predictions(d, f, folder, stem):
    all_actions = {}
    all_rho = []
    rows = []
    fold_info = {}
    valid = mature(d, END)
    subsets = populations(f)
    for arm in ARMS:
        fold_info[arm] = {}
        actions = {}
        for year, test, signals, estimates, info in fit_arm(d, f, arm):
            rho = info["charge"]["rho"]
            if arm == "H5":
                all_rho.append(np.full(len(test), rho))
                rows.append(test)
            truth = targets(d, test, rho)
            masks = {"full": valid[test], **{k: v[test] & valid[test] for k, v in subsets.items()}}
            info["l1"] = {
                family: {k: l1(values, truth, m) for k, m in masks.items()}
                for family, values in estimates.items()
            }
            fold_info[arm][year] = info
            for key, value in signals.items():
                if key.isupper():
                    name = key
                else:
                    name = arm + "/" + key
                actions.setdefault(name, []).append(value)
            np.savez_compressed(
                folder / f"{stem}_{year}_{arm}.npz",
                time=d["time"][test],
                valid=valid[test],
                actual=truth,
                **{
                    family + "_" + key: a
                    for family, values in estimates.items()
                    for key, a in zip(("raw", "calibrated", "se"), values, strict=True)
                },
                **signals,
            )
        all_actions.update({k: np.concatenate(a) for k, a in actions.items()})
    return np.concatenate(rows), np.concatenate(all_rho), all_actions, fold_info


def parents(name):
    if "/" not in name:
        return []
    arm, rule = name.split("/")
    result = []
    if rule.endswith("_gate"):
        result.append(arm + "/" + rule.removesuffix("_gate"))
    if rule.startswith(("tree", "lower")):
        result.append(arm + "/" + rule.replace("tree", "ridge").replace("lower", "ridge"))
    if arm in ("MECH", "FUSION"):
        result.append(("H5" if arm == "MECH" else "MECH") + "/" + rule)
    if arm == "FUSION":
        result.extend(k + "/" + rule for k in ARMS if k.startswith("DROP_"))
    return result


def evaluate(d, f, idx, rho, signals, replay):
    valid = mature(d, END)[idx]
    pop = {k: v[idx] for k, v in populations(f).items()}
    peers = [k for k in signals if "/" not in k]
    results = {}
    for cost in COSTS:
        accounts = {}
        memo = {}
        for name, actions in signals.items():
            key = actions.tobytes()
            if key not in memo:
                memo[key] = account(d, idx, actions, cost, replay)
            accounts[name] = memo[key].copy()
        for name, actions in signals.items():
            compare = set(peers + parents(name))
            if "/" in name:
                arm, rule = name.split("/")
                fixed = arm + ("/fixed12_gate" if rule.endswith("_gate") else "/fixed12")
                compare.add(fixed)
            level2 = l2(
                d, idx, valid, actions, cost, rho, pop, {k: signals[k] for k in sorted(compare)}
            )
            level3 = accounts[name]
            level3["lead"] = {k: lead(level3, accounts[k]) for k in sorted(compare)}
            results.setdefault(name, {})[cost] = {"L2": level2, "L3": level3}
    for name, row in results.items():
        if "/" not in name:
            continue
        arm, rule = name.split("/")
        fixed = arm + ("/fixed12_gate" if rule.endswith("_gate") else "/fixed12")
        adverse = row["ADVERSE_PROXY"]
        a2, a3 = adverse["L2"], adverse["L3"]

        row["parent_gains"] = {
            k: a2["paired"][k]["7d"]["mean"] > 0 and a3["lead"][k]["usdt"] > 0
            for k in parents(name)
            if not np.array_equal(signals[k], signals[name])
            or not (rule.startswith("lower") and k.startswith(arm + "/ridge"))
        }
        row["drop_extension"] = any(
            v["L2"]["extensions"]["n"]
            and (
                v["L2"]["extensions"]["increment_r"] <= v["L2"]["extensions"]["slot_charge"]
                or v["L3"]["lead"][fixed]["usdt"] < 0
            )
            for v in (row[c] for c in COSTS)
        )
        lift = a2["shift_lift"]["7d"]
        row["passes_economic_screen"] = bool(
            not arm.startswith("DROP_")
            and rule.startswith(("lower", "ridge", "fixed12"))
            and all(row["parent_gains"].values())
            and not row["drop_extension"]
            and lift["se"] is not None
            and lift["mean"] > lift["se"]
            and all(a3["lead"][p]["ex_best_week_usdt"] > 0 for p in peers)
            and all(
                row[c]["L2"]["net"]["7d"]["mean"] > 0
                and row[c]["L2"]["shift_lift"]["7d"]["mean"] > 0
                and not row[c]["L3"]["gap_episodes"]
                and all(row[c]["L3"]["lead"][p]["usdt"] > 0 for p in peers)
                for c in COSTS
            )
        )
    return results


def write(path, value):
    path.write_text(json.dumps(value, allow_nan=False, indent=2) + "\n")


def shard(asset, hours, folder):
    stem = f"{asset}_{hours}h"
    times, close, features = released(asset, hours)
    d = load_x0(SHARED, stem + ".npz", times, close)
    f = {k: v[: len(d["time"])] for k, v in features.items()}
    replay = Replay(asset, single(ROOT / "cache" / asset, "tape-*.npz"), d)
    replay.verify()
    idx, rho, signals, folds = predictions(d, f, folder, stem)
    write(folder / f"{stem}_folds.json", folds)
    result = evaluate(d, f, idx, rho, signals, replay)
    write(folder / f"{stem}_economics.json", result)
    return {
        "folds": f"{stem}_folds.json",
        "economics": f"{stem}_economics.json",
        "rho": {y: fold["charge"] for y, fold in folds["H5"].items()},
        "arms": {
            k: {
                **{
                    c: {
                        "net": r[c]["L2"]["net"]["7d"],
                        "lift": r[c]["L2"]["shift_lift"]["7d"],
                        "return": r[c]["L3"]["return"],
                    }
                    for c in COSTS
                },
                "screen": r.get("passes_economic_screen", False),
            }
            for k, r in result.items()
        },
    }


def log_once(folder, entry):
    path = folder / "exploration_log.jsonl"
    if path.exists() and any(
        json.loads(s)["id"] == entry["id"] for s in path.read_text().splitlines()
    ):
        return
    with path.open("a") as out:
        out.write(json.dumps(entry, allow_nan=False) + "\n")


def main():
    if os.environ.get("TRADE_MODE") != "DISABLED":
        raise ValueError("Offline research only")
    manifest()
    start = time.monotonic()
    report = {"contract": VERSION, "grids": {}}
    lines = [
        "# H6R2 exposed DEV",
        "",
        (
            "L1 and jackknife columns are long/short × Y/Z. "
            "Per-grid fold and economics files contain paired L2 and independent L3 detail."
        ),
        "",
        "| Grid | Arm | BASE L2 R/clock | Adverse L2 | Adverse lift | Weekly SE | BASE L3 | Adverse L3 | Screen |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for asset in ASSETS:
        for hours in (0, 2):
            stem = f"{asset}_{hours}h"
            grid = shard(asset, hours, OUTPUT)
            report["grids"][stem] = grid
            for name, arm in grid["arms"].items():
                base, adv = arm["BASE_PROXY"], arm["ADVERSE_PROXY"]
                lines.append(
                    f"| {stem} | {name} | {base['net']['mean']:.6f} | {adv['net']['mean']:.6f} | "
                    f"{adv['lift']['mean']:.6f} | {adv['lift']['se']:.6f} | {base['return']:.2%} | "
                    f"{adv['return']:.2%} | {arm['screen']} |"
                )
                if "/" in name:
                    log_once(
                        OUTPUT,
                        {
                            "id": stem + "/" + name,
                            "period": "2023-01/2026-04",
                            "arm": name,
                            "control": parents(name) + ["CASH", "ACTIVITY_MATCHED"],
                            "reference": grid["economics"],
                            "result": arm,
                            "next": "review" if arm["screen"] else "drop",
                            "state": "ACTIVE_EXPLORE" if arm["screen"] else "DEFERRED_OR_RETIRED",
                        },
                    )
    report["runtime_s"] = time.monotonic() - start
    report["rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    write(OUTPUT / "h6r2_dev_report.json", report)
    (OUTPUT / "SUMMARY.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
