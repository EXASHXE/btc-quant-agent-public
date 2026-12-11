"""Preregistered P3 promotion tests and deterministic conditional trial selection."""

from dataclasses import dataclass

from .._common import ZERO, D, exact
from ..simulator import CLOSED_5M_REFERENCE as CLOSE
from ..simulator import NEXT_BAR_OPEN as OPEN

REQUIRED_BEFORE_NEIGHBORS = (1, 2, 3, 4, 5, 7)
TIE = D("0.000000001")


@dataclass(frozen=True, slots=True)
class GateThresholds:
    minimum_trades: int
    holding_median_min: int
    max_drawdown_r: int
    window_end_max: D
    holding_median_max: int | None = None
    winning_holding_median_min: int | None = None
    holding_p90_max: int | None = None


TRACK_A_THRESHOLDS = GateThresholds(40, 4, 12, D("0.10"), holding_median_max=36)
TRACK_B_THRESHOLDS = GateThresholds(
    45, 12, 10, D("0.15"), winning_holding_median_min=24, holding_p90_max=120
)


def _sufficiency(metrics, symbols, thresholds):
    hours = metrics["holding_hours_percentiles"]
    checks = {
        f"wf_trades_at_least_{thresholds.minimum_trades}": metrics["trade_count"]
        >= thresholds.minimum_trades,
        "all_three_symbols_at_least_10": len(symbols) == 3
        and all(row["trade_count"] >= 10 for row in symbols.values()),
    }
    if thresholds.holding_median_max is None:
        checks[f"holding_median_at_least_{thresholds.holding_median_min}h"] = at_least(
            hours["p50"], thresholds.holding_median_min
        )
    else:
        checks[
            f"holding_median_{thresholds.holding_median_min}h_to_{thresholds.holding_median_max}h"
        ] = at_least(hours["p50"], thresholds.holding_median_min) and at_most(
            hours["p50"], thresholds.holding_median_max
        )
    if thresholds.winning_holding_median_min is not None:
        checks[f"winning_holding_median_at_least_{thresholds.winning_holding_median_min}h"] = (
            at_least(metrics["winning_holding_hours_p50"], thresholds.winning_holding_median_min)
        )
    if thresholds.holding_p90_max is not None:
        checks[f"holding_p90_at_most_{thresholds.holding_p90_max}h"] = at_most(
            hours["p90"], thresholds.holding_p90_max
        )
    return checks


def at_least(value, minimum):
    return value is not None and value >= D(minimum)


def at_most(value, maximum):
    return value is not None and value <= D(maximum)


def pf_at_least(metrics, minimum):
    return metrics["profit_factor_r_unbounded"] or at_least(metrics["profit_factor_r"], minimum)


def _positive_folds(scenario):
    return sum(
        metrics["cumulative_net_r"] > 0
        for name, metrics in scenario["windows"].items()
        if name.startswith("WF")
    )


def _bounded_contribution(values, limit):
    positive = [value for value in values if value > 0]
    return bool(positive) and max(positive) <= D(limit) * sum(positive)


@exact
def compare_trials(metrics):
    """Rank a near-tie against the highest value, avoiding a non-transitive comparator."""
    eligible = {name: row for name, row in metrics.items() if row["net_expectancy_r"] is not None}
    if not eligible:
        return None
    best = max(row["net_expectancy_r"] for row in eligible.values())
    near = {name: row for name, row in eligible.items() if best - row["net_expectancy_r"] <= TIE}
    return min(
        near,
        key=lambda name: (
            near[name]["calmar_r"] is None,
            -(near[name]["calmar_r"] or ZERO),
            near[name]["max_drawdown_r"],
            name,
        ),
    )


def _anchor_margin(metrics, anchor):
    expectancy = anchor["net_expectancy_r"]
    if expectancy is None:
        return False
    if expectancy <= 0:
        return at_least(metrics["net_expectancy_r"], "0.08")
    return (
        at_least(metrics["net_expectancy_r"], expectancy + D("0.05"))
        and anchor["calmar_r"] is not None
        and at_least(metrics["calmar_r"], anchor["calmar_r"])
    ) or (
        metrics["cumulative_net_r"] >= D("1.25") * anchor["cumulative_net_r"]
        and at_least(metrics["net_expectancy_r"], expectancy)
        and metrics["max_drawdown_r"] <= D("1.15") * anchor["max_drawdown_r"]
    )


def _row(checks):
    return {"status": "PASS" if all(checks.values()) else "FAIL", "checks": checks}


