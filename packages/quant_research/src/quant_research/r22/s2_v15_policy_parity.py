"""Read-only H6 audit on the original grid. No V1.5 economics here."""

import json

import numpy as np

from .s2_h6_data import ASSETS, PURGE, ROOT, january
from .s2_h6_features import BASE
from .s2_h6_model import YEARS, choose, ridge, selected
from .s2_h6_paths import plan
from .s2_v15_policy_model import GRID, ridge_grid


def single(folder, pattern):
    (path,) = folder.glob(pattern)
    with np.load(path, allow_pickle=False) as archive:
        return dict(archive)


def inputs(asset, shift):
    folder = ROOT / "cache" / asset
    tape = single(folder, "tape-*.npz")
    for path in folder.glob("features-*.npz"):
        with np.load(path, allow_pickle=False) as f:
            if f["time"][0] == january(2022) + shift:
                return tape, dict(f)
    raise ValueError("Missing H6 features")


def audit(asset):
    tape, feat = inputs(asset, 0)
    t = feat["time"]
    oos = t >= january(2023)
    with np.load(ROOT / f"{asset}_0h.npz") as old:
        np.testing.assert_array_equal(t[oos], old["time"])
        for path in (ROOT / "cache" / asset).glob("labels-*.npz"):
            with np.load(path) as f:
                if np.array_equal(f["y"][oos], old["actual"], equal_nan=True):
                    y, valid = f["y"], f["valid"]
                    break
        else:
            raise ValueError("Unmatched labels")
        np.testing.assert_array_equal(valid[oos], old["valid"])
        feasible = np.ones(y.shape[:2], bool)
        for side, start in [(1, 1), (-1, 5)]:
            feasible[:, start : start + 4] = np.array(
                [
                    plan(asset, tape, int(i), side, sigma) is not None
                    for i, sigma in zip(feat["i"], feat["x"][:, 5], strict=True)
                ]
            )[:, None]
        rows = {}
        for name, x in [("BASE", feat["x"][:, : len(BASE)]), ("H5", feat["x"])]:
            rows[name] = replicate(t, x, y, valid, feasible, old[name + "_net"], old[name + "_ML9"])
        return rows


def replicate(t, x, y, valid, feasible, cached, intent):
    forecasts, penalties = [], []
    for year in YEARS:
        train = valid & (t + PURGE < january(year))
        test = (t >= january(year)) & (t < january(year + 1))
        split = t[train][int(0.75 * train.sum())]
        inner, val = train & (t + PURGE < split), train & (t >= split)
        truth = y[val, 1:, :1]
        original = [ridge(x[inner], y[inner, :, :1], x[val], lam)[:, 1:] for lam in GRID[:3]]
        fixed = ridge_grid(x[inner], y[inner, 1:, :1], x[val])
        p, q = [
            GRID[np.argmin([np.mean((pred - truth) ** 2) for pred in group])]
            for group in (original, fixed)
        ]
        penalties.append([p, q])
        before = ridge(x[train], y[train], x[test], p)[:, 1:, 0]
        after = ridge_grid(x[train], y[train, 1:], x[test], (p, q))
        forecasts.append(np.stack([before, *(a[:, :, 0] for a in after)]))
    pred = np.concatenate(forecasts, axis=1)
    test = t >= january(2023)
    keep = valid[test]
    actions = np.array(
        [choose(np.column_stack((np.zeros(len(a)), a)), range(1, 9), feasible[test]) for a in pred]
    )
    truth = y[test, :, 0][keep]
    picks = actions[2, keep]
    ext = np.isin(picks, [4, 8])
    return {
        "max_error": float(np.max(np.abs(pred[0] - cached[:, 1:]))),
        "discrepancies": int((actions[0] != intent).sum()),
        "n": int(keep.sum()),
        "before_after_bias": (pred[[0, 2]][:, keep] - truth[:, 1:]).mean((1, 2)).tolist(),
        "nonflat": (actions[:, keep] != 0).sum(1).tolist(),
        "share48": float(ext.sum() / np.count_nonzero(picks)),
        "net": float(selected(truth, picks).mean()),
        "delta": float(
            (selected(truth[ext], picks[ext]) - selected(truth[ext], picks[ext] - 1)).mean()
        ),
        "penalties_original_reselected": penalties,
    }


if __name__ == "__main__":
    print(json.dumps({asset: audit(asset) for asset in ASSETS}))
