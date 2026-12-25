"""Serial offline runner. Use flock -x -w 180 /tmp/quant-wave-d-heavy.lock for each stage."""

import argparse
import json

import numpy as np

from .s2_v15_cont_contracts import ASSETS, PURGE, load_inputs, sha
from .s2_v15_exec_contracts import DEV_CUTOFF_MS, OOS_START_MS
from .s2_v15_exit_eval import OOS_FULL_DAY_END_EXCL_MS
from .s2_v15_joint_cache import CONFIG, OUT, aligned, begin, calendar, finish, load_cache
from .s2_v15_joint_model import EXITS, train_asset
from .s2_v15_risk_reval_contracts import write_json_strict

REPORT = OUT / "joint_dev_report.json"


def decisions(asset):
    return OUT / f"joint_oos_decisions_{asset}_0h.npz"


def run(stage, asset, report):
    start = begin()
    tape, grid, bundle, streams, x0 = load_inputs(asset)
    aligned(grid, x0)
    x3, meta = load_cache(grid)
    mask = calendar(grid.time)
    dest = decisions(asset)
    if stage == "fit":
        tapes, fit = train_asset(tape, grid, bundle, streams, x0, x3)
        matrix = np.stack(list(tapes.values()))
        if matrix.shape[1] != 7284 or not np.isin(matrix, np.arange(-3, 4)).all():
            raise ValueError("Invalid action matrix")
        np.savez_compressed(
            dest,
            time=grid.time[mask],
            prior_close=grid.prior_close[mask],
            policies=np.array(list(tapes)),
            actions=matrix,
            exits=np.array(EXITS),
        )
        result = {"fit": fit, "x3": meta, "decision_sha256": sha(dest), "resources": {}}
        report["assets"][asset] = result
    else:
        from .s2_v15_joint_eval import evaluate, native_checks

        result = report["assets"][asset]
        if sha(dest) != result["decision_sha256"] or meta != result["x3"]:
            raise ValueError("Stale decisions")
        with np.load(dest, allow_pickle=False) as f:
            if not np.array_equal(f["time"], grid.time[mask]) or not np.array_equal(
                f["prior_close"], grid.prior_close[mask]
            ):
                raise ValueError("Stale OOS grid")
            tapes = dict(zip(f["policies"].tolist(), f["actions"], strict=True))
        if stage == "evaluate":
            result.pop("native_parity", None)
            result.update(evaluate(tape, grid, x0, x3, tapes))
        else:
            result["native_parity"] = native_checks(tape, grid, tapes, result)
    result["resources"][stage] = finish(start)
    write_json_strict(REPORT, report)
    print(asset, stage, result["resources"][stage], flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("fit", "evaluate", "parity", "publish"))
    parser.add_argument("assets", nargs="*")
    args = parser.parse_args()
    report = (
        json.loads(REPORT.read_text())
        if REPORT.exists()
        else {
            "package": "PKG-R22-V15-JOINT",
            "base": "77617c11ae4641a09c4c9c7c678978be30dd356d",
            "config": CONFIG.as_dict(),
            "assets": {},
            "holdout": "LOCKED",
            "dev_cutoff_ms": DEV_CUTOFF_MS,
            "calendar": {
                "start_ms": OOS_START_MS,
                "end_origin_exclusive_ms": OOS_FULL_DAY_END_EXCL_MS,
                "last_ms": 1777406400000,
                "clocks": 7284,
                "purge_ms": PURGE,
                "shift_hours": 0,
            },
        }
    )
    if args.stage == "publish":
        from .s2_v15_joint_report import publish

        publish(report)
        return
    for asset in args.assets or ASSETS:
        run(args.stage, asset, report)


if __name__ == "__main__":
    main()