@exact
def promotion_gates(trial, anchor, dsr, *, integrity, thresholds=TRACK_A_THRESHOLDS):
    closed = trial["scenarios"][CLOSE]
    opened = trial["scenarios"][OPEN]
    m = closed["wf_pooled"]
    op = opened["wf_pooled"]
    symbols = m["attribution"]["symbol"]
    directions = m["attribution"]["direction"]
    prior = closed["windows"]["IS"]["net_expectancy_r"]
    expectancy = m["net_expectancy_r"]
    fold_r = [
        row["cumulative_net_r"] for key, row in closed["windows"].items() if key.startswith("WF")
    ]
    symbol_r = [row["cumulative_net_r"] for row in symbols.values()]
    e_open = op["net_expectancy_r"]
    divergence = (
        expectancy is not None
        and e_open is not None
        and abs(expectancy - e_open)
        <= max(D("0.08"), D("0.35") * max(abs(expectancy), abs(e_open)))
    )
    checks = {
        1: _sufficiency(m, symbols, thresholds),
        2: {
            "expectancy_at_least_0_08r": at_least(expectancy, "0.08"),
            "profit_factor_at_least_1_20": pf_at_least(m, "1.20"),
            "calmar_at_least_1_50": at_least(m["calmar_r"], "1.50"),
            f"max_drawdown_at_most_{thresholds.max_drawdown_r}r": m["max_drawdown_r"]
            <= thresholds.max_drawdown_r,
            "centered_trade_bootstrap_at_most_0_05": at_most(
                m["bootstrap_expectancy_p_value"], "0.05"
            ),
            "deflated_sharpe_at_least_0_75": at_least(dsr["value"], "0.75"),
            "anchor_margin": _anchor_margin(m, anchor),
            "positive_is_and_wf_at_least_half_is": prior is not None
            and prior > 0
            and at_least(expectancy, prior / 2),
        },
        3: {
            "at_least_four_positive_folds": _positive_folds(closed) >= 4,
            "max_positive_fold_contribution_55pct": _bounded_contribution(fold_r, "0.55"),
            "worst_fold_at_least_minus_6r": min(fold_r) >= -6,
            "at_least_two_positive_symbols": sum(value > 0 for value in symbol_r) >= 2,
            "each_symbol_expectancy_at_least_minus_0_05r": all(
                at_least(row["net_expectancy_r"], "-0.05") for row in symbols.values()
            ),
            "max_positive_symbol_contribution_65pct": _bounded_contribution(symbol_r, "0.65"),
            "rarer_direction_at_least_15pct": len(directions) == 2
            and all(
                row["trade_count"] >= D("0.15") * m["trade_count"] for row in directions.values()
            ),
            "each_direction_expectancy_at_least_minus_0_15r": len(directions) == 2
            and all(at_least(row["net_expectancy_r"], "-0.15") for row in directions.values()),
        },
        4: {
            "both_modes_expectancy_at_least_0_06r": all(
                at_least(row["net_expectancy_r"], "0.06") for row in (m, op)
            ),
            "both_modes_profit_factor_at_least_1_15": all(
                pf_at_least(row, "1.15") for row in (m, op)
            ),
            "both_modes_four_positive_folds": all(
                _positive_folds(scenario) >= 4 for scenario in (closed, opened)
            ),
            "closed_mode_meets_its_gate_2_expectancy_pf": at_least(expectancy, "0.08")
            and pf_at_least(m, "1.20"),
            "bounded_execution_mode_divergence": divergence,
        },
        5: {},
        7: {
            "ambiguous_intrabar_at_most_5pct": bool(m["trade_count"])
            and m["ambiguous_intrabar_count"] <= D("0.05") * m["trade_count"],
            "no_simulation_data_gap": not trial["simulation_data_gaps"],
            f"window_end_fraction_at_most_{int(thresholds.window_end_max * 100)}pct": at_most(
                m["window_end_trade_fraction"], thresholds.window_end_max
            ),
            "ex_window_end_expectancy_at_least_0_06r": at_least(
                m["ex_window_end_expectancy_r"], "0.06"
            ),
            **integrity,
        },
    }
    for mode in (CLOSE, OPEN):
        scenario = trial["scenarios"][mode + "_2X_SLIPPAGE"]
        stress = scenario["wf_pooled"]
        checks[5][mode + "_stress"] = (
            at_least(stress["net_expectancy_r"], "0.04")
            and pf_at_least(stress, "1.10")
            and _positive_folds(scenario) >= 4
        )
    taker = trial["scenarios"][CLOSE + "_ALL_TAKER_2X_SLIPPAGE"]["wf_pooled"]
    checks[5]["all_taker_stress_primary_above_zero"] = taker["cumulative_net_r"] > 0
    return {gate: _row(items) for gate, items in checks.items()}


@exact
def neighborhood_gate(primary, neighbors):
    metrics = [row["scenarios"][CLOSE]["wf_pooled"] for row in neighbors]
    return _row(
        {
            "all_four_positive": len(metrics) == 4
            and all(row["cumulative_net_r"] > 0 for row in metrics),
            "three_retain_65pct_and_1_10_profit_factor": sum(
                at_least(row["net_expectancy_r"], D("0.65") * primary["net_expectancy_r"])
                and pf_at_least(row, "1.10")
                for row in metrics
            )
            >= 3,
        }
    )
