"""Offline H6 evidence assembly. Reuses scored arrays and chronological accounts."""

import json
from datetime import UTC, datetime

import numpy as np

from .s2_h6_data import ASSETS, CLOCK, END, ROOT, START, january, load_tape
from .s2_h6_features import NAMES
from .s2_h6_model import PENALTIES, YEARS
from .s2_h6_paths import COSTS, INITIAL, MENU, PURGE, RISK
from .s2_h6_stats import diagnostics, interval, selected


def assemble(asset, shift, ft):
    prefix = ROOT / f"{asset}_{shift}h"
    result = json.loads(prefix.with_suffix(".json").read_text())
    with np.load(prefix.with_suffix(".npz"), allow_pickle=False) as f:
        data = {key: f[key] for key in f if not key.endswith(("_ledger", "_status"))}
    t = data["time"]
    result["folds"] = {}
    for year in (*YEARS, None):
        key = str(year or "ALL")
        mask = ((t >= january(year)) & (t < january(year + 1))) if year else np.ones(len(t), bool)
        valid = mask & data["valid"]
        fold = {"origins": int(mask.sum()), "gap_exclusions": int((mask & ~valid).sum())}
        for name, variant in result["variants"].items():
            stats = diagnostics(data, name, variant["policies"], valid, ft)
            if not shift:
                stats["L3"] = {
                    policy: {cost: periods[key] for cost, periods in both.items()}
                    for policy, both in variant["accounts"].items()
                }
            fold[name] = stats
        fold["H5_minus_BASE_ML9_R"] = interval(
            t[valid],
            (
                selected(data["actual"][:, :, 0], data["H5_ML9"])
                - selected(data["actual"][:, :, 0], data["BASE_ML9"])
            )[valid],
        )
        result["folds"][key] = fold
    for variant in result["variants"].values():
        del variant["accounts"]
    return result


def main():
    report = {
        "package": "PKG-R22-S2-H6",
        "generator_kind": "LEARNED",
        "round": 1,
        "dev_ms": [START, END],
        "clock_ms": CLOCK,
        "purge_ms": PURGE,
        "initial_usdt": int(INITIAL),
        "risk_usdt": int(RISK),
        "menu": MENU,
        "features": NAMES,
        "penalties": PENALTIES,
        "execution": {
            "activation_ms": 1000,
            "priority": "PROTECTIVE_FIRST",
            "extremes": "LOW_THEN_HIGH",
            "entry": "next 5m open, positive volume, all or none",
            "stop": "2 * 4h sigma from trailing 24h, clipped to [1%, 20%]",
            "exit": "next 5m open after horizon from fill, up to 2h outage",
            "gap": "L1/L2 exclude missing marks, L3 flags contemporaneous perp proxy",
            "cost_policy": "identical BASE intents repriced with ADVERSE_PROXY",
        },
        "uncertainty": "95% normal interval using contiguous 7-day UTC cluster sums, no multiplicity adjustment",
        "interval_units": "net USDT / 100 per decision unless conditioned on selection",
        "status_codes": ["flat", "filled", "displaced", "nonfill"],
        "costs": [c.as_dict() for c in COSTS],
        "assets": {},
    }
    for asset in ASSETS:
        tape, _ = load_tape(asset)
        report["assets"][asset] = {
            "regular": assemble(asset, 0, tape["ft"]),
            "shift_2h": assemble(asset, 2, tape["ft"]),
        }
        print(asset, "reported", flush=True)
    (ROOT / "h6_dev_report.json").write_text(json.dumps(report, allow_nan=False, indent=1) + "\n")
    log = {
        "utc": datetime.now(UTC).isoformat(),
        "round": 1,
        "generator_kind": "LEARNED",
        "assets": ASSETS,
        "models": ["ridge_base", "ridge_base_plus_H5"],
        "grids_utc_offset_h": [0, 2],
        "primary": "ML9 vs independently fitted ML5 and train-selected FIXED",
        "uncertainty": "7-day contiguous UTC clusters, descriptive 95% intervals",
        "scope": "DEV only; no promotion",
        "report": "h6_dev_report.json",
        "base_ML9_account_returns": {
            a: v["regular"]["folds"]["ALL"]["BASE"]["L3"]["ML9"]["BASE_PROXY"]["return"]
            for a, v in report["assets"].items()
        },
    }
    (ROOT / "exploration_log.jsonl").write_text(json.dumps(log) + "\n")


if __name__ == "__main__":
    main()
