"""Three separate estimands. Only the last one uses NAV-sized execution."""

from decimal import Decimal

import numpy as np

from .s2_h6_data import END, HOUR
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


def account(d, idx, actions, cost, reprice):
    """Reprice an independent flat-to-flat X0 episode at each admitted clock.

    reprice(index, action, cost, pre_order_nav, risk_budget) returns exact cash
    postings aggregated by the parity-checked executor, plus resolution and occupancy.
    Never consult the retrospective L2 validity or mark-gap masks for admission.
    """
    start = nav = peak = Decimal(10000)
    busy = 0
    displaced = fills = gaps = rejected = 0
    weekly = {}
    returns = []
    drawdown = 0.0
    last_peak = int(d["time"][idx[0]])
    underwater = 0
    totals = dict.fromkeys(("turnover", "funding", "margin_hours", "fees", "impact"), 0.0)
    for i, action in zip(idx, actions, strict=True):
        ts = int(d["time"][i])
        if not action:
            continue
        if ts < busy:
            displaced += 1
            continue
        risk = nav / 100
        result = reprice(int(i), int(action), cost, nav, risk)
        busy = int(result["resolution_ms"])
        if busy < ts or busy >= END or result["unresolved_tail"]:
            raise ValueError("Unresolved account episode")
        pnl = Decimal(str(result["net_usdt"]))
        if result["filled"]:
            fills += 1
            returns.append(float(pnl / risk))
        else:
            rejected += 1
            if pnl:
                raise ValueError("Nonfill changed cash")
        gaps += int(result["mark_gap_flag"])
        for field in totals:
            totals[field] += float(result[field])
        nav += pnl
        if not nav.is_finite() or nav <= 0:
            raise ValueError("Account insolvent")
        week = busy // (7 * DAY)
        weekly[week] = weekly.get(week, 0.0) + float(pnl)
        if nav - pnl < peak or nav < peak:
            underwater = max(underwater, busy - last_peak)
        if nav >= peak:
            last_peak = busy
            peak = nav
        drawdown = max(drawdown, float(1 - nav / peak))
    return {
        **totals,
        "nav": float(nav),
        "return": float(nav / start - 1),
        "closed_drawdown": drawdown,
        "underwater_days": underwater / DAY,
        "fills": fills,
        "nonfills": rejected,
        "displaced": displaced,
        "gap_episodes": gaps,
        "worst_r": min(returns, default=None),
        "net_r": sum(returns),
        "weekly": weekly,
        "additional_break_even_bp": float(nav - start) * 1e4 / totals["turnover"]
        if totals["turnover"]
        else None,
    }


def lead(a, b):
    weeks = a["weekly"].keys() | b["weekly"].keys()
    best = max([0.0] + [a["weekly"].get(w, 0.0) - b["weekly"].get(w, 0.0) for w in weeks])
    diff = a["nav"] - b["nav"]
    return {"usdt": diff, "ex_best_week_usdt": diff - best}
