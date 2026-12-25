"""Expanding, purged per-asset forward fits. Nothing is fitted on event subsets."""

import itertools
from datetime import UTC, datetime

import numpy as np

from .s2_h6_data import END, PURGE, january
from .s2_h6_model import YEARS, selected
from .s2_v15_policy_data import ARMS, DISLOC, design, populations
from .s2_v15_policy_model import DAY, GRID, IDS12, IDS24, calibrate, decide, ridge_grid, trees


def mature(d, boundary):
    cutoff = min(END, boundary)
    scheduled = (d["time"] >= january(2022)) & (d["time"] + max(PURGE, d["contract_ms"]) < cutoff)
    resolved = (d["resolution_ms"] < cutoff).all(1) & ~d["unresolved_tail"].any(1)
    return scheduled & resolved & d["valid"]


def momentum(f):
    r = f["r24"]
    return np.select([r > 0, r < 0], [2, 6], default=0)


def charge(d, f, boundary):
    train = mature(d, boundary)
    n = int(
        (
            (d["time"] >= january(2022))
            & (d["time"] + max(PURGE, d["contract_ms"]) < min(boundary, END))
        ).sum()
    )
    busy, total = 0, 0.0
    actions = momentum(f)
    for i in np.flatnonzero(train):
        a = actions[i]
        if i >= busy and d["feasible"][i, a]:
            total += d["base_net_r"][i, a]
            busy = i + 1 + d["blocked_slots"][i, a]
    if not n or not np.isfinite(total):
        raise ValueError("Unsupported momentum training fold")
    rho = max(0.0, float(total) / n)
    return {
        "boundary_ms": boundary,
        "scheduled": n,
        "mature": int(train.sum()),
        "momentum_net_r": float(total),
        "rho": rho,
        "zero": rho == 0,
    }


def targets(d, idx, rho):
    def utility(cols):
        return d["base_net_r"][idx][:, cols] - rho * d["blocked_slots"][idx][:, cols]

    y = utility(IDS12)
    return np.stack((y, utility(IDS24) - y), axis=2)


