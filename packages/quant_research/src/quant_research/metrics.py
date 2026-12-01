"""Reproducible Decimal reporting on realized fills and cash flows."""

from collections import defaultdict
from dataclasses import replace
from itertools import pairwise
from random import Random
from statistics import NormalDist

from ._common import DAY, FRAMES, HOUR, ZERO, D, exact
from .simulator import (
    CLOSED_5M_REFERENCE,
    FIXED_INITIAL_RISK,
    FIXED_NOTIONAL,
    NEXT_BAR_OPEN,
    Simulator,
)

METRICS_SCHEMA = "QUANT_RESEARCH_METRICS_V1"
DAYS_PER_MONTH = D("30.436875")
SENSITIVITY_BPS = (D(0), D(2), D(5), D(10))
ATTRIBUTIONS = ("symbol", "family", "direction", "regime")


def ratio(value, denominator):
    return value / denominator if denominator else None


def mean(values):
    return ratio(sum(values, ZERO), len(values))


def percentile(values, rank):
    if not values:
        return None
    index = (len(values) - 1) * rank
    low = int(index)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (index - low)


def _attribution(trades, signals, symbols):
    result = {}
    for field in ATTRIBUTIONS:
        groups = defaultdict(list)
        signal_counts = defaultdict(int)
        for signal in signals:
            signal_counts[getattr(signal, field)] += 1
        for trade in trades:
            groups[getattr(trade.intent.entry, field)].append(trade)
        names = groups.keys() | signal_counts.keys()
        if field == "symbol":
            names.update(symbols)
        table = {}
        for name in sorted(names):
            members = groups[name]
            total_r = sum((trade.net_r for trade in members), ZERO)
            table[name] = {
                "executable_signal_count": signal_counts[name],
                "trade_count": len(members),
                "fill_rate": ratio(D(len(members)), signal_counts[name]),
                "win_rate": ratio(D(sum(t.net_r > 0 for t in members)), len(members)),
                "cumulative_net_r": total_r,
                "net_expectancy_r": ratio(total_r, len(members)),
                "unconditional_expectancy_r": ratio(total_r, signal_counts[name]),
                "net_pnl_usdt": sum((trade.net_pnl for trade in members), ZERO),
            }
        result[field] = table
    return result


def _cashflows(trades):
    cash_by_time = defaultdict(lambda: [ZERO, ZERO])

    def account(when, amount, risk):
        cash_by_time[when][0] += amount
        cash_by_time[when][1] += amount / risk

    for trade in trades:
        risk, sign = trade.initial_risk, trade.intent.entry.sign
        account(trade.opened.time_ms, -trade.opened.fee, risk)
        for funding in trade.funding:
            account(funding.time_ms, funding.cashflow, risk)
        for row in trade.exits:
            pnl = sign * (row.price - trade.opened.price) * row.quantity - row.fee
            account(row.time_ms, pnl, risk)
    return cash_by_time


