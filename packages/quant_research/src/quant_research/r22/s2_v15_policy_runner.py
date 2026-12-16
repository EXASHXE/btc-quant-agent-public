"""Run one locked, sequential DEV study after V15-EXIT publishes the canonical cache."""

import json
import os
import resource
import time

import numpy as np

from .s2_h6_data import ASSETS, END
from .s2_v15_policy_account import Replay, lead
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
from .s2_v15_policy_evaluation import COSTS, l1, l2
from .s2_v15_policy_fit import fit_arm, mature, targets


def predictions(d, f, folder, stem):
    all_actions = {}
    all_rho = []
    rows = []
    fold_info = {}
    valid = mature(d, END)
    subsets = populations(f)
    for arm in ARMS:
        print(f"{stem} {arm}", flush=True)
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
        print(f"{cost} EXIT accounts", flush=True)
        accounts = {}
        memo = {}
        for name, actions in signals.items():
            key = actions.tobytes()
            if key not in memo:
                memo[key] = replay.account(idx, actions, cost, name)
            accounts[name] = {**memo[key], "policy": name}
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
            k: a2["paired"][k]["7d"]["mean"] > 0 and a3["lead"][k]["full_return_lead"] > 0
            for k in parents(name)
            if not np.array_equal(signals[k], signals[name])
            or not (rule.startswith("lower") and k.startswith(arm + "/ridge"))
        }
        row["drop_extension"] = any(
            v["L2"]["extensions"]["n"]
            and (
                v["L2"]["extensions"]["increment_r"] <= v["L2"]["extensions"]["slot_charge"]
                or v["L3"]["lead"][fixed]["full_return_lead"] < 0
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
            and all(a3["lead"][p]["lbwo_return_lead"] > 0 for p in peers)
            and all(
                row[c]["L2"]["net"]["7d"]["mean"] > 0
                and row[c]["L2"]["shift_lift"]["7d"]["mean"] > 0
                and not row[c]["L3"]["mark_gap_exposed_trades"]
                and all(row[c]["L3"]["lead"][p]["full_return_lead"] > 0 for p in peers)
                for c in COSTS
            )
        )
    return results


def write(path, value):
    path.write_text(json.dumps(value, allow_nan=False, indent=2) + "\n")


def shard(asset, hours, folder):
    stem = f"{asset}_{hours}h"
    print(f"{stem} parity and fits", flush=True)
    times, close, features = released(asset, hours)
    d = load_x0(SHARED, stem + ".npz", times, close)
    f = {k: v[: len(d["time"])] for k, v in features.items()}
    replay = Replay(asset, hours, d)
    parity = replay.verify()
    idx, rho, signals, folds = predictions(d, f, folder, stem)
    write(folder / f"{stem}_folds.json", folds)
    result = evaluate(d, f, idx, rho, signals, replay)
    write(folder / f"{stem}_economics.json", result)
    return {
        "parity": parity,
        "folds": f"{stem}_folds.json",
        "economics": f"{stem}_economics.json",
        "rho": {y: fold["charge"] for y, fold in folds["H5"].items()},
        "arms": {
            k: {
                **{
                    c: {
                        "net": r[c]["L2"]["net"]["7d"],
                        "lift": r[c]["L2"]["shift_lift"]["7d"],
                        "return": r[c]["L3"]["net_return"],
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
    for asset in ASSETS:
        for hours in (0, 2):
            stem = f"{asset}_{hours}h"
            grid = shard(asset, hours, OUTPUT)
            report["grids"][stem] = grid
            print(f"{stem} done {time.monotonic() - start:.1f}s", flush=True)
            for name, arm in grid["arms"].items():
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
    from .s2_v15_policy_summary import summarize

    summarize(OUTPUT, report)


if __name__ == "__main__":
    main()
