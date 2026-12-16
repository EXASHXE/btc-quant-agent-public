"""Three separate estimands. Only the last one uses NAV-sized execution."""

import numpy as np

from .s2_h6_data import HOUR
from .s2_h6_model import selected
from .s2_h6_paths import MENU
from .s2_v15_policy_fit import paired
from .s2_v15_policy_model import DAY, IDS24

COSTS = {"BASE_PROXY": "base_net_r", "ADVERSE_PROXY": "adverse_net_r"}


def l1(estimates, truth, mask):
    raw, mu, se = estimates
    if not mask.any():
        return {"n": 0}
    out = {"n": int(mask.sum()), "mean_se_Y_Z_sum": se[mask].mean(0).tolist()}
    for name, values in (("raw", raw), ("calibrated", mu)):
        err = values[mask] - truth[mask]
        out[name] = {
            "bias": err.mean(0).tolist(),
            "mse": (err**2).mean(0).tolist(),
            "mean_prediction": values[mask].mean(0).tolist(),
            "mean_observed": truth[mask].mean(0).tolist(),
        }
    return out


def shifts(t, intent):
    """Rotate full UTC days inside each test year. Mask incomplete days, never compact gaps."""
    out = np.zeros((19, len(t)), int)
    support = np.zeros(len(t), bool)
    years = t.astype("datetime64[ms]").astype("datetime64[Y]")
    for year in np.unique(years):
        idx = np.flatnonzero(years == year)
        _, inv, counts = np.unique(t[idx] // DAY, return_inverse=True, return_counts=True)
        idx = idx[counts[inv] == 6]
        support[idx] = True
        for k, days in enumerate(range(4, 41, 2)):
            out[k, idx] = np.roll(intent[idx], 6 * days)
    return out, support


def contrast(t, diff):
    return {"7d": paired(t, diff), "14d": paired(t, diff, 14)}


def l2(d, idx, valid, actions, cost, rho, populations, peers):
    t = d["time"][idx]
    r = d[COSTS[cost]][idx]
    feasible = d["feasible"][idx]
    value = selected(r, actions)
    null, complete = shifts(t, actions)
    dest = np.arange(len(t))
    ok = feasible[dest, null] | (null == 0)
    # Infeasible destination tickets stay unfilled. Unknown paths never become zero.
    rotated = np.where(ok, r[dest, null], 0.0)
    common = valid & complete
    if not common.any() or not np.isfinite(rotated[:, common]).all():
        raise ValueError("Missing ACTIVITY_MATCHED support")
    means = rotated[:, common].mean(1)
    actual = value[common].mean()
    ext = valid & np.isin(actions, IDS24)
    a = actions[ext]
    delta = r[ext, a] - r[ext, a - 1]
    b = d["blocked_slots"][idx]
    charge = rho[ext] * (b[ext, a] - b[ext, a - 1])
    traded = valid & (actions != 0)
    report = {
        "diagnostic_same_side": {
            h: contrast(t[traded], r[traded, np.where(actions[traded] < 5, col, col + 4)])
            for h, col in (("4H", 1), ("48H", 4))
        },
        "paired": {
            name: contrast(t[valid], (value - selected(r, p))[valid]) for name, p in peers.items()
        },
        "net": contrast(t[valid], value[valid]),
        "shares": {name: float((actions == k).mean()) for k, name in enumerate(MENU)},
        "scheduled": len(t),
        "valid": int(valid.sum()),
        "common": int(common.sum()),
        "excluded": int((~common).sum()),
        "infeasible_rotated": int((~ok[:, common]).sum()),
        "nonfills": int((valid & (actions != 0) & ~selected(d["filled"][idx], actions)).sum()),
        "extensions": {
            "n": len(delta),
            "increment_r": float(delta.sum()),
            "slot_charge": float(charge.sum()),
            "net": contrast(t[ext], delta - charge),
        },
        "subsets": {},
        "shift_means": means.tolist(),
        "shift_range": [float(means.min()), float(means.max())],
        "rank": 1 + int((means > actual).sum()),
        "common_net": float(actual),
        "shift_lift": contrast(t[common], (value - rotated.mean(0))[common]),
        "phase_nonflat": {},
    }
    for h in np.unique(t // HOUR % 24):
        mask = common & (t // HOUR % 24 == h)
        report["phase_nonflat"][int(h)] = [
            int(np.count_nonzero(actions[mask])),
            np.count_nonzero(null[:, mask], axis=1).tolist(),
        ]
    for name, mask in populations.items():
        keep = valid & mask
        report["subsets"][name] = {
            "scheduled": int(mask.sum()),
            "nonflat": int((mask & (actions != 0)).sum()),
            "net": contrast(t[keep], value[keep]),
        }
    return report