def paired(t, diff, days=7):
    if not len(t):
        return {"n": 0, "mean": None, "se": None}
    _, block = np.unique(t // (days * DAY), return_inverse=True)
    mean = diff.mean()
    sums = np.bincount(block, weights=diff - mean)
    k = len(sums)
    se = np.linalg.norm(sums) / len(t) * np.sqrt(k / (k - 1)) if k > 1 else None
    return {"n": len(t), "mean": float(mean), "se": float(se) if se is not None else None}


def forward(d, f, groups):
    """Cache each quarterly validation once. Targets use that quarter's training charge."""
    starts = [
        int(datetime(y, m, 1, tzinfo=UTC).timestamp() * 1000)
        for y in range(2022, 2026)
        for m in (1, 4, 7, 10)
    ][2:] + [january(2026)]
    for start, end in itertools.pairwise(starts):
        train = mature(d, start)
        val = (d["time"] >= start) & mature(d, end)
        log = charge(d, f, start)
        x, log["vol_median"], _ = design(f, train, groups)
        y = targets(d, train, log["rho"])
        pred = list(ridge_grid(x[train], y, x[val], actions=((1, 12), (-1, 12))))
        pred.append(trees(x[train], y, x[val]))
        yield end, np.flatnonzero(val), targets(d, val, log["rho"]), np.stack(pred), log


def select(t, pred, y, feasible):
    losses = ((pred[:-1] - y) ** 2).mean((1, 2, 3))
    best = int(losses.argmin())
    # Pair raw forward policy utility, leaving the calibration layer out of this contest.
    value = np.zeros(feasible.shape)
    value[:, IDS12], value[:, IDS24] = y[:, :, 0], y.sum(2)

    def score(model, h=None):
        return selected(value, decide(model, feasible, horizon=h))

    lift = paired(t, score(pred[-1]) - score(pred[best]))
    family = "tree" if lift["se"] is not None and lift["mean"] > lift["se"] else "ridge"
    h = max((12, 24), key=lambda h: score(pred[best], h).mean())
    return best, {
        "penalty": GRID[best],
        "loss": losses.tolist(),
        "tree_minus_ridge": lift,
        "family": family,
        "fixed_h": h,
    }


def peers(d, f, train, test):
    allowed = np.r_[IDS12, IDS24]
    constant = allowed[d["base_net_r"][train][:, allowed].mean(0).argmax()]
    gv = populations(f)
    bo = f["m1_breakout_dir_12"]
    threshold = np.nanquantile(f["m1_prior_comp_score"][train & (np.abs(bo) == 1)], 0.6)
    price = f["m3_perp_ema_stretch_zscore"]
    exc = (f["m2_abs_excursion_atr"] >= 2) & (f["m2_range_zscore_4h"] >= 1)
    rules = {
        "GV": np.where(gv["GV_only"] | gv["intersection"], bo, 0),
        "Q40": np.where(f["m1_prior_comp_score"] >= threshold, bo, 0),
        "BREAKOUT": bo,
        "M3": np.where(abs(f[DISLOC]) >= 1.5, -f[DISLOC], 0),
        "PRICE": np.where(abs(price) >= 1.5, -price, 0),
        "M2_FADE": np.where(exc, -f["m2_excursion_dir"], 0),
    }
    out = {
        "CASH": np.zeros(len(test), int),
        "CONSTANT": np.full(len(test), constant),
        "MOMENTUM": momentum(f)[test],
    }
    for name, sign in rules.items():
        for h, ids in [(12, IDS12), (24, IDS24)]:
            out[f"{name}_{h}"] = np.select([sign[test] > 0, sign[test] < 0], ids, default=0)
    return out


def fit_arm(d, f, arm):
    t = d["time"]
    groups = ARMS[arm]
    inner = list(forward(d, f, groups))
    for year in YEARS:
        boundary = january(year)
        train = mature(d, boundary)
        test = np.flatnonzero(
            (t >= boundary) & (t < january(year + 1)) & (t + d["contract_ms"] < END)
        )
        folds = [row for row in inner if row[0] <= boundary]
        val = np.concatenate([row[1] for row in folds])
        actual = np.concatenate([row[2] for row in folds])
        preds = np.concatenate([row[3] for row in folds], axis=1)
        best, info = select(t[val], preds, actual, d["feasible"][val])
        info["charge"] = charge(d, f, boundary)
        info["inner"] = [row[4] for row in folds]
        x, info["vol_median"], _ = design(f, train, groups)
        y = targets(d, train, info["charge"]["rho"])
        ridge = next(ridge_grid(x[train], y, x[test], (GRID[best],), ((1, 12), (-1, 12))))
        tree = trees(x[train], y, x[test])
        feasible = d["feasible"][test]
        signals, estimates = {}, {}
        for family, fit, oof in [("ridge", ridge, preds[best]), ("tree", tree, preds[-1])]:
            mu, se, info[family] = calibrate(t[val], oof, actual, fit)
            estimates[family] = (fit, mu, se)
            signals[family] = decide(mu, feasible, se)
            if arm == "H5" and family == "ridge":
                signals.update(peers(d, f, train, test))
                signals["FIXED"] = decide(mu, feasible, horizon=info["fixed_h"])
        raw, mu, se = estimates[info["family"]]
        signals.update(
            raw=decide(raw, feasible),
            calibrated=decide(mu, feasible),
            lower=signals[info["family"]],
            fixed12=decide(mu, feasible, se, 12),
        )
        gate = populations(f)["union"][test]
        for name in ("lower", "ridge", "tree", "fixed12"):
            signals[name + "_gate"] = np.where(gate, signals[name], 0)
        for name, a in signals.items():
            signals[name] = np.where(selected(feasible, a), a, 0)
        yield year, test, signals, estimates, info
