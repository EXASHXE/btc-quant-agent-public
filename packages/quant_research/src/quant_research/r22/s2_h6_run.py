"""Run from repo root under flock -x -w 600 /tmp/quant-wave-d-heavy.lock with single-thread BLAS."""

import json
import os

import numpy as np

from .s2_h6_account import COLUMNS, account
from .s2_h6_data import ASSETS, HOUR, ROOT, diagnostics, january, load_tape
from .s2_h6_features import load_features
from .s2_h6_model import learn, predictions
from .s2_h6_paths import COSTS, load_labels


def run(asset, shift):
    tape, source = load_tape(asset)
    feat, fkey = load_features(asset, tape, source, shift)
    labels, lkey = load_labels(asset, tape, feat, source)
    test = feat["time"] >= january(2023)
    oos = {k: v[test] for k, v in feat.items()}
    arrays = {
        "time": oos["time"],
        "valid": labels["valid"][test],
        "actual": labels["y"][test],
        "adverse": labels["adverse"][test],
    }
    checked = labels["checked"]
    report = {
        "data": diagnostics(tape),
        "cache": [str(k.relative_to(ROOT)) for k in (source, fkey, lkey)],
        "oracle": {
            "comparisons": len(checked),
            "protective": int(checked[:, 3].sum()),
            "off_grid_postings": int(checked[:, 4].sum()),
        },
        "ledger_columns": COLUMNS,
        "variants": {},
    }
    for use_h5 in (False, True):
        name = "H5" if use_h5 else "BASE"
        pred, signals, info = learn(asset, tape, feat, labels, use_h5)
        variant = {"selection": info, "policies": list(signals), "accounts": {}}
        report["variants"][name] = variant
        for field, values in predictions(pred).items():
            arrays[f"{name}_{field}"] = values
        for policy, actions in signals.items():
            key = f"{name}_{policy}"
            arrays[key] = actions
            if shift:
                continue
            variant["accounts"][policy] = {}
            for cost, outcome in zip(
                COSTS, (arrays["actual"][:, :, 0], arrays["adverse"]), strict=True
            ):
                metrics, status, ledger = account(asset, tape, oos, actions, cost, outcome)
                arrays[f"{key}_{cost.name}_status"] = status
                arrays[f"{key}_{cost.name}_ledger"] = ledger
                variant["accounts"][policy][cost.name] = metrics
        print(asset, shift, name, "complete", flush=True)
    prefix = ROOT / f"{asset}_{shift // HOUR}h"
    np.savez(prefix.with_suffix(".npz"), **arrays)
    prefix.with_suffix(".json").write_text(json.dumps(report, allow_nan=False))


def main():
    for key in ("OPENBLAS", "OMP", "MKL", "NUMEXPR", "ARROW"):
        if os.environ.get(key + "_NUM_THREADS") != "1":
            raise ValueError("Use single threaded execution")
    if os.environ.get("VECLIB_MAXIMUM_THREADS") != "1":
        raise ValueError("Use single threaded execution")
    for asset in ASSETS:
        for shift in (0, 2 * HOUR):
            run(asset, shift)


if __name__ == "__main__":
    main()
