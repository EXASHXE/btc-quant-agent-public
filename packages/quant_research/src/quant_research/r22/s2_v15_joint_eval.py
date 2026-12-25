"""Uniform OOS economics, intact-day negative controls and selection."""

import numpy as np

from .s2_v15_cont_contracts import BO, COSTS, paths
from .s2_v15_exec_contracts import OOS_START_MS, X0_12H, X0_24H, X3_SPEC
from .s2_v15_exec_kernel import L3Signal, price_adaptive_episode_fast, run_l3_account
from .s2_v15_exit_eval import ACTIVITY_MATCH_SHIFTS_DAYS, block_stats, leave_best_week_out_lead
from .s2_v15_joint_cache import calendar, paired
from .s2_v15_joint_model import (
    CASH,
    EXITS,
    GV,
    M2,
    OUTER,
    PEERS,
    Q40,
    managed,
)
from .s2_v15_risk_reval_contracts import check_host_memory, summarize_l3_risk_diagnostics

BASE, ADV = COSTS
QX = Q40 + ":X3"
GX = GV + ":X3"
SPECS = (None, X0_12H, X0_24H, X3_SPEC)
KEYS = ("final_nav", "filled_trades", "gross_usdt", "fees_usdt")


def group(name):
    return {"NML": "Native ML", "HYB": "Hybrid", "PEER": "Peer"}.get(
        name.split("_")[0].split(":")[0], "Rule"
    )


def shift_index(t):
    """Each source index moves a complete signed exit intent, including FLAT."""
    offsets = 6 * np.array(ACTIVITY_MATCH_SHIFTS_DAYS)[:, None]
    blocks = []
    for _, start, end in OUTER:
        rows = np.flatnonzero((t >= start) & (t < end))
        if len(rows) % 6 or not len(rows):
            raise ValueError("Incomplete days")
        blocks.append(rows[(np.arange(len(rows)) - offsets) % len(rows)])
    return np.column_stack(blocks)


def null(t, actions, net, index):
    # Vector equivalent of evaluate_19shift_null, extended to per-clock exit choices.
    row = np.arange(len(t))
    candidate = net[row, actions]
    shifted = net[row, actions[index]]
    means = shifted.mean(1)
    stats = block_stats(t, candidate - shifted.mean(0))
    return {
        "rank_of_20": 1 + int((means > candidate.mean()).sum()),
        "shift_means": means.tolist(),
        "null_mean": float(means.mean()),
        "paired_lift": stats,
    }


def raw_returns(tape, grid, rows, x0, x3):
    """Restore only exposed L2 outcomes using the L3 contemporaneous proxy convention."""
    net = np.stack(
        [managed(x0, x3, k, len(grid.time))[rows] for k in ("base_net_r", "adverse_net_r")]
    )
    missing = ~np.isfinite(net).all(0)
    costs = paths(grid.asset)
    for i, j in np.argwhere(missing):
        r = rows[i]
        action = int(j if j <= 3 else j - 7)
        if not action or not x0["mark_gap_flag"][r]:
            raise ValueError(("Unsupported non-gap payoff", grid.asset, int(grid.time[r]), action))
        if not tape.mark_valid[grid.bar_idx[r] - 1]:
            net[:, i, j] = 0
            continue
        kw, _ = paired(tape, grid, r, 1 if action > 0 else -1, costs)
        kw["exit_spec"] = SPECS[abs(action)]
        for c, path in enumerate(costs):
            e = price_adaptive_episode_fast(
                tape, path=path, strict_mark_gap_unsupported=False, **kw
            )
            if e.unsupported_reason or not e.mark_gap_exposed:
                raise ValueError("Cannot reconcile gap pricing")
            net[c, i, j] = float(e.net_r)
    return net, missing


def activity(name, a, tapes, t):
    def stats(mask):
        v = a[mask]
        count = int(np.count_nonzero(v))
        setup = name.split(":")[1] if name.startswith("HYB") else ""
        n = int(np.count_nonzero(tapes[setup + ":X3"][mask])) if setup else len(v)
        return {
            "active": count,
            "rate": count / len(v),
            "population": n,
            "take_rate": count / n if n else None,
            "long": int((v > 0).sum()),
            "exit_counts": {ex: int((abs(v) == i).sum()) for i, ex in enumerate(EXITS, 1)},
        }

    out = stats(np.ones(len(t), bool))
    out["folds"] = {str(y): stats((t >= b) & (t < e)) for y, b, e in OUTER}
    out["overlap"] = {}
    for ref in (QX, GX):
        b = tapes[ref]
        both = (a != 0) & (b != 0)
        out["overlap"][ref] = {
            "both": int(both.sum()),
            "same_side": int((a * b > 0).sum()),
            "same_trade": int(((a == b) & both).sum()),
            "all_agreement": float((a == b).mean()),
        }
    return out


