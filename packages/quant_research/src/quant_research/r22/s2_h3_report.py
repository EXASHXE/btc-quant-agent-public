"""Separate OOS forecast, common-state decision and continuous-account evidence."""

from collections import Counter, defaultdict
from itertools import combinations
from statistics import fmean

from .._common import DAY, ZERO, D, exact
from .s2_h3_contracts import ORACLE_ACCOUNTING
from .s2_h12_model import ACTIONS, paired
from .s2_h12_replay import PLANS


def ratio(a, b):
    return D(a) / b if b else None


def mean(values):
    return ratio(sum(values, ZERO), len(values))


@exact
def oracle(rows):
    """Each complete origin contributes once. Prefer FLAT on zero ties."""
    winners, groups, gains, reasons = Counter(), Counter(), defaultdict(lambda: ZERO), Counter()
    origins = []
    for r in rows:
        key = r.state.episode_group
        groups[key] += 1
        if (
            r.exclusion
            or len(r.outcomes) != len(PLANS)
            or {v.plan_id for v in r.outcomes} != PLANS.keys()
            or any(
                v.net_usdt is None or v.net_r is None or v.unsupported_reason for v in r.outcomes
            )
        ):
            reasons[r.exclusion or "UNKNOWN"] += 1
            continue
        best = max(r.outcomes, key=lambda v: (v.net_usdt, v.plan_id == "FLAT"))
        winners[best.plan_id] += 1
        gains[key] += best.net_usdt
        origins.append(
            {
                "episode_id": r.state.episode_id,
                "episode_group": key,
                "plan": best.plan_id,
                "net_usdt": best.net_usdt,
                "net_r": best.net_r,
                "max_net_r": max(v.net_r for v in r.outcomes),
            }
        )
    n = len(origins)
    return {
        "kind": "DESCRIPTIVE_OPPORTUNITY_CEILING_NOT_EXECUTABLE_POLICY",
        "trial_proposal": ORACLE_ACCOUNTING,
        "total": len(rows),
        "complete": n,
        "coverage": ratio(n, len(rows)),
        "unsupported_share": ratio(len(rows) - n, len(rows)),
        "exclusions": dict(reasons),
        "flat_optimal_share": ratio(winners["FLAT"], n),
        "winners": dict(winners),
        "mean_net_usdt": mean([x["net_usdt"] for x in origins]),
        "mean_net_r_at_usdt_winner": mean([x["net_r"] for x in origins]),
        "mean_max_net_r": mean([x["max_net_r"] for x in origins]),
        "top_3_move_gain_share": ratio(
            sum(sorted(gains.values(), reverse=True)[:3], ZERO), sum(gains.values(), ZERO)
        ),
        "episode_overlap_rate": ratio(sum(c for c in groups.values() if c > 1), len(rows)),
        "overlap_definition": "Fraction of all origins sharing an episode group",
        "origins": origins,
    }


def calibration(rows, forecasts):
    result = {}
    for action in ACTIONS:
        sample = [
            (forecasts[r.state.episode_id][action], v)
            for r in rows
            for v in r.outcomes
            if v.plan_id == action and v.net_usdt is not None and not v.unsupported_reason
        ]
        n = len(sample)
        result[action] = {"supported": n, "unknown": len(rows) - n}
        if n:
            result[action].update(
                predicted_mean=fmean(f.mean for f, v in sample),
                realized_mean=fmean(float(v.net_usdt) for f, v in sample),
                predicted_q10_mean=fmean(f.lower for f, v in sample),
                q10_breach_rate=fmean(float(v.net_usdt) < f.lower for f, v in sample),
                predicted_fill=fmean(f.fill_probability for f, v in sample),
                realized_fill=fmean(v.filled_qty > 0 for f, v in sample),
                brier=fmean((f.fill_probability - (v.filled_qty > 0)) ** 2 for f, v in sample),
            )
    return result


