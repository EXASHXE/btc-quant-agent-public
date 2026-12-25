"""Paired origin diagnostics; uncertainty is clustered by contiguous UTC weeks."""

from itertools import pairwise

import numpy as np
import pandas as pd

from .s2_h6_data import HORIZONS, HOUR
from .s2_h6_model import selected
from .s2_h6_paths import ACTIONS, MENU


def interval(t, delta):
    if not len(t):
        return {"n": 0, "mean": None, "ci95": None}
    mean = float(np.mean(delta))
    _, idx = np.unique(t // (7 * 24 * HOUR), return_inverse=True)
    totals = np.bincount(idx, weights=delta - mean)
    n = len(totals)
    se = float(np.linalg.norm(totals) / len(t) * np.sqrt(n / (n - 1))) if n > 1 else None
    return {
        "n": len(t),
        "blocks": n,
        "mean": mean,
        "ci95": [mean - 1.96 * se, mean + 1.96 * se] if se is not None else None,
    }


def calibration(x, y):
    x, y = x.ravel(), y.ravel()
    rank = pd.Series(x).rank().corr(pd.Series(y).rank()) if x.std() > 0 and y.std() > 0 else None
    slope = float(np.mean((x - x.mean()) * (y - y.mean())) / x.var()) if x.var() > 0 else None
    groups = np.array_split(x.argsort(), 5)
    return {
        "spearman": float(rank) if rank is not None else None,
        "pred_sd": float(x.std()),
        "actual_sd": float(y.std()),
        "slope": slope,
        "bias": float((x - y).mean()),
        "quintiles_pred_actual": [[float(x[g].mean()), float(y[g].mean())] for g in groups],
    }


def extensions(t, pred, y, ml):
    result = {}
    side, held = np.array(ACTIONS)[ml].T
    for a, b in pairwise(HORIZONS):
        left, right = (np.array([ACTIONS.index((s, h)) for s in (1, -1)]) for h in (a, b))
        forecast = pred[:, right] - pred[:, left]
        change = y[:, right] - y[:, left]
        chosen = held >= b
        realized = selected(change, (side < 0).astype(int))
        expected = selected(forecast, (side < 0).astype(int))
        result[f"{a}->{b}"] = {
            "calibration": calibration(forecast, change),
            "selected_expected": float(expected[chosen].mean()) if chosen.any() else None,
            "selected_actual": interval(t[chosen], realized[chosen]),
            "contribution_per_origin": interval(t, realized * chosen),
            "by_side": {
                s: interval(t[chosen & (side == k)], realized[chosen & (side == k)])
                for s, k in (("long", 1), ("short", -1))
            },
        }
    return result


def slices(t, ml, y, ft):
    hours = np.array(ACTIONS)[ml, 1]
    last = ft.searchsorted(t, side="right") - 1
    distance = np.minimum(t - ft[last], np.abs(ft[np.minimum(last + 1, len(ft) - 1)] - t))
    cycle = np.where(
        distance <= 60_000,
        "within_1m",
        np.where(distance <= 2 * HOUR + 60_000, "within_2h", "other"),
    )
    output = {}
    for key, groups in (("UTC", t // HOUR % 24), ("funding", cycle)):
        output[key] = {}
        for group in np.unique(groups):
            mask = groups == group
            entry = {"origins": int(mask.sum())}
            for h in (24, 48):
                use = mask & (hours == h)
                prev = HORIZONS[HORIZONS.index(h) - 1]
                alt = np.where(
                    np.array(ACTIONS)[ml, 0] > 0,
                    ACTIONS.index((1, prev)),
                    ACTIONS.index((-1, prev)),
                )
                entry[str(h)] = {
                    "net": interval(t[use], selected(y, ml)[use]),
                    "extension": interval(t[use], (selected(y, ml) - selected(y, alt))[use]),
                }
            output[key][str(group)] = entry
    return output


def diagnostics(data, name, policies, mask, ft):
    t = data["time"][mask]
    y = data["actual"][mask, :, 0]
    pred = data[name + "_net"][mask]
    actions = {k: data[name + "_" + k][mask] for k in policies}
    ml = actions["ML9"]
    l1 = {
        "joint": calibration(pred[:, 1:], y[:, 1:]),
        "by_action": {},
        "within_origin_rank": float(
            pd.DataFrame(pred[:, 1:])
            .rank(axis=1)
            .corrwith(pd.DataFrame(y[:, 1:]).rank(axis=1), axis=1)
            .mean()
        ),
    }
    for i in range(1, len(MENU)):
        action = calibration(pred[:, i], y[:, i])
        for idx, field in enumerate(("loss", "win", "lose", "gain", "hours", "capital_hours"), 1):
            estimate = data[name + "_" + field][mask, i]
            observed = data["actual"][mask, i, idx]
            action[field] = {
                "estimate": float(estimate.mean()),
                "actual": float(observed.mean()),
                "mse": float(np.mean((estimate - observed) ** 2)),
            }
        l1["by_action"][MENU[i]] = action
    l2 = {}
    for cost, outcome in (("BASE_PROXY", y), ("ADVERSE_PROXY", data["adverse"][mask])):
        nets = {k: selected(outcome, v) for k, v in actions.items()}
        directional = {}
        for h in HORIZONS:
            a, b = (ACTIONS.index((s, h)) for s in (1, -1))
            sign = np.sign(pred[:, a] - pred[:, b])
            directional[str(h)] = interval(t, sign * (outcome[:, a] - outcome[:, b]) / 2)
        l2[cost] = {
            "policy_R": {k: interval(t, v) for k, v in nets.items()},
            "ML9_minus": {k: interval(t, nets["ML9"] - v) for k, v in nets.items() if k != "ML9"},
            "directional_half_spread": directional,
            "extensions": extensions(t, pred, outcome, ml),
        }
    return {
        "L1": l1,
        "L2": l2,
        "action_counts": {
            k: dict(zip(MENU, np.bincount(v, minlength=len(MENU)).tolist(), strict=True))
            for k, v in actions.items()
        },
        "session": slices(t, ml, y, ft),
    }