def level_two(t, tapes, net, missing, clean):
    idx = np.arange(len(t))
    shifts = shift_index(t)
    result = {}
    for name, a in tapes.items():
        row = {"L1": activity(name, a, tapes, t), "L2": {}, "L3": {}}
        result[name] = row
        for cost, labels in zip(COSTS, net, strict=True):
            values = labels[idx, a]
            active = a != 0
            refs = {
                CASH: tapes[CASH],
                "X0@24H": np.sign(a) * 2,
                QX: tapes[QX],
                GX: tapes[GX],
                Q40 + ":X0@24H": tapes[Q40 + ":X0@24H"],
            }
            if name.startswith("HYB"):
                setup = name.split(":")[1]
                refs[setup + ":X3"] = tapes[setup + ":X3"]
                refs[setup + ":X0@24H"] = tapes[setup + ":X0@24H"]
            stats = {
                "mean": float(values.mean()),
                "active_only": float(values[active].mean()) if active.any() else None,
                "contrasts": {k: block_stats(t, values - labels[idx, b]) for k, b in refs.items()},
                "proxy_or_missing": int(missing[idx, a].sum()),
                "null": null(t, a, labels, shifts),
            }
            if not clean.all():
                safe = np.where(clean[:, None], labels, 0.0)
                stats["gap_free"] = {
                    "mean": float(np.where(clean, values, 0.0).mean()),
                    "null": null(t, a, safe, shifts),
                }
            row["L2"][cost] = stats
    return result


def signals(grid, rows, a):
    return [
        L3Signal(
            int(grid.time[r]),
            int(grid.bar_idx[r]),
            1 if v > 0 else -1,
            SPECS[abs(v)],
            grid.atr_4h_dec[r],
            grid.ch12_high_dec[r],
            grid.ch12_low_dec[r],
        )
        for r, v in zip(rows, a, strict=True)
        if v
    ]


def replay(tape, grid, rows, a, path, name, engine="fast"):
    account = run_l3_account(
        tape, signals(grid, rows, a), path, policy_name=name, start_ms=OOS_START_MS, engine=engine
    )
    if account.unresolved_tail_trades:
        raise ValueError("Unresolved OOS trade")
    return account


def summarize(account, path):
    stats = summarize_l3_risk_diagnostics(account, path=path)
    stats.update({k: account.metrics[k] for k in KEYS})
    # Entry sizing rejections are posted as exit_reason on infeasible episodes.
    for reason, key in (
        ("REJECTED_MARGIN", "margin_rejections"),
        ("NONPOSITIVE_NAV", "nonpositive_nav_rejections"),
    ):
        stats[key] = sum(reason in (e.exit_reason, e.unsupported_reason) for e in account.trades)
    stats["unresolved_tail"] = account.unresolved_tail_trades
    stats["gap_origins_ms"] = [e.decision_ms for e in account.mark_gap_exposed_trades]
    stats["sol_nov_2023_exposures"] = (
        sum(1698796800000 - 180600000 <= t < 1701388800000 for t in stats["gap_origins_ms"])
        if account.asset == "SOLUSDT"
        else 0
    )
    return stats


def level_three(tape, grid, rows, tapes, clean, result):
    weekly = {}
    for cost, path in zip(COSTS, paths(grid.asset), strict=True):
        seen = {}
        weekly[cost] = {}
        clean_weeks = {}
        for i, (name, a) in enumerate(tapes.items()):
            check_host_memory()
            key = a.tobytes()
            if key not in seen:
                account = replay(tape, grid, rows, a, path, name)
                stats = summarize(account, path)
                safe = account
                if np.any(a[~clean]):
                    safe = replay(tape, grid, rows, np.where(clean, a, 0), path, name)
                if safe.mark_gap_exposed_trades:
                    raise ValueError("Incomplete gap exclusion")
                if not clean.all():
                    stats["gap_free"] = summarize(safe, path)
                seen[key] = stats, account.weekly_returns, safe.weekly_returns
            stats, weekly[cost][name], clean_weeks[name] = seen[key]
            result[name]["L3"][cost] = {**stats, "policy": name}
            if i % 20 == 19:
                print(grid.asset, cost, i + 1, "accounts", flush=True)
        for name, row in result.items():
            stats = row["L3"][cost]
            refs = (*PEERS, QX, GX)
            stats["lbwo"] = {
                ref: leave_best_week_out_lead(weekly[cost][name], weekly[cost][ref])[
                    "lbwo_return_lead"
                ]
                for ref in refs
            }
            if not clean.all():
                stats["gap_free"] = {
                    **stats["gap_free"],
                    "policy": name,
                    "lbwo": {
                        ref: leave_best_week_out_lead(clean_weeks[name], clean_weeks[ref])[
                            "lbwo_return_lead"
                        ]
                        for ref in refs
                    },
                }
    return weekly