def _equity(result):
    equity = peak_equity = result.config.initial_equity_usdt
    worst_percent = worst_r = current_r = peak_r = ZERO
    daily = defaultdict(lambda: ZERO)
    for stamp, (cash, trade_r) in sorted(_cashflows(result.trades).items()):
        equity += cash
        current_r += trade_r
        peak_equity = max(peak_equity, equity)
        peak_r = max(peak_r, current_r)
        worst_percent = max(worst_percent, (peak_equity - equity) / peak_equity * 100)
        worst_r = max(worst_r, peak_r - current_r)
        daily[stamp // DAY] += cash

    balance = result.config.initial_equity_usdt
    returns = []
    for day in range(result.config.start_ms // DAY, (result.config.end_ms - 1) // DAY + 1):
        if balance <= 0:
            returns = []
            break
        returns.append(daily[day] / balance)
        balance += daily[day]
    sharpe = sortino = None
    if len(returns) > 1:
        daily_mean = mean(returns)
        stdev = (sum((value - daily_mean) ** 2 for value in returns) / (len(returns) - 1)).sqrt()
        downside = (sum(min(ZERO, value) ** 2 for value in returns) / len(returns)).sqrt()
        annual_scale = D(365).sqrt()
        sharpe = ratio(daily_mean * annual_scale, stdev)
        sortino = ratio(daily_mean * annual_scale, downside)
    return worst_r, worst_percent, sharpe, sortino


@exact
def calculate_metrics(result):
    trades = result.trades
    wins = [t.net_r for t in trades if t.net_r > 0]
    losses = [t.net_r for t in trades if t.net_r < 0]
    durations = sorted(D(t.closed_ms - t.opened.time_ms) / HOUR for t in trades)
    net_r = sum((t.net_r for t in trades), ZERO)
    net_pnl = sum((t.net_pnl for t in trades), ZERO)
    gross_wins = sum((t.net_pnl for t in trades if t.net_pnl > 0), ZERO)
    gross_losses = -sum((t.net_pnl for t in trades if t.net_pnl < 0), ZERO)
    fees = sum((t.fees for t in trades), ZERO)
    slippage = sum((t.slippage for t in trades), ZERO)
    funding = sum((t.funding_pnl for t in trades), ZERO)
    drawdown_r, drawdown_percent, sharpe, sortino = _equity(result)
    window_ms = result.config.end_ms - result.config.start_ms
    signals = [
        row.intent.entry
        for row in result.decisions
        if row.code == "EXECUTABLE" and row.intent is not None
    ]
    executable = len(signals)
    return {
        "schema_version": METRICS_SCHEMA,
        "executable_signal_count": executable,
        "fill_rate": ratio(D(len(trades)), executable),
        "conditional_expectancy_r": ratio(net_r, len(trades)),
        "unconditional_expectancy_r": ratio(net_r, executable),
        "drawdown_basis": "REALIZED_CASHFLOW",
        "trade_count": len(trades),
        "trades_per_month": D(len(trades)) * DAYS_PER_MONTH * DAY / window_ms,
        "win_rate": ratio(D(len(wins)), len(trades)),
        "avg_win_r": mean(wins),
        "avg_loss_r": mean(losses),
        "net_expectancy_r": ratio(net_r, len(trades)),
        "cumulative_net_r": net_r,
        "net_pnl_usdt": net_pnl,
        "profit_factor": ratio(gross_wins, gross_losses),
        "max_drawdown_r": drawdown_r,
        "max_drawdown_percent": drawdown_percent,
        "daily_return_sharpe": sharpe,
        "daily_return_sortino": sortino,
        "holding_hours_percentiles": {
            f"p{p}": percentile(durations, D(p) / 100) for p in (10, 50, 90)
        },
        "cost_drag_usdt": {
            "fees": fees,
            "slippage": slippage,
            "funding": -funding,
            "funding_cashflow": funding,
            "total": fees + slippage - funding,
        },
        "attribution": _attribution(trades, signals, result.symbols),
        "ambiguous_intrabar_count": result.ambiguous_intrabar_count,
        "execution_data_gap_count": result.data_gap_count,
        "canceled_entry_count": result.canceled_entry_count,
        "suppressed_entry_count": result.suppressed_entry_count,
    }


def run_cost_sensitivity(tapes, strategy_factory, config, *, prepared=None):
    tapes = tuple(tapes)
    if prepared is None:
        prepared = Simulator(config).prepare(tapes, strategy_factory)
    scenarios = []
    for liquidity in ("MAKER", "TAKER"):
        for bps in SENSITIVITY_BPS:
            costs = replace(
                config.costs,
                entry_slippage_bps=bps,
                exit_slippage_bps=bps,
                entry_liquidity=liquidity,
                target_liquidity=liquidity,
                exit_liquidity=liquidity,
            )
            modeled = Simulator(replace(config, costs=costs)).run(tapes, prepared=prepared)
            metrics = calculate_metrics(modeled)
            scenarios.append(
                {
                    "modeled_fee_role": liquidity,
                    "fee_rate": costs.fee_rate(liquidity),
                    "slippage_bps_each_side": bps,
                    "ledger_hash": modeled.ledger_hash,
                    "trade_count": metrics["trade_count"],
                    "cumulative_net_r": metrics["cumulative_net_r"],
                    "net_expectancy_r": metrics["net_expectancy_r"],
                    "net_pnl_usdt": metrics["net_pnl_usdt"],
                    "cost_drag_usdt": metrics["cost_drag_usdt"],
                }
            )
    return tuple(scenarios)


def run_comparisons(tapes, prepared, config):
    tapes = tuple(tapes)

    def evaluate(**changes):
        result = Simulator(replace(config, **changes)).run(tapes, prepared=prepared)
        return {
            "config": result.config,
            "ledger_hash": result.ledger_hash,
            "metrics": calculate_metrics(result),
        }

    return {
        "execution": [
            evaluate(execution_mode=mode, entry_delay_bars=delay)
            for mode in (CLOSED_5M_REFERENCE, NEXT_BAR_OPEN)
            for delay in (0, 1, 2)
        ],
        "sizing": [
            evaluate(execution_mode=mode, sizing_mode=sizing)
            for mode in (CLOSED_5M_REFERENCE, NEXT_BAR_OPEN)
            for sizing in (FIXED_INITIAL_RISK, FIXED_NOTIONAL)
        ],
        "funding": [evaluate(funding_multiplier=D(multiplier)) for multiplier in (0, 2)],
        "entry_delay_step_ms": FRAMES["5m"],
    }


BOOTSTRAP_SEED = 20261125
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_BLOCK = 5


@exact
def bootstrap_expectancy_p_value(
    values,
    *,
    block_size=BOOTSTRAP_BLOCK,
    resamples=BOOTSTRAP_RESAMPLES,
    seed=BOOTSTRAP_SEED,
):
    """One-sided, fixed-length circular block test with a centered null."""
    values = tuple(values)
    size = len(values)
    if size < 2:
        return None
    if block_size < 1 or resamples < 1:
        raise ValueError("Positive bootstrap block size and resample count required")
    observed_mean = mean(values)
    centered = tuple(value - observed_mean for value in values)
    width = min(block_size, size)
    full, tail = divmod(size, width)
    wrapped = centered * 2

    def block_sums(length):
        return tuple(sum(wrapped[i : i + length], ZERO) for i in range(size))

    full_sums = block_sums(width)
    tail_sums = block_sums(tail) if tail else ()
    rng = Random(seed)
    observed_sum = sum(values, ZERO)
    exceed = 0
    for _ in range(resamples):
        simulated = sum((full_sums[rng.randrange(size)] for _ in range(full)), ZERO)
        if tail:
            simulated += tail_sums[rng.randrange(size)]
        exceed += simulated >= observed_sum
    return D(exceed) / resamples


@exact
def sharpe_profile(returns):
    sample = tuple(returns)
    size = len(sample)
    if size < 2:
        return {"observations": size, "sharpe": None, "skewness": None, "kurtosis": None}
    average = mean(sample)
    centered = tuple(value - average for value in sample)
    sums = sum((value**2 for value in centered), ZERO)
    if not sums:
        return {"observations": size, "sharpe": None, "skewness": None, "kurtosis": None}
    variance = sums / size
    return {
        "observations": size,
        "sharpe": average / (sums / (size - 1)).sqrt(),
        "skewness": mean([value**3 for value in centered]) / (variance * variance.sqrt()),
        "kurtosis": mean([value**4 for value in centered]) / variance**2,
    }


@exact
def deflated_sharpe_ratio(profile, trial_sharpes, trial_count):
    """Bailey–López de Prado DSR on unannualized equal-risk daily returns."""
    sr = profile["sharpe"]
    other = tuple(value for value in trial_sharpes if value is not None)
    benchmark = None
    score = None
    if trial_count == 1:
        benchmark = ZERO
    elif trial_count > 1 and len(other) >= 2:
        cross_trial_mean = mean(other)
        sigma = (sum((value - cross_trial_mean) ** 2 for value in other) / (len(other) - 1)).sqrt()
        normal = NormalDist()
        euler = D("0.5772156649015329")
        quantile_1 = D(str(normal.inv_cdf(1 - 1 / trial_count)))
        quantile_2 = D(str(normal.inv_cdf(1 - 1 / (2.718281828459045 * trial_count))))
        benchmark = sigma * ((1 - euler) * quantile_1 + euler * quantile_2)
    if sr is not None and benchmark is not None and profile["observations"] >= 3:
        variance = 1 - profile["skewness"] * sr + (profile["kurtosis"] - 1) / 4 * sr**2
        if variance > 0:
            z = (sr - benchmark) * (D(profile["observations"] - 1) / variance).sqrt()
            score = D(str(NormalDist().cdf(float(z))))
    return {
        "value": score,
        "benchmark_daily_sharpe": benchmark,
        "trial_count": trial_count,
        "observed_trial_sharpes": len(other),
        **profile,
    }


@exact
def r_metrics(results, *, inference=False):
    """Pool disjoint scored windows in realized cash-flow R space."""
    results = tuple(sorted(results, key=lambda item: item.config.start_ms))
    if any(a.config.end_ms > b.config.start_ms for a, b in pairwise(results)):
        raise ValueError("Pooled R metrics require disjoint chronological windows")
    trades = tuple(
        sorted(
            (trade for result in results for trade in result.trades),
            key=lambda row: (row.closed_ms, row.intent.entry.symbol, row.opened.time_ms),
        )
    )
    cash = _cashflows(trades)
    equity = peak = max_drawdown = ZERO
    daily = defaultdict(lambda: ZERO)
    for ms, (_, flow) in sorted(cash.items()):
        equity += flow
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
        daily[ms // DAY] += flow
    returns = [
        daily[day]
        for result in results
        for day in range(result.config.start_ms // DAY, (result.config.end_ms - 1) // DAY + 1)
    ]
    profile = sharpe_profile(returns)
    signals = [
        row.intent.entry
        for result in results
        for row in result.decisions
        if row.intent and row.code == "EXECUTABLE"
    ]
    attribution = _attribution(
        trades, signals, sorted({symbol for result in results for symbol in result.symbols})
    )
    for groups in attribution.values():
        for fields in groups.values():
            fields.pop("net_pnl_usdt")
    trade_r = [trade.net_r for trade in trades]
    net_r = sum(trade_r, ZERO)
    wins = sum((value for value in trade_r if value > 0), ZERO)
    losses = -sum((value for value in trade_r if value < 0), ZERO)
    durations = sorted(D(row.closed_ms - row.opened.time_ms) / HOUR for row in trades)
    winning_durations = sorted(
        D(row.closed_ms - row.opened.time_ms) / HOUR for row in trades if row.net_r > 0
    )
    uncensored = [row.net_r for row in trades if row.exits[-1].reason != "WINDOW_END"]
    return {
        "trade_count": len(trades),
        "executable_signal_count": len(signals),
        "fill_rate": ratio(D(len(trades)), len(signals)),
        "net_expectancy_r": mean(trade_r),
        "unconditional_expectancy_r": ratio(net_r, len(signals)),
        "cumulative_net_r": net_r,
        "profit_factor_r": ratio(wins, losses),
        "profit_factor_r_unbounded": bool(wins and not losses),
        "max_drawdown_r": max_drawdown,
        "calmar_r": ratio(net_r, max_drawdown),
        "equal_risk_daily_sharpe": None
        if profile["sharpe"] is None
        else profile["sharpe"] * D(365).sqrt(),
        "daily_sharpe_profile": profile,
        "holding_hours_percentiles": {
            f"p{p}": percentile(durations, D(p) / 100) for p in (10, 50, 90)
        },
        "winning_holding_hours_p50": percentile(winning_durations, D("0.50")),
        "window_end_trade_fraction": ratio(D(len(trades) - len(uncensored)), len(trades)),
        "ex_window_end_expectancy_r": mean(uncensored),
        "ambiguous_intrabar_count": sum(result.ambiguous_intrabar_count for result in results),
        "execution_data_gap_count": sum(result.data_gap_count for result in results),
        "canceled_entry_count": sum(result.canceled_entry_count for result in results),
        "occupancy_suppression_count": sum(
            result.occupancy_suppression_count for result in results
        ),
        "censored_entry_count": sum(result.censored_entry_count for result in results),
        "attribution": attribution,
        "bootstrap_expectancy_p_value": bootstrap_expectancy_p_value(trade_r)
        if inference
        else None,
        "calendar_block_p_value": bootstrap_expectancy_p_value(returns) if inference else None,
        "daily_equal_r": returns,
    }