@exact
def lift(rows, selected, peer):
    """Origin-weighted lift. Cluster sandwich SE for the mean by causal move."""
    blocks = defaultdict(list)
    skipped, disagree, unknown_skips = [], 0, 0
    selected_r, peer_r = [], []
    for row in rows:
        k = row.state.episode_id
        a, b = selected[k], peer[k]
        disagree += a != b
        delta = paired(row, a, b)
        if delta is not None:
            blocks[row.state.episode_group].append(delta)
            outcomes = {v.plan_id: v for v in row.outcomes}
            selected_r.append(outcomes[a].net_r)
            peer_r.append(outcomes[b].net_r)
        if a == "FLAT" and b != "FLAT":
            if delta is None:
                unknown_skips += 1
            else:
                skipped.append(-delta)
    n = sum(map(len, blocks.values()))
    g = len(blocks)
    mu = ratio(sum((sum(v, ZERO) for v in blocks.values()), ZERO), n)
    se = None
    if g > 1:
        ss = sum((sum(v, ZERO) - len(v) * mu) ** 2 for v in blocks.values())
        se = (ss * g / (g - 1)).sqrt() / n
    return {
        "origins": len(rows),
        "supported": n,
        "unsupported_share": ratio(len(rows) - n, len(rows)),
        "net_usdt_lift_per_supported_origin": mu,
        "selected_net_r_per_paired_origin": mean(selected_r),
        "peer_net_r_per_paired_origin": mean(peer_r),
        "episode_blocks": g,
        "cluster_se_usdt": se,
        "disagreement_rate": ratio(disagree, len(rows)),
        "supported_skips": len(skipped),
        "unknown_skips": unknown_skips,
        "skipped_peer_net_usdt": sum(skipped, ZERO) if skipped else None,
    }


@exact
def economics(report, turnover, unknown, total):
    """Incremental one-way bps to zero P&L at fixed realized fills, signed."""
    supported = report["final_nav"] is not None
    nav = peak = report["initial_nav"]
    underwater = longest = 0
    returns = []
    for _, value in report["daily_nav"]:
        if nav > 0:
            returns.append(value / nav - 1)
        nav = value
        if value >= peak:
            if underwater:
                longest = max(longest, underwater + 1)
            peak = value
            underwater = 0
        else:
            underwater += 1
    tail = sorted(returns)[: (len(returns) + 19) // 20]
    report.update(
        unsupported_share=ratio(unknown, total),
        unsupported_count=unknown,
        censoring="Missing marks can hide adverse exits. Terminal censoring can omit long holds of either sign.",
        longest_completed_recovery_days=longest if supported else None,
        current_underwater_days=underwater if supported else None,
        worst_daily_return=min(returns, default=None),
        daily_es05=mean(tail),
        turnover_usdt=turnover,
        capital_days=report["capital_usdt_ms"] / DAY if supported else None,
        incremental_break_even_bps=ratio(
            (report["final_nav"] - report["initial_nav"]) * 10000, turnover
        )
        if supported
        else None,
    )
    if not supported:
        for key in (
            "fees",
            "impact",
            "funding",
            "capital_usdt_ms",
            "peak_risk",
            "occupied_position_ms",
        ):
            report[key] = None
    return report


@exact
def growth(accounts):
    result = {}
    joint = accounts["JOINT_SELECTOR"]["net_return"]
    for name, row in accounts.items():
        value = row["net_return"]
        result[name] = joint - value if value is not None and joint is not None else None
    return result


def reversals(results):
    """Include non-reference pairs too. Ties and unsupported ranks have no sign."""
    signs = defaultdict(dict)
    for run in results:
        accounts = run["L3"]["accounts"]
        for a, b in combinations(sorted(accounts), 2):
            x, y = (accounts[k]["net_return"] for k in (a, b))
            if x is not None and y is not None and x != y:
                signs[a, b].setdefault(a if x > y else b, []).append(run["scenario_id"])
    return [
        {"pair": pair, "winner_by_path": values}
        for pair, values in signs.items()
        if len(values) > 1
    ]