def failures(result, name, *, clean=False):
    def get(k, level, cost):
        data = result[k][level][cost]
        return data["gap_free"] if clean else data

    fail = []
    for cost in COSTS:
        two, three = get(name, "L2", cost), get(name, "L3", cost)
        if two["mean"] <= 0:
            fail.append(cost + " L2 CASH")
        lift = two["null"]["paired_lift"]
        if lift["mean"] <= 0:
            fail.append(cost + " timing")
        if cost == ADV and (lift["t_7d"] is None or lift["t_7d"] <= 1):
            fail.append("timing t<=1")
        for ref in PEERS:
            if three["net_return"] <= get(ref, "L3", cost)["net_return"]:
                fail.append(cost + " L3 " + ref)
            if cost == ADV and three["lbwo"][ref] <= 0:
                fail.append("LBWO " + ref)
    return fail


def simplicity(name):
    if group(name) == "Rule":
        setup, exit_name = name.split(":")
        return (
            0,
            ("X0@12H", "X0@24H", "X0_TRAIN_SEL", "X3").index(exit_name),
            (BO, GV, Q40, M2, "M3_DISLOC_FADE").index(setup),
        )
    return (
        1,
        int("JOINT" in name or "CHOICE" in name),
        int("FUSION" in name) * 2 + int("MECH" in name),
        int("HYB" in name),
        int(not name.endswith(("lower", "META_LOWER"))),
        name,
    )


def select(result):
    passing = []
    for name, row in result.items():
        if name in PEERS:
            continue
        fail = failures(result, name)
        if "gap_free" in row["L2"][ADV]:
            clean_fail = failures(result, name, clean=True)
            row["gap_free_failures"] = clean_fail
            if clean_fail and not fail:
                fail.append("gap sensitivity")
        row["failures"] = fail
        if not fail:
            passing.append(name)
    passing.sort(key=simplicity)
    rules = [k for k in passing if group(k) == "Rule"]
    winner = passing[0] if passing else CASH
    overrides = []
    if rules:
        for k in passing:
            if k in rules:
                continue
            if all(
                result[k]["L2"][ADV]["mean"] > result[rule]["L2"][ADV]["mean"]
                and result[k]["L3"][ADV]["net_return"] > result[rule]["L3"][ADV]["net_return"]
                and result[k]["L3"][ADV]["lbwo"][rule] > 0
                for rule in rules
            ):
                overrides.append(k)
        if overrides:
            winner = overrides[0]
    return {
        "clearing": passing,
        "simplest_rule": rules[0] if rules else None,
        "overrides": overrides,
        "winner": winner,
    }


def evaluate(tape, grid, x0, x3, tapes):
    rows = np.flatnonzero(calendar(grid.time))
    clean = ~x0["mark_gap_flag"][rows]
    net, missing = raw_returns(tape, grid, rows, x0, x3)
    result = level_two(grid.time[rows], tapes, net, missing, clean)
    print(grid.asset, "paired L2 complete", flush=True)
    weekly = level_three(tape, grid, rows, tapes, clean, result)
    for rule in result:
        if group(rule) == "Rule" and not failures(result, rule):
            for name, row in result.items():
                row["L3"][ADV]["lbwo"][rule] = leave_best_week_out_lead(
                    weekly[ADV][name], weekly[ADV][rule]
                )["lbwo_return_lead"]
    return {
        "policies": result,
        "mark_gaps": tape.mark_gap_windows(),
        "excluded_gap_clocks": grid.time[rows[~clean]].tolist(),
    }


def native_checks(tape, grid, tapes, result):
    """Verify the selection plus a populated lower-bound arm per learned paradigm."""
    policies = result["policies"]
    result["verdict"] = select(policies)
    names = [result["verdict"]["winner"]]
    result["selected_daily"], result["selected_weekly"] = {}, {}
    for paradigm in ("Native ML", "Hybrid"):
        if group(names[0]) == paradigm:
            continue
        active = [
            k
            for k, row in policies.items()
            if group(k) == paradigm and all(row["L3"][c]["filled_trades"] > 0 for c in COSTS)
        ]
        if not active:
            raise ValueError("No active " + paradigm)
        names.append(
            max(
                active,
                key=lambda k: (
                    k.endswith((":lower", ":META_LOWER")),
                    min(policies[k]["L3"][ADV]["filled_trades"], 100),
                ),
            )
        )
    rows = np.flatnonzero(calendar(grid.time))
    audits = []
    for name in names:
        for cost, path in zip(COSTS, paths(grid.asset), strict=True):
            check_host_memory()
            native = replay(tape, grid, rows, tapes[name], path, name, engine="lifecycle")
            expected = policies[name]["L3"][cost]
            if name == names[0]:
                fast = replay(tape, grid, rows, tapes[name], path, name)
                if any(expected[k] != fast.metrics[k] for k in KEYS):
                    raise ValueError("Stale winner metrics")
                result["selected_daily"][cost] = fast.daily_nav
                result["selected_weekly"][cost] = fast.weekly_returns
            values = {k: native.metrics[k] for k in KEYS}
            for k, v in values.items():
                if expected[k] != v:
                    raise ValueError((name, cost, k, expected[k], v))
            audits.append({"policy": name, "cost": cost, "mismatches": 0, **values})
        print(grid.asset, name, "native parity passed", flush=True)
    return audits
